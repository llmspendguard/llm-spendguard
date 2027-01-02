"""Cross-process spend ledger (SQLite, WAL) for fleet-wide DAILY / MONTHLY caps — no proxy.

Enabled by config `budget.backend = sqlite`. The gate records every charge here and checks cumulative
spend across ALL processes before allowing more. Default `backend = memory` keeps the per-process
real-time cap only (this module is then never touched). Per-call SQLite I/O is fine for moderate
real-time volume; very high-volume loops should stay on the in-process cap.
"""
import collections, contextlib, datetime, threading
import pathlib
import sys
import time
from ... import config
from spendguard.store.spend_search.ledger_read_accessors import resolve_bind_ledger_query_deadline as bind_ledger_query_deadline
from .budget_ledger_access import (
    BUDGET_AUXILIARY_POOL_KEY as BUDGET_AUXILIARY_POOL_KEY,
    LIVE_GATE_SOURCE as LIVE_GATE_SOURCE,
    UNATTRIBUTED_PROJECT as UNATTRIBUTED_PROJECT,
    _CONV as _CONV,
    _LEDGER_TL as _LEDGER_TL,
    _PROJECT as _PROJECT,
    _attribute,
    _budget_snapshot_generation_observer as _budget_snapshot_generation_observer,
    _budget_writer_is_initialized as _budget_writer_is_initialized,
    _conn as _conn,
    _consumer_aggregate_snapshot as _consumer_aggregate_snapshot,
    _conv,
    _ensure_budget_auxiliary_read_schema as _ensure_budget_auxiliary_read_schema,
    _ledger,
    _ledger_db,
    _lock,
    _project,
    _reset_budget_after_fork as _reset_budget_after_fork,
    _reset_ledger as _reset_ledger,
    budget_projection_reader as budget_projection_reader,
    budget_projection_snapshot,
    append_admission_deadletter,
    finite_budget_projection,
    describe_spend_event_retry_spool,
    normalize_ledger_project_id,
    require_finite_budget_value,
    spend_event_retry_paths,
    spend_event_retry_spool_durability,
)



def _record_spend_event(provider, model, kind, cost, *, conv_id="", basis="", intent="", actor="", key_fp="",
                        chain="", project="", occurred_at=None, in_tok=0, out_tok=0, cache_read_tok=0,
                        cache_write_tok=0, reasoning_tok=0, source="gate", dedup_suffix="", invoice_id="", dedup_key=None,
                        maintenance_ledger=None, posting_metadata=None, price_basis=None):
    """THE write for a live charge → `spend_events`, the single money-of-record, through the ONE shared mapping
    (charge_to_event). Every budget writer records through here; there is no second ledger, and — since the
    cutover — no `charges` fallback behind it, so a dropped write is a dropped charge. The ledger connection
    carries sqlite's own busy_timeout (see SpendLedger, `timeout=`), so an ordinary transient lock blocks briefly
    and clears rather than failing. A failed primary write must durably spool the complete evidence under an
    independent recovery budget; if both destinations fail, raise rather than silently lose the charge.
    `chain` is the caller's JOB/RUN tag — carried onto
    the money row so billed $ slices by job, not just intent (two concurrent runs of one intent get distinct chains)."""
    try:
        from ...ledger import live_dedup_key
        ev = charge_to_event(provider, model, kind, cost, conv_id=conv_id, basis=basis,
                             intent=intent, actor=actor, key_fp=key_fp, chain=chain)
        if price_basis:
            ev.pop("kind", None)
            ev.pop("usd", None)
            ev.update(cost_type=_KIND_TO_EVENT.get(kind, (kind, 0))[0], cost_basis="price_estimate",
                      api_estimate_usd=cost, price_basis=price_basis, billed=0)
        # Gate-only interpreter provenance. Captured as a LOCAL and handed to the ledger writer as an explicit
        # argument — never set as a key of `ev`, so the username-bearing path never enters the diagnostic reads
        # of `ev` (stderr capture-gap log, rate-provenance warning). record_event writes it straight to the column.
        running_venv = sys.prefix if source == LIVE_GATE_SOURCE else None
        _attribute(ev, project)
        oa = occurred_at or datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        ev["occurred_at"] = ev["ts_utc"] = oa
        if posting_metadata is not None:
            for posting_field in ("recorded_at", "tz", "local_datetime"):
                ev[posting_field] = posting_metadata[posting_field]
        ev["in_tok"] = None if in_tok is None else int(in_tok)
        ev["out_tok"] = None if out_tok is None else int(out_tok)
        # Cache/reasoning token axes — set ONLY when nonzero so the gate's hot path (which passes none) is byte-for-byte
        # unchanged. Claude Code re-reads the whole context every turn, so cache_read dominates; storing it per-turn as
        # its OWN column is what the context-trajectory + compaction signal reads (context = in + cache_read + cache_write).
        if cache_read_tok:
            ev["cache_read_tok"] = int(cache_read_tok)
        if cache_write_tok:
            ev["cache_write_tok"] = int(cache_write_tok)
        if reasoning_tok:
            ev["reasoning_tok"] = int(reasoning_tok)
        # A live charge gets a per-call UNIQUE key (two identical calls must NOT merge). An idempotent IMPORT
        # (OTel/reconstruction) passes an explicit STABLE dedup_key so re-ingesting the same source never double-counts.
        ev["dedup_key"] = dedup_key or live_dedup_key(oa + dedup_suffix)
        ev["source"] = ev["recorded_by"] = source
        if invoice_id:                                # FOCUS InvoiceId anchor — set only when reconciled to a bill
            ev["invoice_id"] = invoice_id
        return (maintenance_ledger if maintenance_ledger is not None else _ledger()).record_event(ev, venv=running_venv)
    except Exception as e:
        if maintenance_ledger is not None:
            # The offline owner rolls back this entire correction rebuild on every write failure.
            raise
        # spend_events is the SOLE ledger now, so a failed write means this charge is genuinely absent — NOT
        # sitting safe in `charges` (dropped) and NOT rebuildable by `spendguard migrate` (which read charges).
        # DURABLY CAPTURE IT so the loss never depends on this stderr being seen: a headless/daemon consumer
        # discards stderr, and provider-truth reconcile recovers BATCH spend but cannot re-book a realtime charge
        # without an admin key. The dead-letter file is the honest record of exactly what the ledger dropped.
        retry_path, retry_error = None, None
        payload = {"provider": provider, "model": model, "kind": kind, "cost": str(cost),
                   "in_tok": None if in_tok is None else int(in_tok),
                   "out_tok": None if out_tok is None else int(out_tok), "occurred_at": occurred_at,
                   "intent": intent, "project": project, "source": source,
                   "error": repr(e), "capture_gap": True}
        if "ev" in locals():
            payload["event"] = ev
            payload["venv"] = running_venv
        for candidate in spend_event_retry_paths():
            try:
                from ...ledger_deadletter import append_spend_deadletter_event
                append_spend_deadletter_event(candidate, payload)
                retry_path = candidate
                break
            except Exception as spool_error:
                retry_error = spool_error
        import sys as _sys
        marker = describe_spend_event_retry_spool(retry_path)
        if retry_path is None:
            marker += f"; RETRY MARKER FAILED: {retry_error!r}"
        _sys.stderr.write(f"[budget] CAPTURE GAP: spend_events write failed for {provider}/{model} ${cost}: "
                          f"{e!r}; {marker}. This charge is MISSING from the ledger; `spendguard reconcile` "
                          f"can re-book provider-truth spend.\n")
        if retry_path is None:
            raise RuntimeError("spend capture and durable retry both failed") from retry_error




_reading = threading.local()


@contextlib.contextmanager
def reading_history(what=""):
    """Inside this block, the gate is READING already-billed work — it is not spending.

    WHY THIS EXISTS. Recovering a past batch means downloading its input file and parsing it. Those bytes
    look exactly like a batch about to be submitted, so the gate estimated them as new spend: one read-only,
    zero-token `callio.fetch_history()` pass wrote $359.63 of charges that never happened (plus $10,050 more
    the impossibility rail caught), and the daily cap then refused every genuine call for the rest of the day.
    A guard that blocks real work because of money nobody spent is worse than no guard — it teaches you to
    turn it off.

    This is NOT a spend bypass. It suppresses recording only for callers that are provably reading history
    (the callio fetch paths), the HTTP GETs it covers are free, and any real call made inside a block would
    still be metered by the provider — it just would not be double-counted here as a projection."""
    prev = getattr(_reading, "on", False)
    _reading.on = True
    try:
        yield
    finally:
        _reading.on = prev


def is_reading_history():
    return bool(getattr(_reading, "on", False))


def record_charge(provider, model, kind, cost, project=None, conv_id=None, basis=None,
           intent=None, actor=None, in_tok=None, out_tok=None, reasoning_tok=None, price_basis=None):
    """Write one charge. `basis` says WHAT KIND of number it is (estimate · billed · assumed · reconstructed) —
    known for certain by the writer, unknowable by the reader, and the thing that makes a displayed figure
    honest. Blank on legacy rows, which read as 'unlabelled' rather than being silently called billed.

    `intent` and `actor` are the FORENSIC pair, captured from the live context when not passed:
        intent   WHAT the money bought      'review:config.py', 'spendguard:cache-test'
        actor    WHAT RAN IT                'repo_review_panel.py:fan_out:238'
    Both are read here rather than required from callers, because the caller that forgets is exactly the
    one whose spend later needs explaining. They are captured at the moment of the charge — reconstructing
    them afterwards from timestamps is guesswork, and this file exists to stop guesswork about money."""
    if not cost:
        return
    if is_reading_history():
        # Re-reading a batch that already ran is not a new charge. Writing one here inflates today's total
        # with money nobody spent, and the caps then act on the fiction.
        return
    proj = project if project is not None else _project()
    conv = conv_id if conv_id is not None else _conv()
    try:
        fp = config.key_fingerprint(provider)          # which key served this call (env-resolved proxy; ''=unknown)
    except Exception:
        fp = ""
    if intent is None or actor is None:
        try:
            from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
            intent = intent if intent is not None else (_call_corpus_accessors.resolve_calls_current().get("intent") or "")
            actor = actor if actor is not None else (_call_corpus_accessors.resolve_calls_caller() or "")
        except Exception:
            intent, actor = intent or "", actor or ""
    try:                                               # the JOB/RUN tag from the live context (spendguard.context(chain=…)):
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors  # carried onto the money row so "my spend" slices by JOB, not just
        chain = _call_corpus_accessors.resolve_calls_current().get("chain") or ""       # intent (which two concurrent runs of one intent would collide on)
    except Exception:
        chain = ""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    return _record_spend_event(provider, model, kind, float(cost), conv_id=conv or "", basis=basis or "",
                        intent=(intent or "")[:120], actor=(actor or "")[:120], key_fp=fp, chain=chain,
                        project=proj or "", occurred_at=now, source="gate", in_tok=in_tok, out_tok=out_tok,
                        reasoning_tok=reasoning_tok, price_basis=price_basis)


def record_rejected_provider_call_event(provider, model, failure_kind, status_code, *, intent=None,
                                        project=None, conv_id=None):
    """Record one provider rejection that completed before any billable usage existed."""
    from ...ledger import NON_BILLED_FAILURE_KIND, live_dedup_key
    proj = project if project is not None else _project()
    conv = conv_id if conv_id is not None else _conv()
    try:
        key_fp = config.key_fingerprint(provider)
    except Exception:
        key_fp = ""
    actor = ""
    chain = ""
    try:
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
        current_call = _call_corpus_accessors.resolve_calls_current()
        intent = intent if intent is not None else (current_call.get("intent") or "")
        actor = _call_corpus_accessors.resolve_calls_caller() or ""
        chain = current_call.get("chain") or ""
    except Exception:
        intent = intent or ""
    occurred_at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    event = {
        "provider": provider or "?", "model": model or "?", "conv_id": conv or "",
        "key_fp": key_fp, "intent": (intent or "")[:120], "actor": actor[:120], "chain": chain[:120],
        "cost_type": NON_BILLED_FAILURE_KIND, "billed": 0, "status": "posted",
        "in_tok": 0, "out_tok": 0, "num_calls": 1,
        "tags": {"failure_kind": failure_kind, "status_code": status_code},
        "occurred_at": occurred_at, "ts_utc": occurred_at,
        "dedup_key": live_dedup_key(occurred_at), "source": LIVE_GATE_SOURCE,
        "recorded_by": LIVE_GATE_SOURCE,
    }
    _attribute(event, proj or "")
    _ledger().record_event(event, venv=sys.prefix)


def reconcile_money_batch_estimate(provider, model, intent, in_tok, out_tok, cost):
    """Auditably revise the newest open gate estimate to the measured batch actual; never delete or clamp rows."""
    from ...ledger_writer import current_ledger_writer_connection, run_ledger_write
    if current_ledger_writer_connection() is None:
        return run_ledger_write(lambda: reconcile_money_batch_estimate(provider, model, intent, in_tok, out_tok, cost))
    led = _ledger()
    with _lock:
        row = led._conn.execute(
            "SELECT id FROM spend_events WHERE source='gate' AND cost_type='batch' AND cost_basis='estimate' "
            "AND provider=? AND model=? AND intent IS ? ORDER BY rowid DESC LIMIT 1",
            (provider, model, intent or "")).fetchone()
        if not row:
            return False
        led.update(row[0], {"batch_usd": str(cost), "in_tok": None if in_tok is None else int(in_tok),
                            "out_tok": None if out_tok is None else int(out_tok),
                            "cost_basis": "billed", "status": "reconciled"},
                   actor="batch_collect", reason="provider-measured usage collected", pass_="collect")
    return True


def __getattr__(name):
    """Load background snapshot retention only when the owner requests it."""
    if name == "retain_verified_full_snapshots":
        from spendguard.platform import retain_verified_full_snapshots
        return retain_verified_full_snapshots
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def snapshot(reason="", keep=None, force=False, *, compact_source=None, compact_target=None):
    """Copy the ledger database aside BEFORE anything mutates it. Returns the path, or None.

    WHY THIS EXISTS. On 2026-08-10 a guard test overwrote ~/.spendguard/config.json — 9KB of settings
    replaced by a 26-byte probe — and there was no backup to restore from: the machine's off-site job
    mirrors ~/.claude only, and this directory holds the ledger itself (43,488 rows, $24,515 recorded at
    the time). Every re-attribution and quarantine that day ran against data with no recovery path.

    A mutation without a recovery path is not a change, it is a gamble. sqlite's own backup API is used so
    a snapshot taken while another process is mid-write is still consistent — a torn copy would be a backup
    that only fails when you need it.

    ``keep`` is retained for callers' compatibility. Recovery copy retention is
    performed by the background owner only after a newer copy is verified."""
    from .disk_guard import require_disk_space
    from .spend_refusal_error import SpendGateRefused

    # Offline reclaim extends this copy boundary, but MUST NOT reuse/prune a
    # snapshot or swallow an error. The caller owns locking and verification.
    if compact_source is not None or compact_target is not None:
        if compact_source is None or compact_target is None:
            raise ValueError("compact snapshot requires both source handle and target")
        require_disk_space(compact_target)
        compact_source.execute("VACUUM INTO ?", (str(compact_target),))
        return str(compact_target)
    import datetime as _dt
    import sqlite3 as _sq
    try:
        src = config.db_path()
        from spendguard.platform import platform_accessors as _platform_accessors
        d = _platform_accessors.resolve_mark_distribution_ephemeral_dir(config.HOME / "snapshots")
        # THROTTLE — a snapshot is a FULL-DB copy. Before this, the scheduled reconcile's reattribute took one on
        # EVERY run, so a full backup landed ~every 45 min and keep=4 rotated through in ~3h (measured 2026-10-08:
        # the snapshot set fully regenerated between two glances). A routine mutation only needs a RECENT recovery
        # point, not a fresh full copy each time — so reuse the newest snapshot when it is younger than
        # safety.snapshot_min_interval_hours (default 24 → one per day). force=True (the destructive DELETE ops via
        # snapshot_once) always takes a fresh one; the invariant 'a mutation has a backup to restore from' holds
        # either way. The authoritative DEEP history is the daily consistent LIVE-DB copy the B2 job pushes.
        if not force:
            try:
                _recent = max((f.stat().st_mtime for f in d.glob("spend-*.db")), default=0.0)
                _min_h = float(config._cfg_get("safety", "snapshot_min_interval_hours", 24))
                # This measures age from a snapshot file's modification time.
                if _recent and (time.time() - _recent) < max(0.0, _min_h) * 3600.0:
                    _newest = max(d.glob("spend-*.db"), key=lambda f: f.stat().st_mtime)
                    return str(_newest)                  # a recent snapshot already protects this mutation — reuse it
            except Exception:
                pass
        stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        tag = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in (reason or "pre-mutation"))[:40]
        dst = d / f"spend-{stamp}-{tag}.db"
        require_disk_space(dst)
        import os as _os
        import uuid as _uuid
        _stage = d / f"{dst.stem}.{_uuid.uuid4().hex}.partial"
        _fd = _os.open(_stage, _os.O_CREAT | _os.O_EXCL | _os.O_WRONLY, 0o600)
        _os.close(_fd)
        try:
            with _sq.connect(src) as _s, _sq.connect(_stage) as _t:
                _s.backup(_t)                    # consistent even under a concurrent writer
            dst = pathlib.Path(_stage).with_suffix(".db")
            _os.link(_stage, dst)                # atomic publication; never overwrite a recovery point
        finally:
            pathlib.Path(_stage).unlink(missing_ok=True)
        return str(dst)
    except SpendGateRefused:
        raise
    except Exception as e:
        import sys as _sys
        _sys.stderr.write(f"[budget] WARN could not snapshot the ledger before mutating it "
                          f"({type(e).__name__}: {str(e)[:80]}) — the change is NOT protected.\n")
        return None


from .budget_reattribution import reattribute_providers  # noqa: F401  (compat re-export: tail resolver lambda + a test call budget.reattribute_providers bare)


@_consumer_aggregate_snapshot
def projects_for_conv(conv):
    """Distinct repos (projects) THIS conversation touched — its workload spend. Powers the contextual receipt's
    collapsed view (a conversation can span repos; this very chat touched llm-spendguard + manga2anime + lmm)."""
    if not conv:
        return []
    return _ledger().distinct("project_primary", where={"conv_id": str(conv), "is_meta": 0})


@_consumer_aggregate_snapshot
def all_projects():
    """All repos with workload spend (the expanded all-repos view) — excludes meta + reconciliation-mirror rows."""
    return _ledger().distinct("project_primary", where={"is_meta": 0, "reconciled": 0})


_SNAPPED = set()


def snapshot_once(reason):
    """Snapshot the ledger before the first destructive write of a given KIND in this process.

    snapshot() has existed since the config.json incident and was called from exactly ONE place, while SIX
    functions issue a DELETE against the ledger. That is the same shape as `keep_backups=0`: the capability
    was built, made opt-in, and then not opted into — so the protection existed everywhere in principle and
    nowhere in practice. Deduped per reason so a reconcile that clears rows for forty days takes one
    snapshot, not forty."""
    import os as _os
    import sys as _sys
    from . import admission_accessors as _recovery_accessors
    run = _recovery_accessors._recovery_run.get()
    if run is not None and run.get("snapshot"):
        return None
    if run is None and reason in _SNAPPED:
        return None
    try:
        # True-down has a separate row-level restore point; its full copy is a
        # periodic safety net. Other destructive operations retain fresh copies.
        p = snapshot(reason=reason, force=reason != "clear-true-down")
    except Exception as e:
        p, err = None, f"{type(e).__name__}: {str(e)[:80]}"
    else:
        err = "" if p else "snapshot() returned no path"
    if p:
        if run is not None:
            run["snapshot"] = p
        else:
            _SNAPPED.add(reason)
        _sys.stderr.write(f"  ledger snapshot before {reason}: {p}\n")
        return p
    # FAIL CLOSED. The first cut of this printed a note and let the DELETE proceed, which makes the whole
    # thing decorative: the caller believes a recovery path exists precisely when it does not, and that is
    # the same "protection that exists in principle and nowhere in practice" this function was written to
    # end. A destructive write with no backup is not a change, it is a gamble — so it does not happen unless
    # somebody says so out loud.
    if _os.environ.get("SPENDGUARD_ALLOW_UNSNAPSHOTTED") == "1":
        _sys.stderr.write(f"  ⚠ proceeding with {reason} WITHOUT a ledger snapshot ({err}) — "
                          f"SPENDGUARD_ALLOW_UNSNAPSHOTTED=1 was set.\n")
        return None
    raise RuntimeError(
        f"refusing {reason}: the ledger could not be snapshotted first ({err}). This deletes money rows and "
        f"there would be no way back. Fix the snapshot target (disk space / permissions on "
        f"{config.HOME}), or set SPENDGUARD_ALLOW_UNSNAPSHOTTED=1 to proceed without one.")


def ingest_remote(label, project, rows):
    """Roll a REMOTE box's realtime spend into the local ledger, IDEMPOTENTLY. Deletes any prior rows for this box
    (conv_id='remote:<label>') then inserts the current ones — so re-syncing a box REPLACES, never double-counts
    (a box's captioning runs on a real API key → actual-$ billed, attributed to its project). Returns (n, total)."""
    snapshot_once("ingest-remote")           # DELETEs money rows — never without a recovery path
    conv = "remote:" + str(label)
    proj = (project or "").strip().lower()
    n, total = 0, 0.0
    # REPLACE into spend_events (the money-of-record): drop this box's prior rows, then re-book the current ones,
    # so re-syncing a box never double-counts. remote_dec / by_key (this box's only readers) read spend_events.
    ledger = _ledger()
    with ledger.bulk():
        ledger.delete(where={"conv_id": conv}, actor="ingest_remote", reason="re-sync remote box (replace)")
        for i, r in enumerate(rows or []):
            cost = float(r.get("cost") or 0)
            if not cost:
                continue
            day = r.get("day") or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
            _record_spend_event(r.get("provider") or "?", r.get("model") or "?", "remote", cost, conv_id=conv,
                                project=proj, occurred_at=day + "T00:00:00+00:00", source="remote",
                                dedup_suffix=":%s:%d" % (conv, i), maintenance_ledger=ledger)
            n += 1; total += cost
    return n, total


from .admission_accessors import (_RECONCILED, _TRUE_DOWN_CONV, QUARANTINE_CONV, BASIS_ASSUMED,
                                  BASIS_BILLED, BASIS_ESTIMATE, BASIS_RECONSTRUCTED,
                                  BASIS_UNPRICED)
# Realtime reconcile marker models (ledger_sync's _RT_MARKER/_RT_ORACLE_MARKER/_RT_RECON_MARKER — a drift guard in
# tests/test_true_down.py asserts the two stay identical). These rows MIRROR truth from another source (gate log /
# admin oracle / conversational reconstruction), so exclude_reconciled must drop them along with _RECONCILED — the
# trust check compares "what the gate recorded live" against those very sources, and counting a mirror row on the
# recorded side double-counts it (the $13.74 realtime drift bug).
_RT_MARKERS = ("(realtime-history)", "(realtime-oracle)", "(realtime-reconstructed)")
_MARKER_MODELS = (_RECONCILED,) + _RT_MARKERS
# True-down correction rows carry the REAL model (so by_dims NETS them against the estimate rows per
# (day,provider,model,kind,project) — the server ingest clamps negative cost, so a standalone negative marker-model
# row would be dropped there) and mark themselves via conv_id instead.
# UNPRICED — a call we could not price. It is the MIRROR of quarantine: quarantine holds money that cannot be
# real, this holds real usage whose price is unknown. Both must stay out of the total, and both must be SHOWN,
# because $0 and "we don't know" are different claims and only one of them is true here.
UNPRICED_CONV = "(unpriced)"

# BASIS — what KIND of number a row is. Every displayed figure needs this, or the reader has to infer it from
# the row's shape and gets it wrong: "the receipt reads as $12,000" was exactly that. Not a confidence score
# and not a judgement — it is a fact about where the number came from, known at write time by the writer.
BASES = (BASIS_ESTIMATE, BASIS_BILLED, BASIS_ASSUMED, BASIS_RECONSTRUCTED, BASIS_UNPRICED)


# charge `kind` → (spend_events money-kind, is_meta). meta is a FLAG on a realtime row, not its own money
# column. THE one mapping — used by the live gate write AND the bulk migration, so the two cannot drift.
_KIND_TO_EVENT = {"realtime": ("realtime", 0), "batch": ("batch", 0), "meta": ("realtime", 1),
                  "remote": ("remote", 0), "est_chat": ("est_chat", 0),
                  # subscription (the flat plan fee) + est_chat (plan-covered usage value) each have their OWN money
                  # column and are valid kinds in record_event / _KIND_TO_USD; without these two entries a
                  # subscription charge fell through to ('realtime', 0) and a flat plan fee was silently
                  # misclassified as metered API spend. Lane rows are $0 so existing rows are unaffected.
                  "subscription": ("subscription", 0), "sub": ("subscription", 0),
                  # external: non-token cost from an MCP/tool call or an external paid API — a REAL $ axis of its own
                  # (BILLED_USD_COLS), kept apart from LLM token spend, GPU/remote, and the subscription fee.
                  "external": ("external", 0), "tool": ("external", 0), "mcp": ("external", 0)}


def charge_to_event(provider, model, kind, cost, conv_id="", basis="", intent="", actor="", key_fp="", chain=""):
    """THE single charge → spend_event field mapping, faithful and in ONE place so the live gate write and the
    one-time migration can never disagree about what a charge MEANS. Returns the money/role/basis fields of a
    spend_event; the caller adds attribution (org/team/project), identity (dedup_key), and provenance (source).

    The role of a charge (meta / reconciliation / impossible-quarantine / unpriced / true-down) is derived here
    from the same signals the legacy `charges` ledger used — kind, a marker model, a sentinel conv_id, the
    basis — and mapped onto the typed spend_events representation:
      • meta            → is_meta=1 (realtime money column)          (excluded from workload totals)
      • reconciliation  → reconciled=1 + recon_marker=<model>        (mirror of provider/gate truth)
      • quarantine      → status='void'                              (impossible estimate; kept, not counted)
      • unpriced        → cost_basis='unpriced', NO money column     ($ unknown ≠ $0; a forensic marker)
      • true-down       → a negative money value, status posted      (nets the estimate down)
    cost_basis carries the WHAT-KIND-OF-NUMBER axis (the charge's own `basis`), never the role — blank stays
    blank ('unlabelled'), never silently promoted to billed."""
    rec_kind, is_meta = _KIND_TO_EVENT.get((kind or "realtime").lower(), ("realtime", 0))
    reconciled = 1 if model in _MARKER_MODELS else 0
    is_quarantine = (conv_id == QUARANTINE_CONV)
    cbasis = (basis or "").strip().lower()
    is_unpriced = (not cost) and (conv_id == UNPRICED_CONV or cbasis == BASIS_UNPRICED)
    if is_unpriced:
        cost_basis = BASIS_UNPRICED
    elif cbasis in BASES:
        cost_basis = cbasis
    else:
        cost_basis = ""
    ev = {
        "provider": provider or "?", "model": model or "?",
        "conv_id": conv_id or "", "key_fp": key_fp or "",
        "intent": (intent or "")[:120], "actor": (actor or "")[:120], "chain": (chain or "")[:120],
        "is_meta": is_meta, "reconciled": reconciled,
        "recon_marker": model if reconciled else None,
        "status": "void" if is_quarantine else ("reconciled" if reconciled else "posted"),
        # est_chat is subscription-COVERED usage VALUE — no $ out the door, so it is NOT billed (it stays out of every
        # real-$ total via BILLED_USD_COLS AND via this flag). Every other kind is real money → billed.
        "cost_basis": cost_basis, "billed": 0 if rec_kind == "est_chat" else 1,
    }
    if is_unpriced:
        ev["cost_type"] = rec_kind
        ev["usd"] = None                                   # price unknown → no money column; a $0 forensic marker
    else:
        ev["kind"] = rec_kind
        ev["usd"] = cost                                   # real cost (incl. negative true-down corrections)
    return ev


UNFINISHED_FLOOR_EVENT_COLUMNS = frozenset((
    "source", "cost_type", "cost_basis", "provider", "model", "intent", "realtime_usd_nano", "call_id", "status", "day"))


def _booked_unfinished_floor_usd(ledger, calls, since=None):
    """Sum the input floors of these unfinished calls that the money ledger already holds.

    The recorder books a floor without the call's id, so open calls and unlinked events pair by provider, model,
    intent and floor from the first call's day on. More events than calls is ambiguous, and a ledger without these
    columns holds no such pairing; nothing is subtracted then: an estimate may be too high, never too low.
    """
    from ...store.reference_data import NANO_USD_PER_USD, normalized_price_model_id
    if not UNFINISHED_FLOOR_EVENT_COLUMNS <= {
            row[1] for row in ledger._conn.execute("PRAGMA table_info(spend_events)")}:
        return 0.0
    twins = collections.Counter()
    first_day = {}
    for call in calls:
        if call["input_cost_floor_nano"] and call["model"]:
            key = (call["provider"], call["model"], call["intent"] or "", call["input_cost_floor_nano"])
            twins[key] += 1
            first_day.setdefault(key, str(call["ts"] or "")[:len("YYYY-MM-DD")])
    booked_nano = 0
    for key, open_calls in twins.items():
        provider, model, intent, floor_nano = key
        booked = ledger._conn.execute(
            "SELECT COUNT(*) FROM spend_events WHERE source=? AND cost_type='realtime' AND cost_basis IN (?,'') "
            "AND provider=? AND model IN (?,?) AND intent=? AND realtime_usd_nano=? AND COALESCE(call_id,'')='' "
            "AND COALESCE(status,'') NOT IN ('void','reversed') AND day>=?",
            (LIVE_GATE_SOURCE, _admission_accessors.resolve_budget_basis_estimate(), provider, model,
             normalized_price_model_id(model), intent, floor_nano, max(str(since or ""), first_day[key]))).fetchone()[0]
        if booked <= open_calls:
            booked_nano += booked * floor_nano
    return booked_nano / NANO_USD_PER_USD


def _is_meta_call(call):
    """spendguard's own calls sit on the separate meta cap."""
    return (call["intent"] or "").startswith("spendguard:")


def _with_unfinished_calls(ledger, measured, since=None, project=None, selects=lambda call: not _is_meta_call(call)):
    """Carry the scope's unfinished calls beside a measured total, from the same snapshot.

    The total stays measured. A budget adds the exposure's estimate; a report shows it on its own line. A call row
    does not record its conversation, so a conversation total carries the unfinished calls of its wider scope.
    """
    from spendguard.store.spend_search.ledger_read_contracts import UnfinishedCallExposure, attach_unfinished_exposure
    from spendguard.store.spend_search.ledger_read_accessors import resolve__read_unfinished_call_exposure
    unfinished = resolve__read_unfinished_call_exposure(ledger._conn, since, project).matching(selects)
    if not unfinished.count:
        return measured
    return attach_unfinished_exposure(measured, UnfinishedCallExposure(
        unfinished.rows, _booked_unfinished_floor_usd(ledger, unfinished.rows, since)))


@budget_projection_snapshot
def unfinished_calls_since(day):
    """The workload's unfinished calls since `day`, for an install that keeps no money ledger."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve__read_unfinished_call_exposure
    return resolve__read_unfinished_call_exposure(_ledger()._conn, day).matching(lambda call: not _is_meta_call(call))


@finite_budget_projection
def unfinished_calls_exceeded(process_spend, pending):
    """The daily or monthly cap exceeded once unfinished calls are counted, or None when there are none.

    Without a money ledger nothing else is known across processes, so the caps see this process's spend and the
    unfinished calls recorded in the calls ledger. An input floor this process already counted stays in both, so the
    projection can be too high by that floor, never too low.
    """
    if not pathlib.Path(config.db_path()).exists():
        return None
    from spendguard.store.spend_search.ledger_read_contracts import attach_unfinished_exposure
    daily, monthly = (unfinished_calls_since(_utc().strftime(window)) for window in ("%Y-%m-%d", "%Y-%m-01"))
    if not (daily.count or monthly.count):
        return None
    return _first_budget_breach(attach_unfinished_exposure(float(process_spend), daily),
                                attach_unfinished_exposure(float(process_spend), monthly), pending)


class BudgetBreach(tuple):
    """(scope, cap, projected) of an exceeded budget, carrying the unfinished calls counted in the projection."""

    unfinished_exposure = None


def _first_budget_breach(daily, monthly, pending, kind="llm"):
    """The first cap that measured spend, unfinished-call estimates and the pending cost together exceed."""
    from spendguard.store.spend_search.ledger_read_contracts import unfinished_exposure_of
    checks = []
    if kind in ("llm", "compute"):
        checks.append((f"{kind}-daily", config.class_cap(kind, "daily"), daily))
        checks.append((f"{kind}-monthly", config.class_cap(kind, "monthly"), monthly))
    # Through the NAMED accessors, so `config.daily_cap`/`config.monthly_cap` are the one place each ceiling
    # is defined rather than two spellings of the same lookup. The unwired-capability scan flagged
    # monthly_cap as an unenforced control — it was wrong about the impact (the ceiling IS checked, right
    # here, via class_cap) but right that the accessor had no caller, which is how a reader grepping for
    # `monthly_cap` concludes nothing enforces it and writes a second one.
    checks.append(("total-daily", config.daily_cap(), daily))
    checks.append(("total-monthly", config.monthly_cap(), monthly))
    for scope, capv, measured in checks:
        require_finite_budget_value((capv, measured, measured + pending))
        if capv is None:
            continue
        unfinished = unfinished_exposure_of(measured)
        projected = measured + unfinished.estimated_usd + pending
        require_finite_budget_value(projected)
        if projected > capv:
            breach = BudgetBreach((scope, capv, projected))
            breach.unfinished_exposure = unfinished
            return breach
    return None


@bind_ledger_query_deadline
@budget_projection_snapshot
def spent_since(day, project=None, conv=None, *, deadline_s=config.LEDGER_QUERY_DEADLINE_S, read_only=False,
                include_estimates=False):
    """Gate-recorded workload $ since `day` — the LLM cap's number, now read from spend_events via the single
    `_COUNTABLE` filter (batch+realtime, excluding meta / reconciliation / voided-impossible / reconstructed).
    `deadline_s` optionally bounds this aggregate by a relative wall-clock duration; expiry raises
    LedgerQueryDeadline rather than returning an incomplete spend value.
    Optionally SCOPE to a `project` (repo) and/or `conv` (conversation) — the receipt uses this to show what is
    relevant to the current repo/conversation, not a global sum.
    A cold consumer automatically uses a bounded read-only snapshot, without
    initializing or migrating the writer. Every projection uses the same
    committed snapshot seam, including reads initiated by deferred writers.
    Unfinished calls are not in the number: it carries them with their estimate (unfinished_exposure_of).
    ``read_only`` remains accepted for compatibility with snapshot consumers.

    Repointed onto spend_events (the money-of-record). This is LLM-only by construction: GPU/remote spend has
    its OWN cap (resources.compute_exceeded) and is no longer lumped into the LLM total as the old
    countable_charges view did (charges carried no remote rows, so the live number is unchanged)."""
    where = {}
    if project is not None:
        where["project_primary"] = normalize_ledger_project_id(project)
    if conv is not None:
        where["conv_id"] = str(conv)
    spend_ledger = _ledger()
    spend_total = float(spend_ledger.spent_dec(since=day, where=where or None, deadline_s=deadline_s,
                                             **({"include_estimates": True} if include_estimates else {})))
    return _with_unfinished_calls(spend_ledger, spend_total, day, project)


@_consumer_aggregate_snapshot
def input_cache_split(since=None, project=None, conv=None):
    """Measured input-token cache axes across live ledger rows: read, write, and total processed input.

    The ledger's canonical Claude Code shape is fresh `in_tok` plus the two independent cache columns, so the
    denominator is their sum. Include reconstructed subscription rows because their transcript usage is the primary
    measured cache evidence; exclude reconciliation mirrors so the same usage is not counted twice. The two cache
    axes stay separate and are never inferred."""
    from ...ledger import LLM_USD_COLS
    where = {}
    if project is not None:
        where["project_primary"] = str(project).strip().lower()
    if conv is not None:
        where["conv_id"] = str(conv)
    rows = _ledger().sum_by("day", cols=LLM_USD_COLS, filt="COALESCE(reconciled,0)=0", since=since,
                            where=where or None, int_cols=["in_tok", "cache_read_tok", "cache_write_tok"])
    read = sum(int(v.get("cache_read_tok") or 0) for v in rows.values())
    write = sum(int(v.get("cache_write_tok") or 0) for v in rows.values())
    total = sum(int(v.get("in_tok") or 0) + int(v.get("cache_read_tok") or 0)
                + int(v.get("cache_write_tok") or 0) for v in rows.values())
    return {"cache_read_tok": read, "cache_write_tok": write, "input_tok": total,
            "cache_read_share": (read / total if total else 0.0),
            "cache_write_share": (write / total if total else 0.0)}


def read_receipt_project_spend_slice(windows, *, project_bounds=None):
    """Read a range of normalized project spend keys from the committed ledger."""
    with budget_projection_reader() as ledger:
        return ledger.receipt_all_project_detail_rows(min(windows.values()), project_bounds=project_bounds)


def read_receipt_project_settlement_slice(windows, *, project_bounds=None):
    """Read a range of raw project settlement keys from the committed ledger."""
    from ...store.money_ledger import read_receipt_settlement_rollup_by_project, reporting_rollup_open_day
    with budget_projection_reader() as ledger:
        boundary = reporting_rollup_open_day(ledger._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
        return {key: read_receipt_settlement_rollup_by_project(
            ledger._conn, since, boundary, project_bounds=project_bounds) for key, since in windows.items()}


def encode_receipt_settlement_slice(settlements):
    """Keep call-time evidence when a slice is persisted as JSON."""
    return {key: {"values": dict(values), "disclosure": (
        values.call_time_disclosure.to_dict() if hasattr(values, "call_time_disclosure") else None)}
        for key, values in settlements.items()}


def decode_receipt_settlement_slice(encoded):
    """Restore call-time evidence carried by a persisted settlement slice."""
    from ...store.spend_search import CallTimeBoundDisclosure, CallTimeDisclosure, attach_call_time_disclosure
    result = {}
    for key, item in encoded.items():
        values = item["values"]
        evidence = item["disclosure"]
        if evidence is not None:
            disclosure = CallTimeDisclosure(evidence["rule_id"], tuple(
                CallTimeBoundDisclosure(**bound) for bound in evidence["bounds"]))
            values = attach_call_time_disclosure(
                {project: attach_call_time_disclosure(dict(value), disclosure) for project, value in values.items()},
                disclosure)
        result[key] = values
    return result


def receipt_grouped_project_spend_measures(projects, windows, *, project_bounds=None, settlement_bounds=None,
                                           selected_project=None):
    """Read per-project receipt spend, reconciliation, and cache measures in grouped passes."""
    # Keep both reads in the same committed snapshot for the unsliced public path.
    from ...store.money_ledger import read_receipt_settlement_rollup_by_project, reporting_rollup_open_day
    with budget_projection_reader() as ledger:
        normalized_project = normalize_ledger_project_id(selected_project) if selected_project is not None else None
        project_rows = ledger.receipt_all_project_detail_rows(min(windows.values()), project_bounds=project_bounds,
                                                              selected_project=normalized_project)
        boundary = reporting_rollup_open_day(ledger._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
        settlements = {key: read_receipt_settlement_rollup_by_project(
            ledger._conn, since, boundary, project_bounds=settlement_bounds, selected_project=selected_project)
            for key, since in windows.items()}
    return assemble_receipt_project_spend_measures(projects, windows, project_rows, settlements)


def assemble_receipt_project_spend_measures(projects, windows, project_rows, settlements):
    """Assemble project measures from complete independently collected slices."""
    from decimal import Decimal
    from ...store.money_ledger import LLM_USD_COLS
    from ...store.reference_data import NANO_USD_PER_USD

    results = {}
    for project in projects:
        rows = project_rows.get(normalize_ledger_project_id(project), ())
        api_nano = dict.fromkeys(windows, 0)
        positive = dict.fromkeys(windows, 0)
        negative = dict.fromkeys(windows, 0)
        counts = dict.fromkeys(windows, 0)
        token_days = {}
        for row in rows:
            day, meta, reconciled, status, marker, sign = row[:6]
            amount = sum(int(value or 0) for value in row[6:6 + len(LLM_USD_COLS)])
            event_count, basis = row[-2:]
            active = status not in ("void", "reversed")
            for window, boundary in windows.items():
                if day < boundary or not active:
                    continue
                if not meta and not reconciled and basis != "reconstructed":
                    api_nano[window] += amount
                if not meta and reconciled == 1 and marker == _RECONCILED:
                    if sign > 0:
                        positive[window] += amount
                    elif sign < 0:
                        negative[window] += amount
                    counts[window] += event_count
            if day >= windows["month"] and active and not reconciled:
                token_values = row[-5:-2]
                token_day = token_days.setdefault(day, [0, 0, 0])
                for index, value in enumerate(token_values):
                    token_day[index] = (None if token_day[index] is None or value is None
                                        else token_day[index] + value)
        api = {window: float(Decimal(value) / Decimal(NANO_USD_PER_USD)) for window, value in api_nano.items()}
        splits = {}
        for window in windows:
            provider = float(Decimal(positive[window]) / Decimal(NANO_USD_PER_USD))
            over = float(Decimal(abs(negative[window])) / Decimal(NANO_USD_PER_USD))
            splits[window] = {"reconciled_provider": provider, "over_attribution": over,
                              "reconciliation_count": counts[window], "gate_recorded": api[window],
                              "api_total": api[window] + provider - over}
        provenance = {"api_provenance": splits} if any(counts.values()) else {}
        tokens = [sum(int(values[index] or 0) for values in token_days.values()) for index in range(3)]
        read, write = tokens[1:]
        total = sum(tokens)
        cache = {"cache_read_tok": read, "cache_write_tok": write, "input_tok": total,
                 "cache_read_share": read / total if total else 0.0,
                 "cache_write_share": write / total if total else 0.0}
        coverage = {key: values.get(project, {"n": 0, "input_cost_floor": None})
                    for key, values in settlements.items()}
        results[project] = {"api": api, "provenance": provenance, "input_cache": cache,
                            "settlements": coverage}
    return results


@bind_ledger_query_deadline
@budget_projection_snapshot
def spent_by_job(job, since=None, *, deadline_s=config.LEDGER_QUERY_DEADLINE_S):
    """Gate-recorded billed LLM $ for ONE job/run tag — the rows whose `chain` == `spendguard.context(chain=<job>)`.
    This is the concurrency-SAFE "my spend": the chain is per-run, so a job's total never sweeps in a CONCURRENT run
    that happens to share the intent (the collision that made `spent_since` filtered by intent over-count). Read from
    spend_events via the same `_COUNTABLE` filter spent_since uses (batch+realtime; excludes meta / reconciliation /
    voided / reconstructed). $0, read-only; 0.0 for an empty job. `since` optionally bounds it to an accounting day on."""
    if not job:
        return 0.0
    job_ledger = _ledger()
    job_spend_total = float(job_ledger.spent_dec(since=since, where={"chain": str(job)}, deadline_s=deadline_s))
    return _with_unfinished_calls(job_ledger, job_spend_total, since,
                                  selects=lambda call: call["chain"] == str(job) and not _is_meta_call(call))


@bind_ledger_query_deadline
@budget_projection_snapshot
def spent_all_time(*, deadline_s=config.LEDGER_QUERY_DEADLINE_S):
    """Running total of ALL gate-recorded countable LLM billed-$ to date — the flow-receipt BASELINE, read at a
    flow's enter and its exit so the DELTA is what that flow spent (calls.context / receipt.emit_flow). Memoized
    on a ledger-freshness token (SpendLedger.running_llm_total_dec), so opening many flow contexts no longer
    re-sums the whole 356k-row ledger each time. Same number as the old spent_since('1970-01-01') idiom — which
    forced a full SCAN of spend_events on every context enter — without the scan."""
    total_ledger = _ledger()
    return _with_unfinished_calls(total_ledger, float(total_ledger.running_llm_total_dec(deadline_s=deadline_s)))


@_consumer_aggregate_snapshot
def suspect_batches(since):
    """Batch spend since `since`, with the token counts, so an operator can SEE the arithmetic behind a number
    they doubt. `row` is the spend_events id — the exact handle for `spendguard quarantine --row`. Batch rows
    come from in_category('batch') (the batch money column populated — the schema's own definition), and the
    tokens live on the row (in_tok/out_tok) so there's no `calls` join; `actor` carries the caller."""
    rows = _ledger().in_category("batch", since=since)
    out = [{"row": r["id"], "ts": r["ts_utc"], "day": r["day"], "provider": r["provider"] or "?",
            "model": r["model"] or "?", "cost": float(r["batch_usd"] or 0), "project": r["project_primary"] or "",
            "conv_id": r["conv_id"] or "", "in_tok": r["in_tok"], "out_tok": r["out_tok"], "caller": r["actor"] or ""}
           for r in rows]
    return sorted(out, key=lambda x: -x["cost"])


from .budget_quarantine import quarantine_charge, unquarantine_charge  # noqa: F401  (compat re-exports: cli + recover callers resolve budget.quarantine_charge / budget.unquarantine_charge)


@_consumer_aggregate_snapshot
def unpriced_since(day):
    """[{provider, model, calls}] of calls recorded with NO price since `day` — the cost_basis='unpriced' rows.
    The tokens are real; only the dollars are unknown. Surfacing this is the difference between "we spent $0"
    and "we cannot tell you what we spent" — and the second one is actionable (`spendguard price <model> …`)."""
    res = _ledger().sum_by(["provider", "model"], since=day, where={"cost_basis": "unpriced"})
    out = [{"provider": p or "?", "model": m or "?", "calls": v["n"]} for (p, m), v in res.items()]
    return sorted(out, key=lambda x: -x["calls"])


from .budget_unpriced import record_unpriced, reprice_unpriced  # noqa: F401  (compat re-exports: sink wiring + budget.reprice_unpriced callers resolve the moved names)

def run_admission_cost_kind_repair(*args, **kwargs):
    """Dispatch cost-kind repair through the admission budget seam."""
    from .budget_cost_kind_repair import repair_untyped_cost_kinds
    return repair_untyped_cost_kinds(*args, **kwargs)


@_consumer_aggregate_snapshot
def quarantined_since(day):
    """[{day, provider, model, cost, project, n}] of QUARANTINED rows (status=void) since `day` — estimates the
    gate proved impossible. They are kept (forensics: what the estimator claimed, and when) and excluded from
    every total, so the honest thing is to SHOW them rather than let them vanish. include_void: these ARE the
    voided rows, which every other reader excludes."""
    res = _ledger().sum_by(["day", "provider", "model", "project_primary"], since=day,
                           where={"status": "void"}, include_void=True)
    out = [{"day": d, "provider": p or "?", "model": m or "?", "cost": float(v["usd"]), "project": pr or "", "n": v["n"]}
           for (d, p, m, pr), v in res.items()]
    return sorted(out, key=lambda x: -x["cost"])


def _receipt_snapshot_rollup(since, until):
    """Read receipt estimates through the current consumer snapshot."""
    return _ledger().receipt_rollup_groups(since, until)


_receipt_snapshot_rollup = _consumer_aggregate_snapshot(_receipt_snapshot_rollup, preserve_timeout=True)


@_consumer_aggregate_snapshot
def by_basis(day):
    """{basis: {'cost': $, 'n': rows}} since `day` — how much of the headline is a projection vs a bill, read
    from cost_basis on spend_events. Excludes meta + reconciliation mirrors + quarantine (void) + unpriced.
    Unlabelled legacy rows come back under '' and are shown as unknown, never folded into 'billed'."""
    from datetime import date
    return _ledger().receipt_rollup_groups(day, date.max.isoformat(), basis=True)


# ── reconciliation: make the LOCAL ledger reflect PROVIDER-billed truth (the gap = ungoverned/pre-ledger spend) ──
from .budget_reconciliation import (  # noqa: F401  (compat re-exports: tail resolver lambdas + tests resolve bare names)
    by_provider_day, reconciled_by_project, gate_by_project_day, record_reconciled, clear_reconciled,
)


@_consumer_aggregate_snapshot
def _read_receipt_reconciliation(windows, gate_api, project=None, conv=None):
    """Read signed reconciliation totals for the receipt's windows and scope."""
    where = {}
    if project is not None:
        where["project_primary"] = normalize_ledger_project_id(project)
    if conv is not None:
        where["conv_id"] = str(conv)
    return _ledger().receipt_reconciliation_totals(
        windows, gate_api, _RECONCILED, where=where, unattributed_project=_admission_accessors.UNATTRIBUTED_PROJECT)


def receipt_reconciliation(windows, gate_api, gaps, project=None, conv=None):
    """Report an unavailable reconciliation read as a named receipt gap."""
    from ...store.money_ledger import ReceiptRollupNotReady
    try:
        totals = _read_receipt_reconciliation(windows, gate_api, project=project, conv=conv)
        return {"api_provenance": totals} if any(split.get("reconciliation_count") for split in totals.values()) else {}
    except ReceiptRollupNotReady:
        raise
    except Exception as error:
        gaps.append(f"CAPTURE GAP: reconciliation provenance unavailable: {error!r}")
        return {}


# ── estimate→actual true-down (ledger_sync.true_down writes these; the gate's batch rows are PRE-SUBMIT
#    estimates, so once the provider bills the actuals the ledger must come down to the billed truth) ──
from .budget_true_down import (  # noqa: F401  (compat re-exports: resolver lambdas + test/callers resolve bare names)
    gate_batch_cells, record_true_down, clear_true_down, clear_readable_true_down,
)


# ── spendguard's own advisor LLM use (segregated: own cap, own line, excluded from workload) ──
def record_meta(provider, model, cost, **observations):
    # spendguard's OWN spend → the llm-spendguard project, kept distinct by kind='meta' (NOT a separate project tag).
    return record_charge(provider, model, "meta", cost, project="llm-spendguard", **observations)


def record_external_cost(provider, service, cost, conv_id=None, intent=None, actor=None, project=None):
    """Record ONE non-token EXTERNAL cost — an MCP/tool call or a paid external (non-LLM) API — as a first-class
    ledger row on the `external` axis: its own real-$ column (BILLED_USD_COLS), kept apart from LLM token spend, GPU/
    remote, and the flat subscription fee. `service` is the tool/endpoint identity (recorded in the model slot so the
    receipt and FOCUS export name WHAT was paid for); conv_id/intent/actor attribute it to the trace exactly like an
    LLM charge. This is the RAIL an instrumented tool/MCP wrapper calls after a paid call — real $ out the door, so it
    joins the receipt's REAL-$ total. Auto-interception and a dedicated external spend cap are a follow-on."""
    _record_spend_event(provider or "external", service or "?", "external", float(cost),
                        conv_id=conv_id or "", intent=intent or "", actor=actor or "",
                        project=project or "", source="external")


@budget_projection_snapshot
def external_spent_since(day):
    """Real EXTERNAL (MCP/tool + external API) $ recorded since `day`, from the ledger's external axis — its OWN
    number, never mixed into the LLM cap (spent_since reads only batch+realtime)."""
    projection_ledger = _ledger()
    return round(float(projection_ledger._bounded_category_total(
        (projection_ledger.category_col("external"),),
        projection_ledger._LIVE_FILTER + " AND " + projection_ledger._NOT_UNPRICED,
        since=day, where={"is_meta": 0})), 6)


def external_spent_today():
    return external_spent_since(_utc().strftime("%Y-%m-%d"))


@finite_budget_projection
def external_exceeded(pending=0.0):
    """(‑, cap, projected) if today's external spend + `pending` would breach the external cap, else None. ONE read
    of the spent total so the value compared and the value reported can't diverge (same discipline as meta_exceeded)."""
    cap = config.external_cap()
    if cap is None:
        return None                                     # no external cap set → gating is a no-op (opt-in)
    spent = external_spent_today() + float(pending or 0)
    require_finite_budget_value((cap, spent))
    return ("external", cap, spent) if spent > cap else None


@budget_projection_snapshot
def meta_spent_since(day, *, include_estimates=False):
    """spendguard's OWN (meta) spend since `day` — the is_meta rows, on their own cap line. Read from
    spend_events via meta_dec (excludes voided/reversed; a meta row is never quarantine/unpriced)."""
    meta_ledger = _ledger()
    measured = float(meta_ledger.meta_dec(since=day, include_estimates=include_estimates))
    from spendguard.store.spend_search.ledger_read_contracts import (
        MeasuredSpendTotal, attach_unfinished_exposure, unfinished_exposure_of)
    result = _with_unfinished_calls(meta_ledger, MeasuredSpendTotal(measured), day, selects=_is_meta_call)
    result = attach_unfinished_exposure(result, unfinished_exposure_of(result))
    result.completed_price_estimate_usd = float(meta_ledger.meta_dec(since=day, include_estimates=True)) - measured
    return result


def meta_spent_today():
    return meta_spent_since(_utc().strftime("%Y-%m-%d"))


@finite_budget_projection
def meta_exceeded(pending=0.0):
    cap = config.meta_cap()
    # ONE READ. Called twice, the value compared against the cap and the value REPORTED to the user were
    # two different measurements with a concurrent write possible between them — so the message could name
    # a total that does not breach the cap it says was breached, which reads as a bug in the cap itself.
    from spendguard.store.spend_search.ledger_read_contracts import unfinished_exposure_of
    measured = meta_spent_today()
    require_finite_budget_value((cap, measured + pending))
    if cap is None:
        return None
    unfinished = unfinished_exposure_of(measured)
    spent = measured + getattr(measured, "completed_price_estimate_usd", 0) + unfinished.estimated_usd + pending
    require_finite_budget_value(spent)
    if spent > cap:
        breach = BudgetBreach(("meta", cap, spent))
        breach.unfinished_exposure = unfinished
        return breach
    return None


# RAW-CHARGES-OK: carries its own kind/meta switch per caller; markers already excluded
@_consumer_aggregate_snapshot
def by_day(kind=None, exclude_meta=False, since=None, exclude_reconciled=False, deadline_s=None):
    """{day: total$} from the local ledger, optionally filtered by kind / excluding meta / excluding reconciled
    (provider-truth) rows / since a date. exclude_reconciled is essential for the LEAK check AND the trust check:
    reconciled rows MIRROR truth from another source (provider batch / gate log / reconstruction), so counting them
    as 'local gate-recorded' double-counts against that very source (coverage >100%, trust ratio inflated). It
    excludes ALL marker models; true-down correction rows are NOT markers (they correct the gate's own estimates)
    and stay included."""
    # Quarantined rows (status=void) + unpriced are excluded UNCONDITIONALLY. They are not spend anybody made;
    # counting them as "accounted" is what let an invented $54.51 sit inside a leak check that then reported no
    # leak. void is auto-out of sum_by; unpriced via _NOT_UNPRICED.
    led = _ledger()
    where = {}
    if exclude_meta:
        where["is_meta"] = 0
    if exclude_reconciled:
        where["reconciled"] = 0
    if kind == "meta":
        where["is_meta"] = 1
        cols = None
    elif kind:
        cols = [led.category_col(kind)]
        where.setdefault("is_meta", 0)   # a category kind is workload-only: meta banks in realtime_usd but is its OWN kind
    else:
        cols = None
    res = led.sum_by("day", cols=cols, where=where or None, filt=led._NOT_UNPRICED, since=since)
    return {d: float(v["usd"]) for d, v in res.items() if float(v["usd"]) != 0}


# RAW-CHARGES-OK: the SaaS PUSH payload deliberately carries backfill AND meta rows — the org
# dashboard needs them. countable_charges strips both, so routing this through it silently
# changed what we ship upstream; tests/test_ledger_marker_matrix.py caught it.
@_consumer_aggregate_snapshot
def by_dims(since=None):
    """Per-day rows grouped by (day, provider, model, kind) for the SaaS roll-up push — the structured shape
    the server's /v1/ledger expects (vs by_day's flat {day: $}). Returns dicts with cost in $ and a call count.

    ACTUAL-$ AXIS ONLY. This feeds the actual-$ roll-up (/v1/ledger), so it sums ONLY the billed money columns
    (BILLED_USD_COLS — never est_chat_usd) and drops est-VALUE (est_chat) rows outright. est-value is plan-covered,
    NOT real money, and must NEVER enter an actual-$ total; it reaches the server on its OWN axis (the chat loop +
    lane_value), never here. Two enforcements — the billed-only sum makes est-value dollars $0 in `cost`, and the
    est_chat skip drops the now-empty row — so no est-value can leak even if a row is mis-categorized."""
    # This is the SaaS PUSH payload. A quarantined row here would put an invented number on the org dashboard,
    # where nobody has the local context to question it — so void is auto-excluded, and unpriced ($0) too. It
    # DELIBERATELY keeps reconciliation/backfill + meta rows: the org dashboard needs them. `kind` is
    # reconstructed from the row's category — is_meta → 'meta', else the category its money column names.
    from ...ledger import BILLED_USD_COLS
    led = _ledger()
    # est-VALUE is excluded in the SQL WHERE (billed=0 rows never enter the sum), exactly like void/unpriced —
    # NOT filtered out row-by-row in Python, so there is no untraced drop. COALESCE(billed,1) keeps legacy rows
    # (default 1) and drops only the explicit billed=0 est_chat rows. cols=BILLED_USD_COLS is belt-and-suspenders:
    # even a mis-labeled row contributes $0 of est_chat_usd to the actual-$ total.
    res = led.push_rollup_groups(BILLED_USD_COLS, since=since)
    out = []
    for (day, prov, model, ctype, ismeta, proj), v in res.items():
        kind = "meta" if ismeta else (ctype or "workload")
        out.append(dict(day=day, provider=prov or "?", model=model or "?", kind=kind,
                        project=proj or "", cost=float(v["usd"]), calls=v["n"],
                        in_tok=v.get("in_tok", 0), out_tok=v.get("out_tok", 0),
                        cache_read_tok=v.get("cache_read_tok", 0)))
    return out


# RAW-CHARGES-OK: excludes true-down as well, which the view deliberately keeps
@_consumer_aggregate_snapshot
def by_key(since=None):
    """{(provider, key_fp): {'cost': $, 'calls': n}} of gate-recorded workload — per-KEY spend (which
    workspace/project key did this money flow through?). Excludes meta and every reconcile marker row
    (mirror/backfill rows carry no key). key_fp '' groups as '(none)' — rows recorded before key stamping
    existed, or where no key env was resolvable. LOCAL-ONLY view; fingerprints never leave the machine."""
    led = _ledger()
    # exclude meta + reconciliation markers (reconciled=0) + true-down (mirror/correction rows carry no key) +
    # unpriced; quarantine (void) is auto-out. key_fp '' → '(none)'.
    filt = "%s AND COALESCE(conv_id,'') != '%s'" % (led._NOT_UNPRICED, _TRUE_DOWN_CONV)
    res = led.sum_by(["provider", "key_fp"], where={"is_meta": 0, "reconciled": 0}, filt=filt, since=since)
    return {(p or "?", fp or "(none)"): {"cost": float(v["usd"]), "calls": v["n"]} for (p, fp), v in res.items()}


@_consumer_aggregate_snapshot
def by_intent(since=None):
    """{intent: {'cost': $, 'calls': n}} of gate-recorded COUNTABLE LLM workload since `since` — billed-$ grouped by
    the forensic `intent` label, so "what did each job-type cost" is a command (`receipt --by-intent`), not the
    hand-written spend.db query a caller had to run to verify it. Uses the SAME money columns (LLM_USD_COLS) and the
    SAME countable filter (`_COUNTABLE`) as spent_since — the receipt's real-$ API line — so the Σ over all intents
    RECONCILES with that headline for the same window, exactly. Blank/legacy intent groups under '(unlabelled)' and is
    never dropped (an unattributed dollar stays visible, not silently folded into a named job)."""
    from ...ledger import LLM_USD_COLS
    led = _ledger()
    res = led.sum_by(["intent"], cols=LLM_USD_COLS, filt=led._COUNTABLE, since=since)
    return {(i or "(unlabelled)"): {"cost": float(v["usd"]), "calls": v["n"]} for i, v in res.items()}


@_consumer_aggregate_snapshot
def billed_by_model(intent=None, as_of=None):
    """{'provider:model': billed $} of COUNTABLE LLM spend from the LEDGER (money of record), optionally scoped to one
    `intent` and/or AS-OF a date (`day <= as_of`, matching advise's backtest window). This is the COST BASIS advise /
    best-value should rank on — the LEDGER, not the calls corpus, whose per-call cost figures diverge wildly for
    lane-routed calls (a lane bills ~$0 but the corpus booked a metered-EQUIVALENT per call: measured ~$1,019 corpus vs
    ~$18 billed for one model/month). A lane model reads ~$0 billed here; the caller (advise.ranked) floors it to its
    amortized plan-draw (out_tok x lane_eff) so a $0-lane arm is priced at its TRUE marginal cost, never a flat $0 and
    never the corpus fiction. Keyed 'provider:model' to match advise.evidence's row ids. Same LLM_USD_COLS + _COUNTABLE
    filter as spent_since, so a metered arm's cost here reconciles with the real-$ ledger for that (intent, model)."""
    from ...ledger import LLM_USD_COLS
    led = _ledger()
    where = {"intent": intent} if intent is not None else None
    res = led.sum_by(["provider", "model"], cols=LLM_USD_COLS, filt=led._COUNTABLE, where=where, until=as_of)
    return {f"{(p or '?')}:{(m or '?')}": float(v["usd"]) for (p, m), v in res.items()}


@_consumer_aggregate_snapshot
def ledger_start(kind=None, deadline_s=None):
    """Earliest day in the ledger — spend before this wasn't recorded locally (pre-ledger). With `kind`, the
    earliest day for THAT category (its money column populated): axes start recording at different times
    (realtime began long before batch), so a per-axis cutoff keeps the leak check from mislabeling one axis's
    pre-history as a leak."""
    led = _ledger()
    if kind:
        days = [r["day"] for r in led.in_category(kind) if r["day"]]
        return min(days) if days else None
    return led.min_day()


def _utc():
    return datetime.datetime.now(datetime.timezone.utc)


def spent_today():  return spent_since(_utc().strftime("%Y-%m-%d"))
def spent_month():  return spent_since(_utc().strftime("%Y-%m-01"))


@finite_budget_projection
def exceeded(pending=0.0, kind="llm", *, deadline_s=config.LEDGER_QUERY_DEADLINE_S):
    """(scope, cap, projected) if a cap would be exceeded by `pending` more $ on a call of resource class
    `kind` (llm|compute), else None. Checks the class SUB-CAP then the TOTAL ceiling, daily then monthly.
    The gate governs LLM calls, so it passes kind='llm'; remote-compute caps are checked in resources.py
    (vast.ai launches don't hit the gate). meta is separate (meta_exceeded). NOTE: this local ledger holds LLM
    spend, so the total ceiling here is evaluated against LLM spend — the true LLM+compute total is composed on
    the dashboard/report; the compute portion is enforced/alerted via resources.compute_exceeded().
    An unfinished call counts at its conservative upper bound; it never refuses a call by itself."""
    if deadline_s is None:
        sd = spent_since(_utc().strftime("%Y-%m-%d"), include_estimates=True, deadline_s=None)
        sm = spent_since(_utc().strftime("%Y-%m-01"), include_estimates=True, deadline_s=None)
    else:
        expires = time.monotonic() + deadline_s
        sd = spent_since(_utc().strftime("%Y-%m-%d"), deadline_s=expires - time.monotonic(), include_estimates=True)
        sm = spent_since(_utc().strftime("%Y-%m-01"), deadline_s=expires - time.monotonic(), include_estimates=True)
    return _first_budget_breach(sd, sm, pending, kind)


from spendguard.manage.admission import budget_accessors
budget_accessors.set_budget_accessors(lambda: _conv(), lambda: _project())
from spendguard.manage.admission import budget_unpriced_sink
budget_unpriced_sink.set_unpriced_recorder(record_unpriced)

from . import admission_accessors as _admission_accessors

_admission_accessors.set__lock_resolver(lambda: _lock)
_admission_accessors.set__attribute_resolver(lambda *a, **k: _attribute(*a, **k))
_admission_accessors.set__conv_resolver(lambda *a, **k: _conv(*a, **k))
_admission_accessors.set__ensure_budget_auxiliary_read_schema_resolver(lambda *a, **k: _ensure_budget_auxiliary_read_schema(*a, **k))
_admission_accessors.set__ledger_resolver(lambda *a, **k: _ledger(*a, **k))
_admission_accessors.set__ledger_db_resolver(lambda *a, **k: _ledger_db(*a, **k))
_admission_accessors.set__project_resolver(lambda *a, **k: _project(*a, **k))
_admission_accessors.set__record_spend_event_resolver(lambda *a, **k: _record_spend_event(*a, **k))
_admission_accessors.set_all_projects_resolver(lambda *a, **k: all_projects(*a, **k))
_admission_accessors.set_billed_by_model_resolver(lambda *a, **k: billed_by_model(*a, **k))
_admission_accessors.set_budget_projection_snapshot_resolver(lambda *a, **k: budget_projection_snapshot(*a, **k))
_admission_accessors.set_by_basis_resolver(lambda *a, **k: by_basis(*a, **k))
_admission_accessors.set_by_day_resolver(lambda *a, **k: by_day(*a, **k))
_admission_accessors.set_by_dims_resolver(lambda *a, **k: by_dims(*a, **k))
_admission_accessors.set_by_intent_resolver(lambda *a, **k: by_intent(*a, **k))
_admission_accessors.set_by_provider_day_resolver(lambda *a, **k: by_provider_day(*a, **k))
_admission_accessors.set_charge_to_event_resolver(lambda *a, **k: charge_to_event(*a, **k))
_admission_accessors.set_clear_readable_true_down_resolver(lambda *a, **k: clear_readable_true_down(*a, **k))
_admission_accessors.set_clear_reconciled_resolver(lambda *a, **k: clear_reconciled(*a, **k))
_admission_accessors.set_gate_by_project_day_resolver(lambda *a, **k: gate_by_project_day(*a, **k))
_admission_accessors.set_input_cache_split_resolver(lambda *a, **k: input_cache_split(*a, **k))
_admission_accessors.set_is_reading_history_resolver(lambda *a, **k: is_reading_history(*a, **k))
_admission_accessors.set_ledger_start_resolver(lambda *a, **k: ledger_start(*a, **k))
_admission_accessors.set_meta_spent_since_resolver(lambda *a, **k: meta_spent_since(*a, **k))
_admission_accessors.set_meta_spent_today_resolver(lambda *a, **k: meta_spent_today(*a, **k))
_admission_accessors.set_normalize_ledger_project_id_resolver(lambda *a, **k: normalize_ledger_project_id(*a, **k))
_admission_accessors.set_projects_for_conv_resolver(lambda *a, **k: projects_for_conv(*a, **k))
_admission_accessors.set_quarantined_since_resolver(lambda *a, **k: quarantined_since(*a, **k))
_admission_accessors.set_reading_history_resolver(lambda *a, **k: reading_history(*a, **k))
_admission_accessors.set_reattribute_providers_resolver(lambda *a, **k: reattribute_providers(*a, **k))
_admission_accessors.set_reconcile_money_batch_estimate_resolver(lambda *a, **k: reconcile_money_batch_estimate(*a, **k))
_admission_accessors.set_reconciled_by_project_resolver(lambda *a, **k: reconciled_by_project(*a, **k))
_admission_accessors.set_receipt_reconciliation_resolver(receipt_reconciliation)
_admission_accessors.set_record_rejected_provider_call_event_resolver(record_rejected_provider_call_event)
_admission_accessors.set_record_reconciled_resolver(lambda *a, **k: record_reconciled(*a, **k))
_admission_accessors.set_record_true_down_resolver(lambda *a, **k: record_true_down(*a, **k))
_admission_accessors.set_snapshot_resolver(lambda *a, **k: snapshot(*a, **k))
_admission_accessors.set_snapshot_once_resolver(lambda *a, **k: snapshot_once(*a, **k))
_admission_accessors.set_spend_event_retry_paths_resolver(lambda *a, **k: spend_event_retry_paths(*a, **k))
_admission_accessors.set_spend_event_retry_spool_durability_resolver(lambda *a, **k: spend_event_retry_spool_durability(*a, **k))
_admission_accessors.set_describe_spend_event_retry_spool_resolver(lambda *a, **k: describe_spend_event_retry_spool(*a, **k))
_admission_accessors.set_append_admission_deadletter_resolver(append_admission_deadletter)
_admission_accessors.set_spent_all_time_resolver(lambda *a, **k: spent_all_time(*a, **k))
_admission_accessors.set_spent_since_resolver(lambda *a, **k: spent_since(*a, **k))
_admission_accessors.set_unpriced_since_resolver(lambda *a, **k: unpriced_since(*a, **k))


def _gate_status_failure_reason(fresh, est_ok, test_ok, verified, c_match, d_match, need_eval, eval_fresh, eval_verdict, eval_bar, sample_failure=None, eval_failure=None):
    checks = ((not fresh and not est_ok, "estimate stale/missing"),
              (not test_ok, "test stale/missing"),
              (not verified and sample_failure, sample_failure),
              (not verified, "the sample output did NOT match the declared contract"),
              (not c_match, "the output contract CHANGED since the test"),
              (not d_match, "the test ran on DIFFERENT data"),
              (need_eval and eval_verdict is None and eval_failure, f"eval could not run: {eval_failure}"),
              (need_eval and not eval_fresh, "no eval yet — a STATED bar + an agentic verdict on the sample is required"),
              (need_eval and not eval_verdict, "the eval FAILED its stated bar (a failing eval keeps scale blocked until a passing one exists)"),
              (need_eval and not eval_bar, "the eval has no STATED bar"))
    if fresh:
        return ""
    return next((reason for failed, reason in checks if failed), "")



def resolve_gate_ledger_status(sig, contract, data_sig, config, ensure_schema, lock, fresh_timestamp, require_eval,
                               contract_hash, *, readonly=False):
    """{estimated, tested, verified, fresh, contract, …} for this sig — freshness-aware.

    Pass the CURRENT `contract` / `data_sig` and freshness additionally requires that they MATCH what was
    tested. A test proves something about a shape and a data distribution; carrying it over to a different
    shape or a different corpus is the "tested v1, ran v2" hole the sig already closes for the prompt."""
    query = ("SELECT model,estimated_at,est_usd,est_count,tested_at,test_n,verified,"
                          "contract,contract_hash,data_sig,test_parsed,test_salvaged,test_failed,test_failure,"
                          "eval_at,eval_bar,eval_verdict,eval_score,eval_note,eval_model,eval_method,eval_calls,eval_failure,"
                          "test_identity,eval_test_identity,eval_approved_billed_usd,eval_planned_strict_usd,"
                          "eval_scope_settled_usd,eval_scope_outstanding_usd,eval_scope_admitted,eval_scope_refused,"
                          "test_sample_hash,eval_sample_hash,eval_shared_context_hash,eval_binding,eval_exempt_count,"
                          "eval_scope_bound_violation_count,eval_scope_bound_violations,eval_scope_label,eval_scope_id "
                          "FROM gate_ledger WHERE sig=?")
    if readonly:
        from ...store.spend_search import LedgerSQLReadRequest, read_ledger_sql
        rows = read_ledger_sql(LedgerSQLReadRequest(query, (sig,)), config.db_path())
        r = rows[0].values if rows else None
    else:
        with config.ledger_op("bulkgate", ensure_schema) as db, lock:
            r = db.execute(query, (sig,)).fetchone()
    if readonly:
        return (_derive_gate_ledger_status(sig, r, contract, data_sig, fresh_timestamp, require_eval, contract_hash)
                if r else {"sig": sig, "fresh": False, "reason": "never estimated or tested"})
    if not r:
        from spendguard.config import read_billed_scope_violations
        violation_stats = {}
        read_billed_scope_violations(None, stats=violation_stats)
        return {"sig": sig, "estimated": False, "tested": False, "verified": False, "eval_ok": False,
                "eval_required": require_eval(), "fresh": False,
                "contract": "", "contract_match": False, "data_match": False,
                "eval_approved_billed_usd": None, "eval_planned_strict_usd": None,
                "eval_scope_settled_usd": None, "eval_scope_outstanding_usd": None,
                "eval_scope_admitted": None, "eval_scope_refused": None, "test_identity": None,
                "test_sample_hash": None, "eval_sample_hash": None, "eval_shared_context_hash": None,
                "eval_binding": None, "eval_sample_verification": "recorded", "eval_exempt_count": None,
                "eval_scope_bound_violation_count": None, "eval_scope_bound_violations": None,
                "eval_scope_late_bound_violation_count": None, "eval_scope_late_bound_violations": None,
                **violation_stats,
                "reason": "never estimated or tested"}
    from spendguard.config import read_billed_scope_violations
    status = _derive_gate_ledger_status(sig, r, contract, data_sig, fresh_timestamp, require_eval, contract_hash)
    violation_stats = {}
    events = read_billed_scope_violations(r[39], stats=violation_stats)
    status.update(violation_stats)
    late = [event for event in events if event["late"]]
    status["eval_scope_late_bound_violation_count"] = len(late)
    status["eval_scope_late_bound_violations"] = late
    from .billed_ceiling_scope import reachable_billed_scope_failures
    failures = reachable_billed_scope_failures(r[39])
    status["eval_scope_violation_event_write_failures"] = failures
    return status


def _derive_gate_ledger_status(sig, r, contract, data_sig, fresh_timestamp, require_eval, contract_hash):
    est_ok, test_ok = fresh_timestamp(r[1]), fresh_timestamp(r[4])
    c_match, d_match = _match_gate_test_contract(r, contract, data_sig, contract_hash)
    # EVAL: a fresh, PASSING verdict against a STATED bar. Folded into `fresh` only when require_eval() is on, so a
    # repo still on the estimate+test gate is unaffected; eval_ok is reported either way so the caller can see it.
    eval_fresh, eval_bar, eval_verdict, eval_ok, reason, fresh, need_eval = _assess_gate_eval_binding(
        r, est_ok, test_ok, c_match, d_match, fresh_timestamp, require_eval)
    return _format_gate_ledger_status(sig, r, est_ok, test_ok, fresh, c_match, d_match, eval_ok, need_eval,
                                      eval_bar, eval_verdict, eval_fresh, reason)


def _format_gate_ledger_status(sig, r, est_ok, test_ok, fresh, c_match, d_match, eval_ok, need_eval,
                               eval_bar, eval_verdict, eval_fresh, reason):
    import json
    return {"sig": sig, "model": r[0], "estimated": est_ok, "est_usd": r[2], "est_count": r[3],
            "tested": test_ok, "test_n": r[5], "verified": bool(r[6]), "fresh": fresh,
            "contract": r[7] or "", "contract_match": c_match, "data_match": d_match, "data_sig": r[9] or "",
            "parsed": r[10] or 0, "salvaged": r[11] or 0, "failed": r[12] or 0, "failure": r[13] or "",
            "eval_ok": eval_ok, "eval_required": need_eval, "eval_bar": eval_bar, "eval_verdict": eval_verdict,
            "eval_status": ("could-not-run" if r[14] and r[16] is None else
                            "passed" if r[14] and r[16] else "failed" if r[14] else None),
            "eval_score": r[17], "eval_note": r[18] or "", "eval_model": r[19], "eval_fresh": eval_fresh,
            "eval_method": r[20], "eval_calls": r[21], "eval_failure": r[22] or "",
            "eval_approved_billed_usd": r[25], "eval_planned_strict_usd": r[26],
            "eval_scope_settled_usd": r[27], "eval_scope_outstanding_usd": r[28],
            "eval_scope_admitted": r[29], "eval_scope_refused": r[30], "test_identity": r[23],
            "test_sample_hash": r[31], "eval_sample_hash": r[32], "eval_shared_context_hash": r[33],
            "eval_binding": r[34], "eval_sample_verification": _gate_eval_sample_verification(r),
            "eval_exempt_count": r[35], "eval_scope_bound_violation_count": r[36],
            "eval_scope_bound_violations": json.loads(r[37]) if r[37] is not None else None, "reason": reason}


def _match_gate_test_contract(r, contract, data_sig, contract_hash):
    want_c = contract_hash(contract) if contract is not None else None
    c_match = True if want_c is None else (want_c == (r[8] or ""))
    d_match = True if not data_sig else (str(data_sig) == (r[9] or ""))
    return c_match, d_match


def _assess_gate_eval_binding(r, est_ok, test_ok, c_match, d_match, fresh_timestamp, require_eval):
    eval_fresh, eval_bar, eval_verdict, eval_bound, eval_ok = _gate_eval_record_validity(r, fresh_timestamp)
    from .billed_ceiling_scope import _gate_setting
    config_error = False
    try:
        strict_binding = _gate_setting("require_verified_eval_binding", False,
                                       lambda value: str(value).lower() not in ("0", "false", "off", "no"),
                                       raise_on_error=True)
    except Exception:
        strict_binding, config_error = True, True
    need_eval = require_eval() or strict_binding
    binding_reason = ("eval_binding_not_explicit" if r[34] != "explicit_identity" else
                      "eval_sample_not_verified" if _gate_eval_sample_verification(r) != "verified" else "")
    if strict_binding and binding_reason:
        eval_ok = False
    fresh = est_ok and test_ok and bool(r[6]) and c_match and d_match and (eval_ok or not need_eval)
    reason = _gate_eval_binding_reason(r, fresh, est_ok, test_ok, c_match, d_match, need_eval,
                                       eval_fresh, eval_verdict, eval_bar, eval_bound)
    if strict_binding and binding_reason and eval_fresh and eval_verdict and eval_bound and r[6]:
        reason = binding_reason
    if config_error:
        fresh, reason = False, "eval_binding_config_error"
    return eval_fresh, eval_bar, eval_verdict, eval_ok, reason, fresh, need_eval


def _gate_eval_sample_verification(r):
    return "verified" if r[31] and r[31] == r[32] and r[23] and r[23] == r[24] else "recorded"


def _gate_eval_record_validity(r, fresh_timestamp):
    eval_verdict = None if r[16] is None else bool(r[16])
    eval_fresh, eval_bar = bool(r[14] and eval_verdict is not None and fresh_timestamp(r[14])), (r[15] or "")
    eval_bound = bool(r[23]) and r[23] == r[24]
    eval_ok = bool(eval_fresh and eval_verdict and eval_bar and r[20] and eval_bound)
    return eval_fresh, eval_bar, eval_verdict, eval_bound, eval_ok


def _gate_eval_binding_reason(r, fresh, est_ok, test_ok, c_match, d_match, need_eval,
                              eval_fresh, eval_verdict, eval_bar, eval_bound):
    reason = _gate_status_failure_reason(fresh, est_ok, test_ok, r[6], c_match, d_match, need_eval,
                                         eval_fresh, eval_verdict, eval_bar, r[13] if not r[7] else None,
                                         r[22] if r[14] and r[16] is None else None)
    if not fresh and r[6] and need_eval and eval_fresh and eval_verdict and (not r[20] or not eval_bound):
        reason = "eval method or test binding missing/mismatched — re-run the eval for the current test"
    return reason

def _eval_with_approved_billed_ceiling(sig, bar, sample, judge, approved, no_metered_fallback, meta,
                                       calls_context, record, output_cap, shared_context, prompt_fits,
                                       verdict_from_result, parse_object, call):
    from decimal import Decimal
    import json
    import uuid
    from .spend_refusal_error import SpendGateRefused
    from .billed_ceiling_door import plan_actual_eval_billed
    from .billed_ceiling_scope import (BilledBoundViolation, BilledCeilingRefused, BilledCeilingState, UnboundedBilledRequestRefused,
                                       billed_request_ceiling, _EVAL_SCHEMA, _EVAL_SYS)
    from .sample_judging import _prepare_eval_sample, _run_whole_sample_eval

    approved = BilledCeilingState(approved).billed_ceiling_snapshot()["ceiling"]
    sample, _ = _prepare_eval_sample(sample)
    context_options = {"shared_context": shared_context} if shared_context else {}
    plan = plan_actual_eval_billed(bar, sample, judge, **context_options)
    strict, failure = plan.get("strict"), plan.get("reason")
    if not failure and Decimal(str(strict)) > Decimal(str(approved)):
        failure = "eval_plan_exceeds_ceiling"
    captured = []
    snapshot = {"settled": 0.0, "outstanding": 0.0, "admitted": 0, "refused": 0}
    verdict = None
    violation = None
    scope_label = uuid.uuid4().hex
    scope = None
    if not failure:
        try:
            with billed_request_ceiling(approved, label=scope_label) as scope:
                verdict = _run_whole_sample_eval(
                    sig, bar, sample, judge, no_metered_fallback, meta, prompt_fits,
                    _EVAL_SCHEMA, _EVAL_SYS, verdict_from_result, parse_object, call, calls_context,
                    lambda *args, **kwargs: captured.append((args, kwargs)), SpendGateRefused, output_cap,
                    approved_ceiling_mode=True, **context_options)
        except BilledBoundViolation as exc:
            violation = exc
            failure = "billed_bound_violation"
        except BilledCeilingRefused:
            failure = "billed_ceiling_refused"
        except UnboundedBilledRequestRefused as exc:
            failure = exc.reason
        finally:
            if scope is not None:
                snapshot = getattr(scope, "_close_snapshot", None) or scope.billed_ceiling_snapshot()
    if failure:
        calls = captured[-1][1].get("calls", 0) if captured else 0
        method = captured[-1][1].get("method", "failed") if captured else "failed"
        verdict = {"pass": False, "score": 0.0, "rationale": failure, "method": method,
                   "calls": calls, "model": judge, "failure": failure}
        captured = [((sig, bar, False), {"score": 0.0, "note": failure, "model": judge,
                                        "method": method, "calls": calls, "failure": failure})]
    metadata = (approved, strict, snapshot["settled"], snapshot["outstanding"],
                snapshot["admitted"], snapshot["refused"], snapshot.get("bound_violation_count", 0),
                json.dumps(snapshot.get("bound_violations", [])), scope_label, getattr(scope, "scope_id", None))
    record(*captured[-1][0], **captured[-1][1], ceiling_metadata=metadata)
    verdict.update(dict(zip(("eval_approved_billed_usd", "eval_planned_strict_usd", "eval_scope_settled_usd",
                             "eval_scope_outstanding_usd", "eval_scope_admitted", "eval_scope_refused",
                             "eval_scope_bound_violation_count", "eval_scope_bound_violations", "eval_scope_label", "eval_scope_id"), metadata)))
    verdict["eval_scope_bound_violations"] = json.loads(verdict["eval_scope_bound_violations"])
    if violation is not None:
        raise violation
    return verdict

def assign_legacy_gate_test_identities(connection):
    """Identify existing tests without retroactively binding their older eval verdicts."""
    import uuid
    rows = connection.execute("SELECT sig FROM gate_ledger WHERE tested_at IS NOT NULL AND test_identity IS NULL")
    for (signature,) in rows.fetchall():
        connection.execute("UPDATE gate_ledger SET test_identity=? WHERE sig=? AND test_identity IS NULL",
                           (uuid.uuid4().hex, signature))


def spool_billed_delivery_failure_via_budget(failure):
    from ... import ledger_deadletter
    ledger_deadletter.spool_billed_delivery_failure(failure)


_admission_accessors.set_spool_billed_delivery_failure_via_budget_resolver(spool_billed_delivery_failure_via_budget)
