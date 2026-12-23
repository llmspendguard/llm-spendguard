"""Claude Code adapter — mine ~/.claude/projects/*.jsonl into spend + work-done, INCREMENTALLY.

Claude Code meters every turn (message.usage: input/output/cache tokens + model) and records the work (tool_use:
Edit/Write/Bash/…, the cwd→project, git branch). This reads those transcripts and turns them into the same ledger
rows the rest of spendguard uses — so Claude Code spend shows on the dashboard next to API + batch + GPU, and the
work shows in the work-done view, EVEN ON A SUBSCRIPTION (CC reports tokens regardless of how it's billed).

INCREMENTAL + idempotent (this is the "track what's analyzed, update only the new part" the user asked for):
  * Per-session WATERMARK (`state.sessions[path] = {lines, mtime}`) — only NEW lines since last run are read, so a
    growing conversation is re-mined cheaply and never double-counted.
  * A local per-(project, model, day) ACCUMULATOR (`state.ledger`) — new lines add to it; we push the FULL day
    totals, so the server upsert (keyed by row uid) stays correct as sessions grow.
Cost ≈ pricing.realtime_cost(model, input+cache_create+cache_read, output, cached=cache_read). Project = cwd name.
"""
from spendguard.generate.execution import execution_accessors as _execution_accessors

from ...capability_cli_parsing import registered_cli_option_token
import os, json, glob, pathlib, datetime, hashlib, time, sqlite3

from ... import config, conv, pricing
from spendguard.platform import sqlite_file_identity, sqlite_file_times

_TOOL_FILE_KEYS = ("file_path", "path", "notebook_path")
OVERAGE_DISCARDED_EVIDENCE_SAMPLE_CAP = 20
OVERAGE_DISCARD_NON_NUMERIC_REASON = "non_numeric"
OVERAGE_DISCARD_NON_POSITIVE_REASON = "non_positive"
OVERAGE_DISCARD_COUNTS_FIELD = "counts_by_reason"
OVERAGE_DISCARD_SAMPLE_FIELD = "identifier_sample"
OVERAGE_DISCARD_MONTH_FIELD = "month"
OVERAGE_DISCARD_CONVERSATION_FIELD = "conversation_id"
OVERAGE_DISCARD_REASON_FIELD = "reason"
RESIDENCY_SUMMARY_FRESHNESS_SECONDS = 60.0
RESIDENCY_SUMMARY_CACHE_MAX_BYTES = 1_048_576
RESIDENCY_SUMMARY_CACHE_NAME = "residency_summary_cache.json"
SESSION_FACT_FORMAT_VERSION = 1
SESSION_FACT_CHUNK_BYTES = config.SESSION_FACT_CHUNK_BYTES_DEFAULT
SESSION_FACT_STABILITY_ATTEMPTS = 3
SESSION_FACT_BATCH_BYTES_DEFAULT = SESSION_FACT_CHUNK_BYTES
SESSION_FACT_BATCH_SECONDS_DEFAULT = config.SESSION_FACT_BATCH_SECONDS_CONFIG_DEFAULT
SESSION_FACT_LOCK_WAIT_SECONDS_DEFAULT = config.SESSION_FACT_LOCK_WAIT_SECONDS_CONFIG_DEFAULT
SESSION_FACT_LOCK_POLL_SECONDS = 0.05
SESSION_FACT_USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


class OverageAttributionResult(dict):
    """Conversation-dollar mapping with queryable evidence-discard metadata."""


def _projects_dir():
    return os.environ.get("SPENDGUARD_CC_DIR") or str(pathlib.Path.home() / ".claude" / "projects")


def _save_claudecode_state(st):
    """Persist this adapter's state. THREE byte-identical copies of this existed (chat, claudecode, codex),
    each non-atomic and each swallowing its own failure — so a crash mid-write left a TRUNCATED state file
    that the loader's bare `except: return {}` then reported as "no state", and a save that never happened
    looked exactly like one that did. config.save_state writes atomically, keeps an Emacs-style `~` backup,
    quarantines a corrupt file instead of wedging on it, and says so when it cannot write."""
    return config.save_state("claudecode", st, rotate_previous=True)


def _claudecode_project_of_cwd(cwd):
    """Bucket by the REPO (git-root basename), not the session's cwd — so subdirs (lmm/scripts/fanout) collapse to
    the repo (lmm) and match how actual-$ is tagged, instead of fragmenting est-value across dozens of cwd names."""
    return config.project_of_cwd(cwd, "claude-code")   # codex._codex_project_of_cwd was the same but for its default


def _row_cost(model, u):
    inp = int(u.get("input_tokens") or 0)
    out = int(u.get("output_tokens") or 0)
    cr = int(u.get("cache_read_input_tokens") or 0)
    cc = int(u.get("cache_creation_input_tokens") or 0)
    # COST uses the full breakdown (cache_read at the discounted rate; cache CREATION is a separately
    # billed class — 1.25x base at 5min, 2x at 1h — passed via cache_creation_tok, NOT folded into
    # in_tok at 1.0x). The RETURNED token split stays un-lumped for display: in = new input + cache
    # CREATION, cached = cache READ (discounted). Claude Code re-reads the whole context every turn, so
    # cr dominates — lumping it into `in` would report a misleadingly huge "input" (20B+) when it's
    # mostly cheap cache reads. Returns (cost, in, out, cached_read).
    try:
        # realtime_cost returns None for a model with no price — not an exception, so a surrounding
        # try/except never sees it and the None reaches the caller's arithmetic. Unknown contributes
        # nothing to a total rather than taking the scan down; the unpriced model is surfaced elsewhere.
        return (pricing.realtime_cost(model, inp + cr, out, cr, cache_creation_tok=cc) or 0.0), inp + cc, out, cr
    except Exception:
        return 0.0, inp + cc, out, cr


class _TranscriptLineScan:
    """Single-pass transcript reader with a line watermark after iteration."""

    def __init__(self, path, from_line, strict):
        self.path = path
        self.from_line = from_line
        self.strict = strict
        self.total = 0

    def __iter__(self):
        try:
            with open(self.path, "r", errors="ignore") as transcript:
                for self.total, line in enumerate(transcript, 1):
                    if self.total <= self.from_line:
                        continue
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    except MemoryError:
                        raise
                    except Exception:
                        if self.strict:
                            raise
                        continue
                    yield record
        except MemoryError:
            raise
        except Exception:
            if self.strict:
                raise


def _scan_new_lines(path, from_line, *, strict=False):
    """Stream parsed records; the completed iterator exposes its total line count."""
    return _TranscriptLineScan(path, from_line, strict)


def update(st=None):
    """Read NEW transcript lines into the local accumulator (spend + work per project/model/day). Pure-ish: mutates
    + returns state; no network. Returns (state, summary-of-this-pass)."""
    st = st or config.load_state("claudecode", {"sessions": {}, "ledger": {}})
    sessions = st.setdefault("sessions", {})
    ledger = st.setdefault("ledger", {})
    counted = st.setdefault("counted_ids", {})     # message.id → 1: each assistant API response counted ONCE across
    file_memberships = {}
    added_cost, added_lines, touched = 0.0, 0, 0   # ALL files (resume/branch/compaction replays messages into new ones)
    for path in sorted(glob.glob(os.path.join(_projects_dir(), "**", "*.jsonl"), recursive=True)):
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        prev = sessions.get(path) or {"lines": 0, "mtime": 0}
        if mtime <= prev.get("mtime", 0) and prev.get("lines"):
            continue                                       # unchanged since last pass → skip (the watermark)
        scan = _scan_new_lines(path, prev.get("lines", 0))
        had_records = False
        for r in scan:
            had_records = True
            msg = r.get("message") or {}
            mid = msg.get("id")
            # Count each assistant API response ONCE. Resume/branch/compaction REPLAYS earlier messages into NEW
            # transcript files; without this dedup the same message.id (its usage + tool_use) is summed once per
            # file → est-value AND work-done inflate ~2.4x. message.id is the globally-unique API response id.
            if mid:
                if mid in counted:
                    continue
                counted[mid] = 1
            u = msg.get("usage") or {}
            model = msg.get("model")
            day = (r.get("timestamp") or "")[:10] or datetime.date.today().isoformat()
            proj = _claudecode_project_of_cwd(r.get("cwd"))
            if u and model:
                cost, intok, outtok, crtok = _row_cost(model, u)
                key = f"{proj}|{model}|{day}"
                e = ledger.setdefault(key, {"project": proj, "model": model, "day": day,
                                            "cost": 0.0, "in_tok": 0, "out_tok": 0, "cached_tok": 0, "turns": 0})
                e["cost"] += cost; e["in_tok"] += intok; e["out_tok"] += outtok
                e["cached_tok"] = e.get("cached_tok", 0) + crtok; e["turns"] += 1   # .get: old state entries predate the field
                added_cost += cost
            content = msg.get("content")
            if isinstance(content, list):                   # work-done: tool usage + files touched
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        wkey = f"{proj}|work"
                        w = ledger.setdefault(wkey, {"project": proj, "_work": True, "tools": {}, "files": []})
                        w["tools"][b.get("name", "?")] = w["tools"].get(b.get("name", "?"), 0) + 1
                        if wkey not in file_memberships:
                            file_memberships[wkey] = set(w["files"])
                        inp = b.get("input") or {}
                        for fk in _TOOL_FILE_KEYS:
                            if inp.get(fk):
                                fn = os.path.basename(str(inp[fk]))
                                if fn not in file_memberships[wkey]:
                                    file_memberships[wkey].add(fn)
                                    w["files"].append(fn)
        total = scan.total
        if not had_records and total <= prev.get("lines", 0):
            sessions[path] = {"lines": total or prev.get("lines", 0), "mtime": mtime}
            continue
        touched += 1
        added_lines += (total - prev.get("lines", 0))
        sessions[path] = {"lines": total, "mtime": mtime}
    return st, {"sessions_updated": touched, "new_lines": added_lines, "new_cost": round(added_cost, 4)}


def _turn_usage(msg):
    """Raw, UN-lumped token split for ONE assistant message.usage → (in_tok, out_tok, cache_read, cache_write).
    Deliberately not lumped like _row_cost (which folds cache-creation into `in` for a compact display): the ledger
    stores cache_read_tok / cache_write_tok as their OWN columns, and that per-turn split is exactly what the
    context-trajectory + compaction signal (Phase 3) reads back — context = in + cache_read + cache_write."""
    u = msg.get("usage") or {}
    return (int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0),
            int(u.get("cache_read_input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0))


def ingest_events(days=None, limit=None, reset=False, dry=False):
    """Write each Claude Code assistant TURN into the local spend_events ledger, so the app's OWN turns become
    queryable next to gate/batch/GPU spend. The ledger had 0 claude-code rows — precisely why token burn AFTER the
    weekly plan cap was exhausted could not be tracked down: it overflowed to real API $ that no gate call ever saw.
    Each turn is booked kind="est_chat" → est_chat_usd (plan-covered VALUE, billed=False, kept OUT of real $);
    Phase 2 reconciles the slice past the weekly cap into a separate realtime/billed stream (never summed with this).

    Idempotent: a STABLE dedup_key ("cc:<message.id>") makes the ledger book each assistant API response ONCE — across
    resume/branch/compaction replays (same id in several files) AND across re-runs (record_event returns early on an
    existing id). Incremental via a per-session watermark SEPARATE from update()'s, so the two miners never advance
    each other's cursor. CHUNK-safe: each session is isolated in its own try, so one malformed transcript cannot wedge
    the run. Pure parse + arithmetic — $0, no LLM, no network.

    days  — only ingest turns on/after today-`days` (bounds a first measured run to recent activity).
    limit — only the `limit` most-recently-modified transcripts (bounds the SCAN, not just the write).
    reset — delete prior source="claude-code" rows + clear the watermark first (dev re-ingest).
    dry   — count the turns + est-value that WOULD be written, write nothing (measure before a large backfill)."""
    import spendguard.manage.admission.admission_accessors as budget
    st = config.load_state("claudecode", {"sessions": {}, "ledger": {}})
    wm = st.setdefault("ledger_sessions", {})          # OWN watermark {path:{lines,mtime}} — distinct from update()'s
    if reset and not dry:
        try:
            budget.resolve__ledger().delete(where={"source": "claude-code"}, actor="claude-code:ingest", reason="reset re-ingest")
            print("claude-code ingest: cleared prior claude-code rows + watermark")
        except Exception as e:
            print(f"claude-code ingest: reset delete failed ({type(e).__name__}: {str(e)[:80]}) — continuing")
        wm.clear()
    if not os.path.isdir(_projects_dir()):
        print(f"no Claude Code session directory at {_projects_dir()} — nothing to ingest (NOT an empty ledger; set "
              f"SPENDGUARD_CC_DIR if your sessions live elsewhere).")
        return 0
    cutoff = (datetime.date.today() - datetime.timedelta(days=int(days))).isoformat() if days else None
    paths = glob.glob(os.path.join(_projects_dir(), "**", "*.jsonl"), recursive=True)
    if limit:                                           # bound the SCAN to the most-recently-active transcripts
        paths = sorted(paths, key=lambda p: (os.path.getmtime(p) if os.path.exists(p) else 0), reverse=True)[:int(limit)]
    else:
        paths = sorted(paths)
    seen = set()                                        # skip re-submitting a replayed message.id within THIS run
    rows = 0; val = 0.0; sessions = 0; skipped = 0; unpriced = 0; no_id = 0; pre_cut = 0
    for path in paths:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        prev = wm.get(path) or {"lines": 0, "mtime": 0}
        if not reset and not dry and mtime <= prev.get("mtime", 0) and prev.get("lines"):
            skipped += 1
            continue                                    # unchanged since last ingest → the watermark
        conv_id = os.path.basename(path)[:-6] if path.endswith(".jsonl") else os.path.basename(path)
        try:
            scan = _scan_new_lines(path, 0 if (reset or dry) else prev.get("lines", 0))
            proj = None; booked = 0
            for r in scan:
                if proj is None and r.get("cwd"):
                    proj = _claudecode_project_of_cwd(r.get("cwd"))
                msg = r.get("message") or {}
                mid = msg.get("id"); u = msg.get("usage"); model = msg.get("model")
                if not (u and model):
                    continue                             # user msg / tool result / non-metered record — not a dropped turn
                if not mid:
                    no_id += 1                           # usage present but NO message.id → no stable dedup_key is possible,
                    continue                             # so it can't be booked idempotently — COUNTED, never silent (measured
                if mid in seen:                          # 0 today; a transcript-format change must SURFACE here, not vanish)
                    continue
                seen.add(mid)
                ts = r.get("timestamp") or ""
                if cutoff and ts[:10] and ts[:10] < cutoff:
                    pre_cut += 1                          # older than the --days window: intentionally out of scope, but COUNTED
                    continue
                intok, outtok, cr, cc = _turn_usage(msg)
                try:                                     # realtime_cost RETURNS None for some unpriced models but RAISES
                    cost = pricing.realtime_cost(model, intok + cr, outtok, cr, cache_creation_tok=cc) or 0.0   # KeyError for others (the
                except Exception:                        # '<synthetic>' marker conv-synth writes) — treat any as unpriced,
                    cost = 0.0                           # PER TURN, so it never drops the whole session
                if cost <= 0:                            # unpriced/zero-token turn: a $0 est_chat row is illegal AND
                    unpriced += 1                        # meaningless as est-value — count it, don't book it
                    continue
                rows += 1; val += cost; booked += 1
                if dry:
                    continue
                budget.resolve__record_spend_event(
                    "anthropic", model, "est_chat", float(cost),
                    conv_id=conv_id, project=proj or "claude-code", occurred_at=ts or None,
                    in_tok=intok, out_tok=outtok, cache_read_tok=cr, cache_write_tok=cc,
                    source="claude-code", basis="reconstructed",
                    intent="claude-code:turn", actor="claudecode.ingest_events",
                    dedup_key="cc:" + str(mid))
            if booked:
                sessions += 1
            if not dry:
                wm[path] = {"lines": scan.total, "mtime": mtime}
                if sessions and sessions % 200 == 0:     # CHUNK: checkpoint the watermark periodically
                    _save_claudecode_state(st)
        except Exception as e:                           # per-session isolation — a bad transcript never wedges the run
            print(f"claude-code ingest: skip {os.path.basename(path)} ({type(e).__name__}: {str(e)[:80]})")
    if not dry:
        _save_claudecode_state(st)
    tag = "WOULD ingest (dry)" if dry else "ingested"
    print(f"claude-code {tag}: {rows:,} turns · ${val:,.2f} est-value · {sessions} sessions · {skipped} unchanged · "
          f"{unpriced} unpriced-skipped · {no_id} no-id-skipped · {pre_cut} pre-cutoff-skipped")
    if not dry:
        print("  → source=\"claude-code\" rows in spend_events (est_chat_usd, billed=False); query per conversation "
              "WHERE conv_id=<session-uuid>. Re-run is idempotent (stable dedup_key cc:<message.id>).")
    return 0


def _parse_iso(ts):
    """Parse a transcript/ledger ISO timestamp to a tz-aware datetime, or None. Handles a trailing 'Z'."""
    try:
        return datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None


_OVERAGE_EVENT_KEYS = ("weekly_resets", "weekly_hits", "blocked", "overage_direct", "five_hour_hits")


TRANSCRIPT_CACHE_FILENAME = "transcript_contributions.sqlite3"
OVERAGE_FINGERPRINT_WINDOW_BYTES = 65536
OVERAGE_CACHE_STATS = {}
DIRECTORY_CACHE_RACY_WINDOW_NS = 1_000_000_000
OVERAGE_EMPTY_CONTRIBUTION = json.dumps({key: [] for key in _OVERAGE_EVENT_KEYS})


def _overage_events_cache_path():
    return os.path.join(os.path.dirname(config.db_path()), TRANSCRIPT_CACHE_FILENAME)



def _session_sqlite_identity(stat):
    """Return the cache identity, or None when the file cannot be cached."""
    try:
        times = sqlite_file_times(stat)
        if times is None:
            return None
        return sqlite_file_identity(stat.st_dev), sqlite_file_identity(stat.st_ino), *times
    except ValueError:
        return None

def _walk_session_files_uncached(root, suffix, prefix=""):
    """Visit files in glob's files-before-subdirectories order without recursive glob overhead."""
    try:
        with os.scandir(root) as entries:
            items = list(entries)
    except FileNotFoundError:
        return
    for item in items:
        if item.name.startswith(prefix) and item.name.endswith(suffix) and item.is_file():
            yield item.path
    for item in items:
        if item.is_dir(follow_symlinks=False):
            yield from _walk_session_files_uncached(item.path, suffix, prefix)


def _walk_session_files(root, suffix, prefix=""):
    """Reuse stable directory listings, but stat every directory for discovery."""
    try:
        db = _session_cache_open()
    except (OSError, sqlite3.Error) as exc:
        config.warn_once("[spendguard] directory cache unavailable: %s" % exc)
        yield from _walk_session_files_uncached(root, suffix, prefix)
        return
    try:
        old = {row[0]: row[1:] for row in db.execute(
            "SELECT path, device, inode, mtime, scanned, listing FROM directories WHERE root = ?", (root,))}
        seen = set()
        def visit(directory):
            try:
                stat = os.stat(directory, follow_symlinks=False)
            except FileNotFoundError:
                return
            seen.add(directory)
            entry = old.get(directory)
            identity = _session_sqlite_identity(stat)
            if (identity is not None and entry and entry[:3] == identity[:3]
                    and entry[3] - stat.st_mtime_ns > DIRECTORY_CACHE_RACY_WINDOW_NS):
                files, directories = json.loads(entry[4])
            else:
                # This persisted scan instant is compared with directory modification times.
                scanned = time.time_ns()
                try:
                    with os.scandir(directory) as iterator:
                        items = list(iterator)
                    files = [item.name for item in items if item.is_file()]
                    directories = [item.name for item in items if item.is_dir(follow_symlinks=False)]
                except FileNotFoundError:
                    return
                if identity is not None:
                    db.execute("INSERT OR REPLACE INTO directories VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (root, directory, *identity[:3], scanned,
                                json.dumps((files, directories))))
                else:
                    db.execute("DELETE FROM directories WHERE root = ? AND path = ?", (root, directory))
            for name in files:
                if name.startswith(prefix) and name.endswith(suffix):
                    yield os.path.join(directory, name)
            for name in directories:
                yield from visit(os.path.join(directory, name))
        yield from visit(root)
        db.executemany("DELETE FROM directories WHERE root = ? AND path = ?",
                       ((root, path) for path in old.keys() - seen))
        db.commit()
    finally:
        db.close()


def _session_cache_open():
    """A rebuildable, per-file cache; rows are bounded by the files currently present."""
    path = _overage_events_cache_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS entries (kind TEXT, path TEXT, size INTEGER, mtime INTEGER, "
               "payload TEXT, PRIMARY KEY(kind, path))")
    db.execute("CREATE TABLE IF NOT EXISTS overage_offsets (path TEXT PRIMARY KEY, device INTEGER, inode INTEGER, "
               "offset INTEGER, fingerprint TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS directories (root TEXT, path TEXT, device INTEGER, inode INTEGER, "
               "mtime INTEGER, scanned INTEGER, listing TEXT, PRIMARY KEY(root, path))")
    return db


def _overage_prefix_fingerprint(path, offset):
    with open(path, "rb") as stream:
        stream.seek(max(0, offset - OVERAGE_FINGERPRINT_WINDOW_BYTES))
        return hashlib.sha256(stream.read(min(offset, OVERAGE_FINGERPRINT_WINDOW_BYTES))).hexdigest()


def _session_cache_scan(kind, paths, parser):
    """Reuse unchanged file contributions and update only changed and deleted rows."""
    try:
        db = _session_cache_open()
    except (OSError, sqlite3.Error) as exc:
        config.warn_once("[spendguard] session cache unavailable: %s" % exc)
        return [parser(path) for path in paths]
    try:
        old = {row[0]: row[1:] for row in db.execute(
            "SELECT path, size, mtime, payload FROM entries WHERE kind = ?", (kind,))}
        offsets = {row[0]: row[1:] for row in db.execute(
            "SELECT path, device, inode, offset, fingerprint FROM overage_offsets")} if kind == "overage" else {}
        if kind == "overage":
            OVERAGE_CACHE_STATS.clear()
        results = []
        seen = set()
        for path in paths:
            try:
                stat = os.stat(path)
            except FileNotFoundError:
                continue
            seen.add(path)
            entry = old.get(path)
            identity = _session_sqlite_identity(stat)
            if (identity is not None and entry and entry[:2] == (stat.st_size, identity[2])
                    and (kind != "overage" or (identity is not None and path in offsets and offsets[path][:2] == identity[:2]))):
                try:
                    results.append({} if kind == "overage" and entry[2] == OVERAGE_EMPTY_CONTRIBUTION
                                   else json.loads(entry[2]))
                    continue
                except (ValueError, TypeError) as exc:
                    config.warn_once("[spendguard] session cache entry unreadable: %s" % exc)
            if kind == "overage":
                prior = offsets.get(path)
                reason = "cold"
                if entry and prior:
                    device, inode, offset, fingerprint = prior
                    if identity is None or identity[:2] != (device, inode):
                        reason = "inode_replaced"
                    elif stat.st_size < entry[0] or stat.st_size < offset:
                        reason = "truncated"
                    elif _overage_prefix_fingerprint(path, offset) != fingerprint:
                        reason = "prefix_changed"
                    else:
                        reason = "resumed"
                OVERAGE_CACHE_STATS[reason] = OVERAGE_CACHE_STATS.get(reason, 0) + 1
                if reason == "resumed":
                    value, offset = parser(path, offset=offset, contribution=json.loads(entry[2]), resumable=True)
                else:
                    value, offset = parser(path, resumable=True)
                fingerprint = _overage_prefix_fingerprint(path, offset)
                if identity is not None:
                    db.execute("INSERT OR REPLACE INTO overage_offsets VALUES (?, ?, ?, ?, ?)",
                               (path, *identity[:2], offset, fingerprint))
                else:
                    db.execute("DELETE FROM overage_offsets WHERE path = ?", (path,))
            else:
                value = parser(path)
            results.append(value)
            if identity is not None:
                db.execute("INSERT OR REPLACE INTO entries VALUES (?, ?, ?, ?, ?)",
                           (kind, path, stat.st_size, identity[2], json.dumps(value)))
            else:
                db.execute("DELETE FROM entries WHERE kind = ? AND path = ?", (kind, path))
        db.executemany("DELETE FROM entries WHERE kind = ? AND path = ?",
                       ((kind, path) for path in old.keys() - seen))
        if kind == "overage":
            db.executemany("DELETE FROM overage_offsets WHERE path = ?", ((path,) for path in offsets.keys() - seen))
        db.commit()
        return results
    finally:
        db.close()


def _overage_events(min_day=None):
    """Extract the OBSERVABLE plan-limit machinery from the transcripts — from the PROVIDER's own signals — so
    billing_state can be CALCULATED (segmented into subscription vs overage windows) without a guessed cap or the
    admin API. Returns:
      weekly_resets : [unix]                 the WEEKLY reset grid anchors — `resetsAt` on `seven_day` quotaLimits records.
      weekly_hits   : [{ts,conv}]            the seven_day cap-hit boundary B: the 429 "You've hit your weekly limit"
                                             messages + seven_day quotaLimits records.
      blocked       : [{ts,conv,reason,rate_limit_type}]  rejected cap-hits (out_of_credits / org-disabled) — friction, $0.
      overage_direct: [{ts,conv,resets_at}]  the RARE direct signal (quotaLimits.isUsingOverage=true). NOT relied on —
                                             a SUCCESSFUL overage turn need not carry it, so the window detector is primary.
    five_hour_hits: [{ts,conv,resets_at}]  the 5-hour rolling cap-hits — you continue on PAID overage until each 5h
                                             window resets, so each is a SHORT overage window (folded in _overage_windows).
    seven_day bounds the WEEKLY subscription exhaustion; five_hour adds shorter same-plan overage windows.
    Read-only, pure parse, $0 — no LLM, no network, no admin API.

    INCREMENTAL: each file's parsed contribution and complete-line byte offset are cached on disk. A matching
    prefix fingerprint and inode allow appends to resume from that offset; changed prefixes or replacement files
    are reparsed. An unchanged file's contribution is reused verbatim (it sits on
    plan_admission's hot path via overage.current_overage_status). The per-file parse is unchanged and the merged
    result is IDENTICAL to a full scan, so full-history callers (reconcile_billing_state, attribute_overage) are
    unaffected. The cache is bypassed when `min_day` filters the parse and under SPENDGUARD_TEST_ISOLATED (hermetic)."""
    out = {k: [] for k in _OVERAGE_EVENT_KEYS}
    if not os.path.isdir(_projects_dir()):
        return out
    paths = list(_walk_session_files(_projects_dir(), ".jsonl"))
    if min_day is None and not os.getenv("SPENDGUARD_TEST_ISOLATED"):
        contributions = _session_cache_scan("overage", paths, _parse_overage_transcript)
    else:
        contributions = (_parse_overage_transcript(path, min_day) for path in paths)
    for contrib in contributions:
        for key in _OVERAGE_EVENT_KEYS:
            out[key].extend(contrib.get(key, []))
    out["weekly_resets"] = sorted(set(out["weekly_resets"]))
    return out



def _parse_overage_transcript(path, min_day=None, *, offset=0, contribution=None, resumable=False):
    conv = os.path.basename(path)[:-6]
    contrib = contribution if contribution is not None else {k: [] for k in _OVERAGE_EVENT_KEYS}
    complete_offset = offset
    try:
        with open(path, "rb") as stream:
            stream.seek(offset)
            for raw_line in stream:
                if not raw_line.endswith(b"\n"):
                    break
                complete_offset += len(raw_line)
                line = raw_line.decode(errors="ignore")
                if "quotaLimits" not in line and "weekly limit" not in line:
                    continue                                    # filter before allocating or decoding a record
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                ts = o.get("timestamp") or ""
                if min_day and ts[:10] and ts[:10] < min_day:
                    continue
                q = o.get("quotaLimits")
                if isinstance(q, dict):
                    rlt = q.get("rateLimitType")
                    ra = None
                    if q.get("resetsAt"):
                        try:
                            ra = float(q["resetsAt"])
                        except (TypeError, ValueError):
                            ra = None
                    if rlt == "seven_day":
                        contrib["weekly_hits"].append({"ts": ts, "conv": conv})   # a WEEKLY cap-hit → boundary B
                        if ra:
                            contrib["weekly_resets"].append(ra)                    # the provider's reset grid anchor
                    elif rlt == "five_hour":
                        contrib["five_hour_hits"].append({"ts": ts, "conv": conv, "resets_at": ra})  # 5h rolling cap-hit → short overage window
                    if q.get("isUsingOverage") is True:
                        contrib["overage_direct"].append({"ts": ts, "conv": conv, "resets_at": q.get("resetsAt")})
                    elif q.get("overageStatus") == "rejected" or q.get("status") == "rejected":
                        contrib["blocked"].append({"ts": ts, "conv": conv, "reason": q.get("overageDisabledReason"),
                                                   "rate_limit_type": rlt})
                m = o.get("message") or {}
                c = m.get("content")
                txt = c if isinstance(c, str) else (json.dumps(c) if c else "")
                if "hit your weekly limit" in txt:
                    contrib["weekly_hits"].append({"ts": ts, "conv": conv})       # the human-facing weekly cap-hit
    except (OSError, MemoryError):
        raise  # Never cache a partially read contribution as complete.
    return (contrib, complete_offset) if resumable else contrib

def _overage_windows(ev):
    """From the observed provider signals, build the OVERAGE windows [B, R), MERGED, from two sources:
      • WEEKLY: B = the earliest seven_day cap-hit in a week, R = that week's reset (the provider's `resetsAt` anchor
        + 7-day grid — the reset cadence, read from the provider, never guessed).
      • 5-HOUR: each five_hour cap-hit → a short window [hit, resetsAt or hit+5h] — you continue on paid overage until
        the rolling window resets. This is what catches Jun/Jul overage, where the sparse weekly signal missed it.
    Returns (windows sorted+merged, weekly anchor_unix or None)."""
    import math
    WEEK = 7 * 86400
    anchors = ev.get("weekly_resets") or []
    anchor = anchors[0] if anchors else None
    windows = []
    bad = 0                                                 # cap-hits with an unparseable timestamp — COUNTED, not silent
    if anchor and ev.get("weekly_hits"):
        def reset_after(t):                                 # smallest weekly-grid reset strictly after t
            r = anchor + math.ceil((t - anchor) / WEEK) * WEEK
            while r <= t:
                r += WEEK
            return r
        win_by_reset = {}                                   # R -> earliest weekly cap-hit unix in that week
        for h in ev["weekly_hits"]:
            dt = _parse_iso(h["ts"])
            if not dt:
                bad += 1
                continue
            tu = dt.timestamp()
            r = reset_after(tu)
            win_by_reset[r] = min(win_by_reset.get(r, tu), tu)
        windows = [(b, r) for r, b in win_by_reset.items()]
    for h in ev.get("five_hour_hits", []):                  # 5-hour rolling cap-hits → short overage windows
        dt = _parse_iso(h["ts"])
        if not dt:
            bad += 1
            continue
        b = dt.timestamp()
        r = float(h["resets_at"]) if h.get("resets_at") else b + 5 * 3600
        if r > b:
            windows.append((b, r))
    if bad:
        import sys as _sys
        _sys.stderr.write(f"[claudecode] {bad} cap-hit(s) had an unparseable timestamp — excluded from overage windows\n")
    windows.sort()
    merged = []                                             # merge overlapping/adjacent windows into disjoint spans
    for b, r in windows:
        if merged and b <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], r))
        else:
            merged.append((b, r))
    return merged, anchor


def reconcile_billing_state(dry=False):
    """CALCULATE billing_state by SEGMENTING each timeline into subscription vs overage WINDOWS, from the PROVIDER's
    OWN observable signals — never a guessed cap, never the admin API (spendguard's core identity). Est-value is the
    correct frame ONLY inside a subscription window; once past the weekly cap and running on credits, those turns are
    REAL PAID tokens (the API). Windows:
      • SUBSCRIPTION [reset → weekly-cap hit): turns are est_chat (plan-covered, billed=0).
      • OVERAGE [weekly-cap hit → next reset): turns are REAL PAID — booked realtime/billed=1 (source=
        'claude-code-overflow') at the FULL est-value of those turns = an UNRECONCILED UPPER BOUND, pending
        reconciliation DOWN to the real auto-recharge invoices.
      • BLOCKED (out_of_credits inside an overage window): rejected, $0 — surfaced as friction, never billed.
    Boundaries OBSERVED: B = seven_day cap-hit; the weekly reset grid = the provider's `resetsAt` + 7d. Plan-covered
    est-value = total est_chat − overage (est-value is subscription-windows-only). The two axes are NEVER summed.
    Idempotent (delete+rebook). Pure parse + arithmetic, $0."""
    import datetime as _dt
    from collections import Counter
    import spendguard.manage.admission.admission_accessors as budget
    ev = _overage_events()
    windows, anchor = _overage_windows(ev)
    con = config.open_ledger_connection(config.db_path(), tune=False)
    try:
        rows = con.execute("SELECT occurred_at, conv_id, model, est_chat_usd FROM spend_events "
                           "WHERE source='claude-code' AND est_chat_usd IS NOT NULL").fetchall()
    finally:
        con.close()
    booked = {}                                             # (conv, model, B_iso) -> overage_usd (upper bound)
    gross_est = 0.0
    for occ, conv_id, model, val in rows:                  # conv_id: don't shadow the module-level `conv` import
        dt = _parse_iso(occ)
        try:
            v = float(val)
        except (TypeError, ValueError):
            v = 0.0
        if dt is None or v <= 0:
            continue
        gross_est += v
        tu = dt.timestamp()
        for (b, r) in windows:                             # a turn inside an overage window [B, R) = real paid
            if b <= tu < r:
                key = (conv_id or "", model or "?", _dt.datetime.fromtimestamp(b, tz=_dt.timezone.utc).isoformat())
                booked[key] = booked.get(key, 0.0) + v
                break
    total_over = sum(booked.values())
    plan_covered = gross_est - total_over
    if not dry:                                             # reconciliation = delete + rebook (idempotent by construction)
        try:
            budget.resolve__ledger().delete(where={"source": "claude-code-overflow"},
                                    actor="claude-code:billing-state", reason="observable window reclassify")
        except Exception as e:
            print(f"claude-code billing_state: clearing prior rows failed ({type(e).__name__}: {str(e)[:60]}) — continuing")
        for (conv_id, model, biso), over in booked.items():
            if over > 0:
                budget.resolve__record_spend_event("anthropic", model, "realtime", float(round(over, 6)),
                                           conv_id=conv_id, project="claude-code", occurred_at=biso,
                                           source="claude-code-overflow", basis="reconstructed",
                                           intent="claude-code:overage", actor="claudecode.reconcile_billing_state",
                                           dedup_key=f"cc-of:{biso}:{conv_id}:{model}")
    blocked_reason = Counter()
    for r in ev["blocked"]:
        if r.get("reason"):
            blocked_reason[r["reason"]] += 1
    print(f"claude-code billing_state{' (dry)' if dry else ''} — SEGMENTED from observable provider signals "
          f"(weekly reset grid + cap-hits; no guessed cap, no admin API)")
    print(f"  Real ${total_over:,.2f} OVERAGE (paid tokens, UNRECONCILED upper bound)  ::  Est-value "
          f"${plan_covered:,.2f} plan-covered (subscription windows)   [the two are NEVER summed]")
    if anchor:
        print(f"  {len(windows)} overage window(s); weekly reset grid anchored at "
              f"{_dt.datetime.fromtimestamp(anchor, tz=_dt.timezone.utc).isoformat()} (+7d), from the provider's resetsAt")
        for (b, r) in windows[-6:]:
            biso = _dt.datetime.fromtimestamp(b, tz=_dt.timezone.utc).isoformat()
            bo = sum(v for (c, m, bi), v in booked.items() if bi == biso)
            print(f"    overage [{_dt.datetime.fromtimestamp(b, tz=_dt.timezone.utc).strftime('%b %d %H:%M')} → "
                  f"{_dt.datetime.fromtimestamp(r, tz=_dt.timezone.utc).strftime('%b %d %H:%M')} UTC]  Real ${bo:,.2f}")
    else:
        print("  (no observable weekly reset grid + cap-hit → nothing segmented as overage; all plan-covered)")
    print(f"  BLOCKED cap-hits (out_of_credits/org-disabled → rejected, $0): {len(ev['blocked'])} quota events + "
          f"{len(ev['weekly_hits'])} weekly-limit messages"
          + (f" · reasons {dict(blocked_reason)}" if blocked_reason else ""))
    if not dry:
        superseded = _supersede_overflow_for_invoiced_months()   # invoice TRUTH wins per invoiced month
        if superseded:
            print(f"  RECONCILED: the invoice supersedes the observable estimate for {superseded} overflow row(s) in "
                  f"invoiced months → billed=0 (OUT of the actual-$ total, kept for per-conversation attribution). "
                  f"Un-invoiced months keep their overflow estimate as actual-$ — no double-count.")
        elif total_over > 0:
            print("  → overage = source=\"claude-code-overflow\" (realtime, billed=1) — no invoice cc-overage ingested "
                  "yet to reconcile against. Run `claude-code invoices <csv>`; the estimate is then superseded per "
                  "month (invoice = actual-$ truth). admin usage_report is org-API-key scoped, blind to sub overage.")
    return 0


# The EXACT invoice stream token that ingest_invoices tags an authoritative overage CHARGE with — the intent it
# writes is "<source>:<stream>:card...:reimb...", with <stream> a FIXED enum. Matching this segment EXACTLY (not a
# fuzzy '%overage%' substring) is parsing a known-shape token, so a refund/credit/correction — which carries a
# DIFFERENT stream token like "overage-refund" — is never mistaken for the authoritative overage that supersedes an
# estimate. "cc-overage" is the claude-code token in the ledger today; "overage" is the canonical token new lanes use.
_OVERAGE_STREAMS = ("cc-overage", "overage")


def _is_authoritative_overage_intent(intent):
    """True iff `intent` names an authoritative overage CHARGE line — the STREAM segment of the known-shape invoice
    intent ("<source>:<stream>:...") is EXACTLY one of _OVERAGE_STREAMS. Precise by construction: "overage"
    appearing anywhere else in the text (e.g. a "...:overage-refund" correction) does not match."""
    parts = str(intent or "").split(":")
    return len(parts) >= 2 and parts[1] in _OVERAGE_STREAMS


def _supersede_overflow_for_invoiced_months():
    """Invoice = the actual-$ TRUTH; supersede the observable overflow ESTIMATE it covers. GENERAL across EVERY
    subscription lane, matched by DATA (provider + month), never per-lane special-casing:

      * A '<lane>-overflow' source is a lane's observable overage estimate — REAL past-cap $ booked billed=1 as
        the running actual-$ figure UNTIL its statement arrives (claude-code-overflow today; codex-overflow,
        zai-overflow, … as those lanes gain overflow detection).
      * A '<provider>-invoice' source carries that provider's authoritative statement; its overage lines are the
        truth. Every overflow row whose (provider, month) an invoice overage line covers is SUPERSEDED → billed=0
        (out of the actual-$ tally, KEPT in the ledger for per-conversation attribution).
      * Un-invoiced (provider, month)s keep their overflow estimate as actual-$ — so the tally is FACTUAL and
        running, sharpening to invoice truth as statements come in, never double-counting the two.

    Idempotent (only billed=1 rows are touched) and reversible (a billed flag, never a delete): reconcile_billing_
    state's delete+rebook restores billed=1, then re-supersedes only the still-invoiced (provider, month)s.
    Returns the count superseded."""
    import spendguard.manage.admission.admission_accessors as budget
    led = budget.resolve__ledger()
    invoiced = {(p, m) for (p, m, it) in led.source_rows("%-invoice", cols=("provider", "month", "intent"),
                                                         source_is_like=True)
                if _is_authoritative_overage_intent(it)}
    if not invoiced:
        return 0
    n = 0
    for (eid, prov, month) in led.source_rows("%-overflow", cols=("id", "provider", "month"),
                                              only_billed=True, source_is_like=True):
        if (prov, month) in invoiced:
            try:
                led.update(eid, {"billed": 0}, actor="claudecode.reconcile_billing_state",
                           reason=f"provider invoice supersedes the observable overflow estimate ({prov} {month})")
                n += 1
            except Exception as e:            # a locked/closed-period row can't be amended — surface, never crash
                print(f"  supersede: could not amend overflow row {eid} ({type(e).__name__}: {str(e)[:50]})")
    return n


def overage_tally():
    """The FACTUAL running tally of subscription-lane OVERAGE (real past-cap $), per PROVIDER — the authoritative
    invoice TRUTH plus any un-invoiced observable ESTIMATE (overflow still billed=1), never double-counted (an
    invoiced month's overflow is billed=0 by _supersede_overflow_for_invoiced_months). GENERAL across lanes —
    anthropic (claude-code), openai (codex), zai, … — by the same provider match the reconciliation uses.
    Read-only, $0. Returns {provider: {invoiced_usd, estimate_usd, total_usd, months_invoiced, months_estimate}}."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_cc_overage_tally_rows
    out = {}
    for row in resolve_read_cc_overage_tally_rows():
        source, prov, month, intent, amount = row.values
        if source.endswith("-invoice"):
            if not _is_authoritative_overage_intent(intent):
                continue
            field, month_field = "invoiced_usd", "months_invoiced"
        else:
            field, month_field = "estimate_usd", "months_estimate"
        d = out.setdefault(prov or "?", {"invoiced_usd": 0.0, "estimate_usd": 0.0,
                                         "months_invoiced": set(), "months_estimate": set()})
        d[field] += float(amount or 0.0)
        d[month_field].add(month)
    for d in out.values():
        d["total_usd"] = round(d["invoiced_usd"] + d["estimate_usd"], 2)
        d["invoiced_usd"], d["estimate_usd"] = round(d["invoiced_usd"], 2), round(d["estimate_usd"], 2)
        d["months_invoiced"], d["months_estimate"] = sorted(d["months_invoiced"]), sorted(d["months_estimate"])
    return out


def overage_tally_cmd():
    """`spendguard claude-code overage` — print the factual per-provider overage tally."""
    t = overage_tally()
    if not t:
        print("subscription-lane overage — nothing recorded yet (no invoice overage line, no billed overflow).")
        return 0
    print("Subscription-lane OVERAGE — factual running tally (invoice TRUTH + un-invoiced ESTIMATE), per provider:")
    grand = 0.0
    for prov in sorted(t):
        d = t[prov]
        grand += d["total_usd"]
        est = (f" + est ${d['estimate_usd']:,.2f} (un-invoiced {','.join(d['months_estimate']) or '—'})"
               if d["estimate_usd"] else "")
        print(f"  {prov:10} ${d['total_usd']:>11,.2f}  = invoice ${d['invoiced_usd']:,.2f} "
              f"({','.join(d['months_invoiced']) or '—'}){est}")
    print(f"  {'TOTAL':10} ${grand:>11,.2f}  real overage $ — invoice supersedes the estimate per month, never summed twice")
    return 0


def overflow_by_conversation():
    """{conv_id: overage paid $ (UNRECONCILED upper bound)} from the source='claude-code-overflow' rows — the turns
    that fell inside an observed overage window [weekly-cap hit → reset], booked at their full est-value. Read-only;
    empty until `claude-code overflow` has run (and empty when no overage window was observed)."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_cc_overflow_conversations as read_cc_overflow_conversations
    return {r[0] or "": float(r[1] or 0.0) for r in read_cc_overflow_conversations()}



def ingest_invoices(csv_path=None, dry=False):
    """Ingest the REAL Anthropic charges (a by-card CSV export with columns Card, Reimburse, Source, Invoice ID,
    Date, Type, Amount) into spend_events as the GROUND-TRUTH billed stream — the actual money out the door that the
    observable est-value only approximates. Three streams, kept DISTINCT (never summed blindly):
      • claude.ai base SUBSCRIPTION (the recurring $200/mo Max plan — the first $200 claude.ai charge each month) →
        subscription_usd (the flat plan fee).
      • claude.ai OVERAGE (everything else on claude.ai: the $45/$90/$250 bundles + $10-25 top-ups) → realtime_usd,
        source='anthropic-invoice': the REAL Claude Code overage, the truth the window detector only estimates.
      • Console/API credit GRANTS → realtime_usd, source='anthropic-invoice-api': these fund spendguard's OWN gated
        API calls (already tracked as USAGE), so they are the PURCHASE side — reconcile against, don't sum with, that.
    Idempotent: dedup_key='inv:<invoice_id>' (delete+rebook). $0, pure parse — no LLM, no network."""
    import csv as _csv
    import glob as _glob
    from collections import defaultdict
    import spendguard.manage.admission.admission_accessors as budget
    path = csv_path or config._cfg_get("subscription", "anthropic_invoice_csv", None)
    if not path:                                            # discover the newest by-card export (pattern, not a hardcode)
        cands = sorted(_glob.glob(os.path.expanduser("~/Documents/Anthropic*charges*.csv")),
                       key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
        path = cands[0] if cands else None
    if not path or not os.path.exists(path):
        print("claude-code invoices: no invoice CSV found. Pass --csv <path> (columns: "
              "Card,Reimburse,Source,Invoice ID,Date,Type,Amount) or set subscription.anthropic_invoice_csv.")
        return 0
    with open(path) as fh:
        raw = list(_csv.reader(fh))
    seen_base_month = set()
    parsed = []
    for r in sorted([x for x in raw[1:] if len(x) >= 7 and x[4] and x[6]], key=lambda x: x[4]):
        joined = " ".join(r).lower()
        if "subtotal" in joined or "reimburse" == (r[1] or "").strip().lower() or (len(r) > 5 and "ALL" in (r[5] or "")):
            continue                                        # skip the summary / subtotal rows
        try:
            amt = float(r[6])
        except (TypeError, ValueError):
            continue
        card = "".join(ch for ch in (r[0] or "") if ch.isdigit())[-4:] or "?"
        src = (r[2] or "").strip()
        inv = (r[3] or "").strip()
        date = (r[4] or "").strip()
        if not inv or amt <= 0:
            continue
        mo = date[:7]
        if src == "claude.ai":
            if abs(amt - 200.0) < 0.01 and mo not in seen_base_month:
                seen_base_month.add(mo)                     # the recurring monthly $200 = the base Max subscription
                stream, kind, source = "subscription", "subscription", "anthropic-invoice"
            else:
                stream, kind, source = "cc-overage", "realtime", "anthropic-invoice"
        else:                                               # Console/API credit grants (the API purchase side)
            stream, kind, source = "api-credit", "realtime", "anthropic-invoice-api"
        parsed.append({"card": card, "reimb": (r[1] or "").strip(), "src": src, "inv": inv, "date": date,
                       "amt": amt, "stream": stream, "kind": kind, "source": source})
    by_stream = defaultdict(float); by_stream_n = defaultdict(int); over_month = defaultdict(float)
    for p in parsed:
        by_stream[p["stream"]] += p["amt"]; by_stream_n[p["stream"]] += 1
        if p["stream"] == "cc-overage":
            over_month[p["date"][:7]] += p["amt"]
    if not dry:
        for s in ("anthropic-invoice", "anthropic-invoice-api"):
            try:
                budget.resolve__ledger().delete(where={"source": s}, actor="claude-code:invoices", reason="re-ingest invoices")
            except Exception as e:
                print(f"claude-code invoices: clear {s} failed ({type(e).__name__}: {str(e)[:50]})")
        for p in parsed:
            proj = "claude-code" if p["stream"] in ("subscription", "cc-overage") else "spendguard-api"
            budget.resolve__record_spend_event(
                "anthropic", "claude.ai" if p["src"] == "claude.ai" else "console-api", p["kind"], float(p["amt"]),
                project=proj, occurred_at=p["date"] + "T12:00:00+00:00", source=p["source"], basis="billed",
                intent=f"anthropic-invoice:{p['stream']}:card{p['card']}:reimb-{p['reimb'][:3].lower()}",
                actor="claudecode.ingest_invoices", invoice_id=p["inv"], dedup_key="inv:" + p["inv"])
    print(f"claude-code invoices{' (dry)' if dry else ''} — REAL Anthropic charges from {os.path.basename(path)} "
          f"({len(parsed)} charges)")
    print(f"  subscription (base $200/mo Max):  ${by_stream['subscription']:>10,.2f}  ({by_stream_n['subscription']})")
    print(f"  cc-overage   (REAL Claude Code overage): ${by_stream['cc-overage']:>10,.2f}  ({by_stream_n['cc-overage']})")
    print(f"  api-credit   (Console/API grants):  ${by_stream['api-credit']:>10,.2f}  ({by_stream_n['api-credit']})")
    print("  ── REAL Claude Code OVERAGE by month (the ground truth) ──")
    for m in sorted(over_month):
        print(f"     {m}  ${over_month[m]:,.2f}")
    if not dry:
        superseded = _supersede_overflow_for_invoiced_months()   # this invoice is now the actual-$ truth for its months
        if superseded:
            print(f"  RECONCILED: superseded {superseded} observable overflow row(s) in the newly-invoiced months "
                  f"(billed=0 → the invoice is the actual-$ overage; the estimate stays for per-conversation attribution).")
        print("  → Real overage = SUM(realtime_usd) WHERE source='anthropic-invoice' (cc-overage). api-credit is the "
              "API PURCHASE side (source='anthropic-invoice-api') — reconcile vs tracked usage, do NOT sum into it.")
    return {"by_stream": dict(by_stream), "over_month": dict(over_month)}


def attribute_overage(top=12):
    """RECONCILE the real Claude Code overage (ingested invoices, source='anthropic-invoice' cc-overage) to the
    CONVERSATIONS that caused it: distribute each MONTH's real overage across the conversations that were in an
    observed overage window that month, PROPORTIONAL to their observable overage est-value. The invoice gives the
    TOTAL truth per month; the observable window detector gives the per-conversation SHAPE. Months with real overage
    but no observed window can't be attributed (surfaced, not hidden). Read-only, $0."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_cc_attribution_evidence as read_cc_attribution_evidence
    windows, _anchor = _overage_windows(_overage_events())
    real, evidence, fallback = read_cc_attribution_evidence(windows)
    real_by_month = {r[0]: float(r[1] or 0.0) for r in real}
    rows = [r.values for r in evidence]
    obs = {}                                                # (month, conv) -> observable overage est-value
    obs_month = {}                                          # month -> total observable overage
    discarded_counts = {
        OVERAGE_DISCARD_NON_NUMERIC_REASON: 0,
        OVERAGE_DISCARD_NON_POSITIVE_REASON: 0,
    }
    discarded_identifier_sample = []
    for mo, conv_id, val in rows:                           # conv_id: don't shadow the module-level `conv` import
        try:
            v = float(val)
        except (TypeError, ValueError):
            discard_reason = OVERAGE_DISCARD_NON_NUMERIC_REASON
        else:
            discard_reason = OVERAGE_DISCARD_NON_POSITIVE_REASON if v <= 0 else None
        if discard_reason is not None:
            discarded_counts[discard_reason] += 1
            if len(discarded_identifier_sample) < OVERAGE_DISCARDED_EVIDENCE_SAMPLE_CAP:
                discarded_identifier_sample.append({
                    OVERAGE_DISCARD_MONTH_FIELD: mo,
                    OVERAGE_DISCARD_CONVERSATION_FIELD: conv_id or "",
                    OVERAGE_DISCARD_REASON_FIELD: discard_reason,
                })
            continue
        obs[(mo, conv_id or "")] = obs.get((mo, conv_id or ""), 0.0) + v
        obs_month[mo] = obs_month.get(mo, 0.0) + v
    real_by_conv = {}
    for (mo, conv_id), v in obs.items():
        tot, realm = obs_month.get(mo, 0.0), real_by_month.get(mo, 0.0)
        if tot > 0 and realm > 0:
            real_by_conv[conv_id] = real_by_conv.get(conv_id, 0.0) + realm * (v / tot)
    # FALLBACK: a month with real overage but NO observed overage window → distribute by that month's TOTAL claude-code
    # est-value share (the conversations active that month, weighted by usage). Labeled, never hidden.
    fb_months = [mo for mo in real_by_month if real_by_month[mo] > 0 and obs_month.get(mo, 0.0) <= 0]
    fb_total = 0.0
    if fb_months:
        allrows = [r.values for r in fallback]
        by_mo = {}
        for mo, conv_id, v in allrows:
            if mo in fb_months:
                by_mo.setdefault(mo, {})[conv_id or ""] = float(v or 0.0)
        for mo in fb_months:
            realm, convs = real_by_month[mo], by_mo.get(mo, {})
            tot = sum(convs.values())
            if tot > 0:
                fb_total += realm
                for conv_id, v in convs.items():
                    real_by_conv[conv_id] = real_by_conv.get(conv_id, 0.0) + realm * (v / tot)
    unattr = sum(real_by_month.values()) - sum(real_by_conv.values())
    titles = _sidebar_titles() if top and real_by_conv else {}
    print("claude-code overage ATTRIBUTION — real invoice overage distributed to conversations")
    print(f"  real overage ${sum(real_by_month.values()):,.2f} (invoices) → attributed ${sum(real_by_conv.values()):,.2f}"
          + (f"  ·  ${fb_total:,.2f} via est-value share (months with no cap-hit window)" if fb_total > 0.005 else "")
          + (f"  ·  ${unattr:,.2f} unattributable" if unattr > 0.5 else ""))
    for conv_id, v in sorted(real_by_conv.items(), key=lambda x: -x[1])[:top]:
        print(f"    ${v:8.2f}  {_conv_label(conv_id, titles)}")
    result = OverageAttributionResult(real_by_conv)
    result.discarded_evidence = {
        OVERAGE_DISCARD_COUNTS_FIELD: discarded_counts,
        OVERAGE_DISCARD_SAMPLE_FIELD: discarded_identifier_sample,
    }
    return result


def _cc_conv_rows(min_day=None):
    """{conv_id: [(occurred_at, model, in_tok, cache_read, cache_write), …] ordered by ts} from the claude-code
    est-value rows. One focused SELECT; read-only. context per turn = in_tok + cache_read + cache_write."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_cc_conversation_turns as read_cc_conversation_turns
    rows = [r.values for r in read_cc_conversation_turns(min_day)]
    out = {}
    for conv_id, occ, model, i, cr, cw in rows:            # conv_id: don't shadow the module-level `conv` import
        out.setdefault(conv_id or "", []).append((occ, model or "?", int(i or 0), int(cr or 0), int(cw or 0)))
    return out


def _cache_read_rate(model):
    """$/token for a cache READ of `model` (the recurring cost of re-reading retained context each turn): the
    canonical `cached_in` rate if priced, else None. From pricing only — never an invented number."""
    try:
        from ... import pricing
        p = pricing.price(model) or {}
        cin = p.get("cached_in")
        return (float(cin) / 1e6) if cin is not None else None
    except Exception:
        return None


def measured_compaction_ratio(min_drop=2.0):
    """Median k = context_before / context_after over OBSERVED large context DROPS across claude-code conversations.
    A compaction (or /clear, or topic reset) sharply drops the re-read context between consecutive turns, so the
    reduction factor is MEASURABLE from the ledger itself — never assumed. Only drops of at least `min_drop`× count
    (a real reset, not turn-to-turn wobble). Returns (k, n_events); (None, 0) when none is observed — so 'compacting
    cuts it ~k×' is only ever shown from measured evidence."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_cc_compaction_median
    return resolve_read_cc_compaction_median(min_drop)


def context_trajectory(conv_id):
    """Per-conversation context stats from the ledger: {turns, current, max, mean, recurring_read_usd_per_turn,
    model} where context = in_tok + cache_read + cache_write per turn. `current` = the last turn's context (what each
    further turn re-reads); recurring_read_usd_per_turn = last turn's cache_read × the model's cache-read rate — the $
    this open session spends EVERY turn just re-reading its retained context. None where unpriced/empty."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_cc_context_trajectory
    row = resolve_read_cc_context_trajectory(conv_id)
    if not row["turns"]:
        return {"turns": 0, "current": 0, "max": 0, "mean": 0.0, "recurring_read_usd_per_turn": None, "model": None}
    rate = _cache_read_rate(row["model"])
    recur = (row["cache_read"] * rate) if rate is not None else None
    return {"turns": row["turns"], "current": row["current"], "max": row["maximum"], "mean": row["mean"],
            "recurring_read_usd_per_turn": recur, "model": row["model"]}


def compaction_candidates(min_context=None, min_turns=None, min_day=None, limit=None):
    """Conversations sustaining a large re-read context — the ones expensive to keep OPEN. A conversation qualifies
    when its most-recent `min_turns` turns ALL have context (in+cache_read+cache_write) >= `min_context`. For each:
    current context, mean, recurring re-read $/turn, and (only when k is MEASURED) the $/turn a compaction would save.
    Config: advisor.compaction_context_tokens, advisor.compaction_min_turns. The threshold only PRE-FILTERS which
    sessions to surface; whether the retained context is still worth its cost is an agentic call, not made here.
    Returns (candidates sorted by recurring $/turn desc, (k, k_n), scan-stats {examined, flagged, too_few_turns,
    below_threshold, returned}. `limit` bounds the returned list after ranking by recurring cost; flagged counts
    all qualifying conversations even when the list is shorter. Defaults to the configured ledger row cap."""
    min_context = int(min_context if min_context is not None
                      else config._cfg_get("advisor", "compaction_context_tokens", 100000))
    min_turns = int(min_turns if min_turns is not None
                    else config._cfg_get("advisor", "compaction_min_turns", 5))
    k, k_n = measured_compaction_ratio()
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_cc_compaction_scan
    result_limit = limit if limit is not None else config.LEDGER_READ_ROW_CAP
    if result_limit <= 0:
        raise ValueError("Compaction candidate limit must be positive")
    page_size = config.LEDGER_READ_ROW_CAP
    out = []
    for rows, scan in resolve_read_cc_compaction_scan(min_context, min_turns, min_day, page_size):
        for row in rows:
            # Eligibility is scoped to min_day; historically trajectory used the whole conversation.
            if min_day:
                traj = context_trajectory(row["conv_id"])
            else:
                rate = _cache_read_rate(row["model"])
                recur = row["cache_read"] * rate if rate is not None else None
                traj = {"turns": row["turns"], "current": row["current"], "mean": row["mean"],
                        "recurring_read_usd_per_turn": recur}
            recur = traj["recurring_read_usd_per_turn"]
            saved = (recur * (1.0 - 1.0 / k)) if (recur is not None and k) else None
            out.append({"conv_id": row["conv_id"], "turns": traj["turns"], "current": traj["current"],
                        "mean": traj["mean"], "recurring_read_usd_per_turn": recur, "compact_k": k,
                        "saved_usd_per_turn": saved})
        out.sort(key=lambda r: (r["recurring_read_usd_per_turn"] or 0.0), reverse=True)
        del out[result_limit:]
    out.sort(key=lambda r: (r["recurring_read_usd_per_turn"] or 0.0), reverse=True)
    return out, (k, k_n), {"examined": scan["examined"], "flagged": scan["flagged"],
                           "returned": len(out), "too_few_turns": scan["too_few_turns"],
                           "below_threshold": scan["below_threshold"]}


_RESIDENCY_SOURCES = ("instructions", "tool_result", "conversation")
_SYSTEM_REMINDER_MARK = "<system-reminder>"   # the FIXED injected wrapper — format detection, never a meaning judgement
RESIDENCY_TRANSCRIPT_INDEX_STATE = "residency_transcript_index"
RESIDENCY_TRANSCRIPT_INDEX_VERSION = 2


def _residency_transcript_file_signature(path):
    """Invalidate on append, rewrite, replacement and restored-mtime edits alike."""
    stat = os.stat(path)
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def _residency_membership_checksum(signature, sessions):
    """Bind persisted membership to its file signature, detecting damaged cache data."""
    payload = json.dumps([signature, sessions], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _residency_indexed_records(conv_id):
    """Parse only changed files and this session's files after a complete cold index.

    Membership comes from every record's sessionId, never a filename guess: resumed
    sessions can occur in arbitrary files. Metadata is still checked for EVERY file
    each call, including newly discovered files; no TTL or history cutoff can hide
    evidence. The rebuildable cache contains memberships, not transcript excerpts.
    """
    root = os.path.abspath(_projects_dir())
    if not os.path.isdir(root):
        return []
    cached = config.load_state(RESIDENCY_TRANSCRIPT_INDEX_STATE, {})
    if not isinstance(cached, dict) or cached.get("version") != RESIDENCY_TRANSCRIPT_INDEX_VERSION \
            or cached.get("root") != root or not isinstance(cached.get("files"), dict):
        cached = {}
    prior_files = cached.get("files", {})
    fresh_files, matching_records = {}, []
    for path in sorted(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)):
        signature = _residency_transcript_file_signature(path)
        previous = prior_files.get(path)
        valid = (isinstance(previous, dict) and previous.get("signature") == signature
                 and isinstance(previous.get("sessions"), list))
        if valid:
            try:
                valid = previous.get("checksum") == _residency_membership_checksum(signature, previous["sessions"])
            except (TypeError, ValueError, RecursionError):
                valid = False
        if valid:
            fresh_files[path] = previous
        if not valid or conv_id in previous["sessions"]:
            # Preserve all matching records while building membership in one pass.
            sessions, structured_sessions = {}, {}
            for record in _scan_new_lines(path, 0, strict=True):
                if not valid:
                    session = record.get("sessionId")
                    try:
                        sessions.setdefault(session, session)
                    except TypeError:
                        structured_sessions.setdefault(json.dumps(session, sort_keys=True), session)
                if record.get("sessionId") == conv_id:
                    matching_records.append(record)
            if _residency_transcript_file_signature(path) != signature:
                raise OSError(f"transcript changed during residency read: {path}")
            if not valid:
                fresh_files[path] = {"signature": signature,
                                     "sessions": list(sessions.values()) + list(structured_sessions.values())}
                fresh_files[path]["checksum"] = _residency_membership_checksum(signature, fresh_files[path]["sessions"])
    fresh = {"version": RESIDENCY_TRANSCRIPT_INDEX_VERSION, "root": root, "files": fresh_files}
    if fresh != cached:
        config.save_state(RESIDENCY_TRANSCRIPT_INDEX_STATE, fresh)
    return matching_records


def _conv_transcript_records(conv_id):
    """Ordered transcript records for one conversation (sessionId) across resume/branch files, each assistant
    message.id counted ONCE. Missing projects dir yields []; incomplete file reads
    raise so status renderers can name the gap instead of reporting partial totals."""
    recs, seen = [], set()
    for r in _residency_indexed_records(conv_id):
        mid = (r.get("message") or {}).get("id")
        if mid is not None:
            if mid in seen:
                continue
            seen.add(mid)
        recs.append(r)
    return recs


def _resident_instruction_tokens(paths):
    """Resident INSTRUCTION tokens from the EXPLICIT `paths` the caller supplies (the global + repo CLAUDE.md and the
    MEMORY.md it means) — never discovered ambiently from the host cwd/home, so the number is REPRODUCIBLE and its
    sources are recorded. Returns (total_tokens, [(path, tokens) actually read]); an unreadable path contributes 0 and
    is omitted, so a missing instruction file never inflates or silently decides the count."""
    total, measured = 0, []
    for p in (paths or []):
        try:
            with open(os.path.expanduser(p), errors="ignore") as fh:
                t = _toklen(fh.read())
            total += t
            measured.append((p, t))
        except OSError:
            pass
    return total, measured


def residency_block_retention_cost(model, tokens, remaining_turns):
    """Catalog-priced cache reads for keeping a block through remaining turns."""
    from ... import pricing
    if _cache_read_rate(model) is None:
        return None
    return pricing.realtime_cost(model, tokens, 0, cached_in_tok=tokens) * remaining_turns


def residency_counterfactual_costs(model, tokens, remaining_turns, return_tokens):
    """Price a resident block versus delegating its read once and returning a bounded summary.

    The resident path pays the cache-read rate on every remaining main-thread turn. The delegated path pays ONE
    cache creation/write for the evidence plus ordinary output for the bounded return. These are distinct token
    classes: passing the evidence as both ordinary input and cache creation would charge the read twice.
    """
    from ... import pricing
    resident = residency_block_retention_cost(model, tokens, remaining_turns)
    delegated = pricing.realtime_cost(model, 0, return_tokens, cache_creation_tok=tokens)
    return resident, delegated


def residency_decomposition(conv_id, instruction_tokens=None, instruction_paths=None):
    """Decompose a conversation's RESIDENT-context cost by SOURCE — the finding that most Claude-Code burn is
    re-reading retained context, not new work, and WHICH retained content is expensive. A resident item costs
    tokens × (turns it stayed in the transcript) × the cache-read rate; the session's MEASURED recurring cache-read $
    is split across sources by that resident token-turn WEIGHT, so the split RECONCILES with the measured total by
    construction (the SHARE answers 'what is expensive'; the measured total is 'how much').

    Sources (structural — parsed from block type / role / the fixed system-reminder wrapper, never a meaning call):
    accumulated tool_result blocks; instructions (from the
    caller's EXPLICIT instruction_paths / instruction_tokens — resident every turn, small, reported but NOT led with);
    user_prompt; assistant_output; injected system_reminder. Instruction provenance is recorded on the output so the
    number is reproducible, never ambiently sourced from the host. Returns {turns, measured_recurring_usd,
    per_turn_usd, by_source_usd, by_tool_usd, top_contributors, instruction_tokens, instruction_source, reconciles}.
    $0 — pure parse + pricing, no LLM call."""
    recs = _conv_transcript_records(conv_id)
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_cc_residency_totals as read_cc_residency_totals
    residency_totals = read_cc_residency_totals(conv_id)
    measured = residency_totals["measured_recurring_usd"]
    turn, id2tool, items = 0, {}, []           # items: (source, tool|None, tokens, entry_turn, label)
    seen_tool_results = set()                   # _conv_transcript_records already dedups records by message.id; a
    for r in recs:                              # tool_result's USER record carries no message.id, so dedup its replay
        msg = r.get("message") or {}            # across resume/branch/compaction files by the tool_use_id it answers
        role = r.get("type") or msg.get("role")
        content = msg.get("content")
        blocks = content if isinstance(content, list) else (
            [{"type": "text", "text": content}] if isinstance(content, str) else [])
        for b in blocks:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "tool_use":
                id2tool[b.get("id")] = b.get("name", "?")
            elif bt == "tool_result":
                tuid = b.get("tool_use_id")
                if tuid:
                    if tuid in seen_tool_results:
                        continue
                    seen_tool_results.add(tuid)
                tc = b.get("content")
                s = tc if isinstance(tc, str) else (
                    " ".join(x.get("text", "") for x in tc if isinstance(x, dict)) if isinstance(tc, list) else "")
                tool = id2tool.get(tuid, "?")
                items.append(("tool_result", tool, _toklen(s or ""), turn, f"{tool}:{tuid or '?'}"))
            elif bt == "text":
                s = b.get("text") or ""
                if role == "assistant" or msg.get("role") == "assistant":
                    items.append(("conversation", None, _toklen(s), turn, "assistant"))
                else:
                    items.append(("conversation", None, _toklen(s), turn,
                                  "system-reminder" if _SYSTEM_REMINDER_MARK in s else "user"))
        if msg.get("usage") and msg.get("model"):
            turn += 1
    # The MEASURED recurring $ is the ledger's reconciled cache-read for THIS conv, so its turn count (len(seq)) is the
    # basis the dollars live on — anchor total_turns there. The transcript can carry MORE turns than the ledger
    # attributes here: resume/compaction REPLAYS messages first counted under another conv (counted_ids is global) —
    # physically resident here, billed there. Map each item's transcript position onto the ledger basis so entry and
    # total never mix two turn scales (identity when they agree, as in the offline test).
    transcript_turns = turn
    total_turns = residency_totals["turns"] or turn or 1
    entry_scale = (total_turns / transcript_turns) if transcript_turns else 1.0
    if instruction_tokens is not None:
        instr, instr_src = int(instruction_tokens), "declared"
    else:
        instr, instr_src = _resident_instruction_tokens(instruction_paths)   # [] when no paths given → unmeasured (honest 0)
    by_source = {c: 0 for c in _RESIDENCY_SOURCES}
    by_tool = {}
    tool_items = []
    for src, tool, toks, entry, label in items:
        remaining = max(1, round(total_turns - entry * entry_scale))   # turns re-read after it landed, on the ledger basis
        w = toks * remaining
        by_source[src] += w
        if src == "tool_result":
            by_tool[tool] = by_tool.get(tool, 0) + w
            tool_items.append((label, tool, toks, remaining, w))
    by_source["instructions"] = instr * total_turns    # system-prompt instructions: resident on EVERY turn
    total_w = sum(by_source.values()) or 1
    usd = (lambda w: (measured * w / total_w) if measured is not None else None)
    src_usd = {c: usd(w) for c, w in by_source.items()}
    tool_usd = {t: usd(w) for t, w in by_tool.items()}
    from ...config_schema import SETTINGS as _CONFIG_SETTINGS
    _res_specs = {s["key"]: s for s in _CONFIG_SETTINGS if s.get("section") == "residency_gate"}
    top_n = int(config._cfg_get("residency_gate", "receipt_top_n", _res_specs["receipt_top_n"]["default"]))
    return_tokens = int(config._cfg_get("residency_gate", "subagent_return_tokens",
                                        _res_specs["subagent_return_tokens"]["default"]))
    top = []
    for label, tool, toks, remaining, weight in sorted(tool_items, key=lambda row: row[-1], reverse=True)[:top_n]:
        allocated = usd(weight)
        try:
            resident_direct, subagent = residency_counterfactual_costs(
                residency_totals["model"], toks, remaining, return_tokens)
        except Exception:
            resident_direct = subagent = None
        top.append({"label": label, "tool": tool, "tokens": toks, "remaining_turns": remaining,
                    "resident_usd": resident_direct, "allocated_measured_usd": allocated,
                    "subagent_usd": subagent})
    reconciles = measured is None or abs(sum(v for v in src_usd.values() if v) - measured) <= max(1e-9, 0.01 * measured)
    return {"conv_id": conv_id, "turns": total_turns,
            "measured_recurring_usd": (round(measured, 4) if measured is not None else None),
            "per_turn_usd": (round(measured / total_turns, 4) if measured is not None else None),
            "by_source_usd": {k: (round(v, 4) if v is not None else None) for k, v in src_usd.items()},
            "by_tool_usd": {k: (round(v, 4) if v is not None else None)
                            for k, v in sorted(tool_usd.items(), key=lambda kv: (kv[1] or 0), reverse=True)},
            "top_contributors": top,
            "instruction_tokens": instr, "instruction_source": instr_src,
            "gaps": residency_totals["gaps"], "reconciles": reconciles and not residency_totals["gaps"]}


def _residency_summary_cache_path():
    return os.path.join(os.path.dirname(config.db_path()), RESIDENCY_SUMMARY_CACHE_NAME)


def _render_residency_decomposition_lines(result):
    """Render an already-computed residency decomposition without touching a ledger or transcript."""
    measured = result.get("measured_recurring_usd")
    if measured is None:
        return ["residency : cache-read cost unavailable (model unpriced)"]
    buckets = result["by_source_usd"]
    lines = [("residency : Est sub value cache-read $%.4f = instructions $%.4f + tool_result $%.4f + conversation $%.4f"
              % (measured, buckets["instructions"] or 0, buckets["tool_result"] or 0,
                 buckets["conversation"] or 0))]
    turns = result["turns"]
    lines.append("            Est sub value $%.4f/turn = instructions $%.4f + tool_result $%.4f + conversation $%.4f" %
                 (measured / turns, (buckets["instructions"] or 0) / turns,
                  (buckets["tool_result"] or 0) / turns, (buckets["conversation"] or 0) / turns))
    for residency_gap in result["gaps"]:
        lines.append("            GAP %s: %s\n%s" %
                     (residency_gap["unit"], residency_gap["error"], residency_gap["traceback"]))
    for item in result["top_contributors"]:
        resident = item.get("allocated_measured_usd")
        alternative = item.get("subagent_usd")
        comparison = ("$%.4f of the re-read cost vs $%.4f to read once in a subagent" % (resident, alternative)
                      if resident is not None and alternative is not None else "cost unavailable")
        lines.append("            %s · %s tok, resident ~%s turns · %s" %
                     (item["label"], item["tokens"], item["remaining_turns"], comparison))
    return lines


def refresh_residency_summary_cache(conv_id=None):
    """Explicit slow path: decompose a complete transcript and persist its bounded diagnostic summary."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_cc_residency_totals as read_cc_residency_totals

    if not conv_id:
        conv_id = read_cc_residency_totals()["conv_id"]
    if not conv_id:
        return ["residency : no Claude Code transcript data"]
    paths = [os.path.expanduser("~/.claude/CLAUDE.md")]
    paths += glob.glob(os.path.expanduser("~/.claude/projects/*/memory/MEMORY.md"))
    result = residency_decomposition(conv_id, instruction_paths=paths)
    # This computed-at stamp is persisted.
    computed_at = time.time()
    config.update_json(
        _residency_summary_cache_path(),
        lambda _old: {"ts": computed_at, "conv_id": conv_id, "result": result},
        reason="residency summary cache", quarantine_unparseable=True, keep_backups=0,
    )
    return _render_residency_decomposition_lines(result)


def residency_summary_lines(refresh_command, conv_id=None):
    """Bounded cache-only receipt/doctor rendering; never reads ledgers or tokenizes transcripts inline."""
    cache_path = _residency_summary_cache_path()
    try:
        if not os.path.exists(cache_path):
            return [f"residency : unknown (never refreshed; run spendguard {refresh_command})"]
        if os.path.getsize(cache_path) > RESIDENCY_SUMMARY_CACHE_MAX_BYTES:
            return ["residency : unknown (stale; cached summary exceeds its size budget)"]
        with open(cache_path, encoding="utf-8") as cache_file:
            cached = json.load(cache_file)
        computed_at = float(cached.get("ts", 0.0))
        # This measures the age of a stamp persisted by another process.
        age = time.time() - computed_at
        if age >= RESIDENCY_SUMMARY_FRESHNESS_SECONDS:
            return [f"residency : unknown (stale; age {age:.0f}s, limit {RESIDENCY_SUMMARY_FRESHNESS_SECONDS:g}s; run spendguard {refresh_command})"]
        if conv_id and cached.get("conv_id") != conv_id:
            return ["residency : unknown (stale; cached summary is for another conversation)"]
        result = cached.get("result")
        if not isinstance(result, dict):
            return ["residency : unknown (stale; cached summary is invalid)"]
        return _render_residency_decomposition_lines(result)
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        return [f"residency : unknown (stale; cache unreadable: {type(exc).__name__})"]


def receipt_residency_snapshot(refresh_command):
    """Capture the cached residency summary with its conversation identity."""
    path = _residency_summary_cache_path()
    try:
        if os.path.getsize(path) > RESIDENCY_SUMMARY_CACHE_MAX_BYTES:
            return {"lines": residency_summary_lines(refresh_command), "session_id": None}
        with open(path, encoding="utf-8") as cache_file:
            session_id = json.load(cache_file).get("conv_id")
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        session_id = None
    return {"lines": residency_summary_lines(refresh_command, session_id), "session_id": session_id}


def context_cmd(conv_id=None, top=10):
    """`claude-code context` — the compaction view: open conversations whose sustained re-read context makes them
    expensive to keep alive, each with its $/turn re-read cost and (when k is measured from real compactions) the
    $/turn a compaction would save. With --conv <uuid>, one conversation's trajectory."""
    if conv_id:
        t = context_trajectory(conv_id)
        r = t["recurring_read_usd_per_turn"]
        print(f"conversation {_conv_label(conv_id, _sidebar_titles(), 40)} ({conv_id[:12]}) — "
              f"{t['turns']} turns · model {t.get('model') or '?'}")
        print(f"  context tokens: current {t['current']:,} · max {t['max']:,} · mean {t['mean']:,.0f}")
        print(f"  recurring re-read cost: {('$%.4f/turn' % r) if r is not None else '—'} at the current context "
              f"(what every further turn costs just to re-read what's retained)")
        # RESIDENCY by source: WHICH retained content is expensive. Instruction paths passed EXPLICITLY (this is the
        # user-facing command; the paths are recorded as provenance on the result, never an ambient decider).
        _instr = [os.path.expanduser("~/.claude/CLAUDE.md"), os.path.join(os.getcwd(), "CLAUDE.md")]
        _instr += glob.glob(os.path.expanduser("~/.claude/projects/*/memory/MEMORY.md"))
        rd = residency_decomposition(conv_id, instruction_paths=_instr)
        if rd["measured_recurring_usd"] is not None:
            print(f"  residency by source (recurring $/turn ${rd['per_turn_usd']:.4f} × {rd['turns']} turns):")
            for _k in ("instructions", "tool_result", "conversation"):
                _v = rd["by_source_usd"].get(_k)
                if _v:
                    print(f"    {_k:<16} ${_v:.4f}")
            if rd["by_tool_usd"]:
                _tt = " · ".join(f"{t} ${u:.4f}" for t, u in list(rd["by_tool_usd"].items())[:5] if u)
                print(f"    └ tool_result by tool: {_tt}")
            print("    ↑ instructions (CLAUDE.md/MEMORY.md) are resident but SMALL — trimming them is a rounding error; "
                  "the lever is accumulated tool output. WHETHER a given tool result could have been delegated (read "
                  "once in a subagent, not re-read every turn) is an agentic call about the work's shape, not decided here.")
        return 0
    cands, (k, k_n), stats = compaction_candidates(limit=top)
    ktxt = (f"measured compaction ratio k≈{k:.1f}× (from {k_n} observed context drops)" if k
            else "compaction ratio not yet measured (no context-drop events seen) — savings shown as —")
    thr = int(config._cfg_get("advisor", "compaction_context_tokens", 100000))
    print(f"claude-code context — compaction candidates (re-read context ≥ {thr:,} tok sustained); {ktxt}")
    print(f"  scanned {stats['examined']:,} conversations → {stats['flagged']} candidate(s) "
          f"({stats['returned']:,} returned · {stats['below_threshold']:,} below threshold · {stats['too_few_turns']:,} too few turns)")
    if not cands:
        print("  (no open conversation is sustaining a context above the threshold)")
        return 0
    titles = _sidebar_titles()
    for c in cands:
        r = c["recurring_read_usd_per_turn"]; s = c["saved_usd_per_turn"]
        rtxt = ("$%.4f/turn" % r) if r is not None else "—"
        stxt = (" → compacting saves ~$%.4f/turn" % s) if s is not None else ""
        print(f"  current {c['current']:>9,} tok · {c['turns']:>4} turns · re-read {rtxt}{stxt}  ·  "
              f"{_conv_label(c['conv_id'], titles, 30)}")
    print("  ↑ the threshold only PRE-FILTERS; whether a session's retained context is still worth its per-turn cost "
          "is an agentic judgement (read the session), never decided by this number.")
    return 0


def _sidebar_store_dir():
    """The desktop app's session STORE dir (where sidebar titles live), distinct from the transcript dir
    (_projects_dir). Env-overridable; defaults to the macOS Application Support location."""
    return os.environ.get("SPENDGUARD_CC_SESSIONS_DIR") or os.path.expanduser(
        "~/Library/Application Support/Claude/claude-code-sessions")


def _sidebar_titles():
    """{transcript-uuid: human SIDEBAR title} from the desktop app's session store (each record's cliSessionId ==
    the transcript uuid). A transcript can have several session json files (resumes/bridges); keep the most recently
    active one. Best-effort → {} when the store is absent (a non-desktop / headless host) — the caller then falls
    back to the uuid, so a missing store degrades the LABEL, never the numbers."""
    out = {}
    paths = list(_walk_session_files(_sidebar_store_dir(), ".json", "local_"))
    for record in _session_cache_scan("sidebar", paths, _parse_sidebar_session):
        if not record:
            continue
        cli, title, activity = record
        if cli not in out or activity > out[cli][0]:
            out[cli] = (activity, title)
    return {key: value[1] for key, value in out.items()}


def _parse_sidebar_session(path):
    try:
        with open(path, "r", errors="replace") as fh:
            record = json.load(fh)
    except (OSError, ValueError) as exc:
        config.warn_once("[spendguard] sidebar session unreadable: %s" % exc)
        return None
    if not record.get("cliSessionId") or not record.get("title"):
        return None
    return [record["cliSessionId"], record["title"], record.get("lastActivityAt") or 0]


def _conv_label(conv_id, titles, width=34):
    """Human label for a conversation: its sidebar title if the desktop store has one, else the raw uuid. Titles are
    resolved at READ time (they change; denormalizing a stale copy into the ledger would rot)."""
    t = titles.get(conv_id)
    return (t[:width] if t else (conv_id or "?")[:width])


def conversations_cmd(top=15):
    """`claude-code conversations` — the unified per-conversation view: top conversations by est-value, each labeled by
    its human SIDEBAR TITLE, with turns, current max re-read context, and (when reconciled) the REAL $ that overflowed
    the weekly cap. The est-value and the real-overflow axes are shown SEPARATELY, never summed."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_cc_top_conversations as read_cc_top_conversations
    rows = [r.values for r in read_cc_top_conversations()]
    titles = _sidebar_titles()
    over = overflow_by_conversation()
    data = [{"conv": c or "", "est": float(e or 0.0), "turns": int(n or 0), "maxctx": int(mx or 0),
             "over": over.get(c or "", 0.0)} for c, e, n, mx in rows]
    data.sort(key=lambda r: -r["est"])
    any_over = any(r["over"] > 0 for r in data)
    head = ("  ::  Real overflow $ shown as a SEPARATE column (reconciled; never summed with est-value)" if any_over
            else "  (run `claude-code overflow --cap-usd <$/week>` to add the Real overflow $ column)")
    print(f"claude-code conversations — top {top} of {len(data)} by est-value{head}")
    for r in data[:top]:
        otxt = (f"  ·  Real overflow ${r['over']:,.2f}" if r["over"] > 0 else "")
        print(f"  ${r['est']:8.2f} est · {r['turns']:>5} turns · {r['maxctx']:>9,} max ctx · "
              f"{_conv_label(r['conv'], titles)}{otxt}")
    return 0


def stamp_claudecode_plan_basis(st=None, progress=None):
    from .plan_usage_basis import capture_claudecode_plan_basis as stamp_basis
    return stamp_basis(st, _projects_dir, _read_session_digests, progress=progress)


def show_claudecode_report(days=None):
    st, passinfo = update()
    _save_claudecode_state(st)
    cutoff = None
    if days:
        cutoff = (datetime.date.today() - datetime.timedelta(days=int(days))).isoformat()
    spend = [v for v in st["ledger"].values() if not v.get("_work") and (not cutoff or v["day"] >= cutoff)]
    work = [v for v in st["ledger"].values() if v.get("_work")]
    try:
        stamp_claudecode_plan_basis(st)
    except Exception:
        pass
    byproj = {}
    for r in spend:
        p = byproj.setdefault(r["project"], {"cost": 0.0, "turns": 0, "models": set()})
        p["cost"] += r["cost"]; p["turns"] += r["turns"]; p["models"].add(r["model"])
    total = sum(p["cost"] for p in byproj.values())
    span = sorted(r["day"] for r in spend)
    rng = f"{span[0]} → {span[-1]} ({len(set(span))} days)" if span else "no data"
    print(f"Claude Code USAGE VALUE — {len(st['sessions'])} sessions · {rng}{' · last %sd' % days if days else ' · ALL-TIME'}\n")
    print(f"  {'project':<22}{'value $':>10}{'turns':>9}  models")
    for proj, p in sorted(byproj.items(), key=lambda x: -x[1]["cost"]):
        wk = next((w for w in work if w["project"] == proj), None)
        print(f"  {proj[:21]:<22}{('$%.2f' % p['cost']):>10}{p['turns']:>9}  {', '.join(sorted(m for m in p['models'] if m))[:40]}")
        if wk:
            tools = ", ".join(f"{k}×{v}" for k, v in sorted(wk["tools"].items(), key=lambda x: -x[1])[:5])
            print(f"  {'':<22}└ work: {tools}  ·  {len(wk['files'])} files touched")
    print(f"\n  {'TOTAL VALUE':<22}{('$%.2f' % total):>10}")
    print("  ⚠ this is USAGE VALUE (tokens × API pricing) — what it WOULD cost at API rates, NOT $ billed. On a")
    print("    subscription it's covered by the flat plan: \"~$X of value for your $Y/mo plan\". `claude-code sync`")
    print("    pushes it as channel=claude-code, billed=false, so the dashboard keeps it OUT of actual spend.")
    return 0


def _session_fact_tables(db):
    db.execute("CREATE TABLE IF NOT EXISTS session_fact_files (path TEXT PRIMARY KEY, device INTEGER, inode INTEGER, "
               "size INTEGER, mtime INTEGER, offset INTEGER, fingerprint TEXT, complete INTEGER, version INTEGER, metadata TEXT)")
    columns = [row[1] for row in db.execute("PRAGMA table_info(session_fact_messages)")]
    if columns and "path" in columns:
        # This cache format has never been released; stale facts are rebuildable.
        db.execute("DROP TABLE session_fact_messages")
        db.execute("DELETE FROM session_fact_files")
        db.execute("DROP TABLE IF EXISTS session_fact_partial")
    db.execute("CREATE TABLE IF NOT EXISTS session_fact_paths (id INTEGER PRIMARY KEY, path TEXT UNIQUE)")
    db.execute("CREATE TABLE IF NOT EXISTS session_fact_models (id INTEGER PRIMARY KEY, model TEXT UNIQUE)")
    db.execute("CREATE TABLE IF NOT EXISTS session_fact_messages (file_id INTEGER, position INTEGER, message_id TEXT, "
               "day TEXT, model_id INTEGER, usage TEXT, tools TEXT, files TEXT, PRIMARY KEY(file_id, position)) WITHOUT ROWID")
    db.execute("CREATE TABLE IF NOT EXISTS session_fact_partial (path TEXT PRIMARY KEY, metadata TEXT)")
    db.commit()


def _session_fact_extract(record, metadata):
    """Extract only the facts consumed by the session digest, before replay deduplication."""
    if not metadata["first_record_seen"]:
        metadata["first_record_seen"] = True
        metadata["first_day"] = (record.get("timestamp") or "")[:10]
    if not metadata["cwd"] and record.get("cwd"):
        metadata["cwd"] = record.get("cwd")
    if not metadata["branch"] and record.get("gitBranch"):
        metadata["branch"] = record.get("gitBranch")
    message = record.get("message") or {}
    content = message.get("content")
    if not metadata["prompt"] and (record.get("type") == "user" or message.get("role") == "user"):
        prompt = content if isinstance(content, str) else (" ".join(
            block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text")
            if isinstance(content, list) else "")
        prompt = (prompt or "").strip().replace("\n", " ")
        if conv._is_user_ask(record, prompt, None):
            metadata["prompt"] = prompt[:200]
    tools, files = [], []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                tools.append(block.get("name", "?"))
                inputs = block.get("input") or {}
                for key in _TOOL_FILE_KEYS:
                    if inputs.get(key):
                        files.append(os.path.basename(str(inputs[key])))
    message_id = message.get("id")
    usage = message.get("usage") or {}
    packed_usage = [usage.get(key) for key in SESSION_FACT_USAGE_FIELDS] if usage else []
    return (None if message_id is None else json.dumps(message_id), (record.get("timestamp") or "")[:10],
            message.get("model"), json.dumps(packed_usage, separators=(",", ":")),
            json.dumps(tools, separators=(",", ":")), json.dumps(files, separators=(",", ":")))


def _scan_session_fact_file(db, path, stat, previous, progress, files_done, files_total, byte_count, batch_state=None):
    if batch_state is None:
        batch_state = {}
        immediate = True
    else:
        immediate = False
    batch_state.setdefault("started", time.monotonic())
    batch_state.setdefault("bytes", 0)
    if "limits" not in batch_state:
        batch_state["limits"] = (int(config._cfg_get("session_facts", "batch_bytes",
            os.environ.get("SPENDGUARD_SESSION_FACT_BATCH_BYTES", SESSION_FACT_BATCH_BYTES_DEFAULT))),
            float(config._cfg_get("session_facts", "batch_seconds",
            os.environ.get("SPENDGUARD_SESSION_FACT_BATCH_SECONDS", SESSION_FACT_BATCH_SECONDS_DEFAULT))))
    batch_bytes, batch_seconds = batch_state["limits"]
    db.execute("INSERT OR IGNORE INTO session_fact_paths(path) VALUES (?)", (path,))
    file_id = db.execute("SELECT id FROM session_fact_paths WHERE path = ?", (path,)).fetchone()[0]
    model_ids = {}
    def save_session_fact_message(position, facts):
        message_id, day, model, usage, tools, files = facts
        if model is None:
            model_id = None
        else:
            if model not in model_ids:
                db.execute("INSERT OR IGNORE INTO session_fact_models(model) VALUES (?)", (model,))
                model_ids[model] = db.execute("SELECT id FROM session_fact_models WHERE model = ?", (model,)).fetchone()[0]
            model_id = model_ids[model]
        db.execute("INSERT OR REPLACE INTO session_fact_messages VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (file_id, position, message_id, day, model_id, usage, tools, files))
    fresh = {"cwd": None, "branch": "", "prompt": "", "first_record_seen": False, "first_day": ""}
    # A changed file may have been rewritten before it grew. A bounded
    # fingerprint cannot establish that its entire cached prefix is intact.
    identity = _session_sqlite_identity(stat)
    resume = bool(identity is not None and previous and previous[0:4] == (*identity[:2], stat.st_size, identity[2])
                  and previous[6] == SESSION_FACT_FORMAT_VERSION and stat.st_size >= previous[4])
    if resume:
        resume = _overage_prefix_fingerprint(path, previous[4]) == previous[5]
        byte_count[0] += min(previous[4], OVERAGE_FINGERPRINT_WINDOW_BYTES)
    if resume:
        offset, metadata = previous[4], json.loads(previous[7])
        db.execute("DELETE FROM session_fact_messages WHERE file_id = ? AND position >= ?", (file_id, offset))
        db.execute("DELETE FROM session_fact_partial WHERE path = ?", (path,))
    else:
        offset, metadata = 0, fresh
        db.execute("DELETE FROM session_fact_messages WHERE file_id = ?", (file_id,))
        db.execute("DELETE FROM session_fact_files WHERE path = ?", (path,))
        db.execute("DELETE FROM session_fact_partial WHERE path = ?", (path,))
    checkpoint_position = [offset]
    def checkpoint(complete):
        fingerprint = _overage_prefix_fingerprint(path, offset)
        byte_count[0] += min(offset, OVERAGE_FINGERPRINT_WINDOW_BYTES)
        db.execute("INSERT OR REPLACE INTO session_fact_files VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (path, *(identity[:2] if identity else (None, None)), stat.st_size,
                    identity[2] if identity else None, offset, fingerprint,
                    int(complete), SESSION_FACT_FORMAT_VERSION, json.dumps(metadata)))
        batch_state["bytes"] += stream.tell() - checkpoint_position[0]
        checkpoint_position[0] = stream.tell()
        if (not complete or immediate or batch_state["bytes"] >= batch_bytes
                or time.monotonic() - batch_state["started"] >= batch_seconds):
            db.commit()
            batch_state["bytes"] = 0
            batch_state["started"] = time.monotonic()
        if progress:
            progress(files_done, files_total, byte_count[0])
    with open(path, "rb") as stream:
        stream.seek(offset)
        checkpoint_at = offset + SESSION_FACT_CHUNK_BYTES
        while True:
            position = stream.tell()
            line = stream.readline(max(0, stat.st_size - position))
            byte_count[0] += len(line)
            if not line:
                break
            if not line.endswith(b"\n"):
                # A later append can make a valid JSON prefix only part of a line.
                # Defer it until the next snapshot rather than counting it twice.
                if os.fstat(stream.fileno()).st_size > stat.st_size:
                    break
                try:
                    record = json.loads(line.decode("utf-8", errors="ignore").strip())
                except (ValueError, UnicodeError):
                    break
                partial_metadata = dict(metadata)
                facts = _session_fact_extract(record, partial_metadata)
                save_session_fact_message(position, facts)
                db.execute("INSERT OR REPLACE INTO session_fact_partial VALUES (?, ?)",
                           (path, json.dumps(partial_metadata)))
                break
            offset = stream.tell()
            try:
                record = json.loads(line.decode("utf-8", errors="ignore").strip())
            except (ValueError, UnicodeError):
                record = None
            if record is not None:
                facts = _session_fact_extract(record, metadata)
                save_session_fact_message(position, facts)
            if (offset >= checkpoint_at or offset - checkpoint_position[0] + batch_state["bytes"] >= batch_bytes
                    or time.monotonic() - batch_state["started"] >= batch_seconds):
                checkpoint(False)
                checkpoint_at = offset + SESSION_FACT_CHUNK_BYTES
        final_stat = os.fstat(stream.fileno())
        checkpoint((final_stat.st_dev, final_stat.st_ino) == (stat.st_dev, stat.st_ino)
                   and final_stat.st_size >= stat.st_size)


def _merge_session_fact_file(db, path, metadata):
    days, models, modelcost, tools, files, file_set = {}, set(), {}, {}, [], set()
    cost = 0.0; turns = in_tok = out_tok = cached_tok = 0
    for message_id, day, model, usage, names, basenames in db.execute(
            "SELECT m.message_id, m.day, models.model, m.usage, m.tools, m.files FROM session_fact_messages m "
            "LEFT JOIN session_fact_models models ON models.id = m.model_id "
            "WHERE m.file_id = (SELECT id FROM session_fact_paths WHERE path = ?) ORDER BY m.position", (path,)):
        if message_id is not None:
            inserted = db.execute("INSERT OR IGNORE INTO session_fact_seen VALUES (?)", (message_id,)).rowcount
            if not inserted:
                continue
        usage = dict(zip(SESSION_FACT_USAGE_FIELDS, json.loads(usage)))
        if usage and model:
            value, ai, bo, cr = _row_cost(model, usage)
            cost += value; turns += 1; models.add(model)
            in_tok += ai; out_tok += bo; cached_tok += cr
            modelcost[model] = modelcost.get(model, 0) + value
            if day:
                days[day] = days.get(day, 0) + value
        for name in json.loads(names):
            tools[name] = tools.get(name, 0) + 1
        for filename in json.loads(basenames):
            if filename not in file_set:
                file_set.add(filename); files.append(filename)
    return {"project": (_claudecode_project_of_cwd(metadata["cwd"]) if metadata["cwd"] else None) or "claude-code",
            "day": max(days, key=days.get) if days else metadata["first_day"], "models": sorted(models),
            "cost": round(cost, 4), "turns": turns, "tools": tools, "files": files,
            "prompt": metadata["prompt"], "branch": metadata["branch"], "in_tok": in_tok, "out_tok": out_tok,
            "cached_tok": cached_tok, "model": max(modelcost, key=modelcost.get) if modelcost else ""}


class SessionFactDigests(list):
    """Session results carrying paths omitted from an incomplete scan."""

    def __init__(self):
        super().__init__()
        self.gaps = {}
        self.deleted = 0


def _read_session_digests(days=None, progress=None):
    """Hold cache ownership throughout listing, scanning and merging, or stream without it."""
    wait = float(config._cfg_get("session_facts", "lock_wait_seconds", SESSION_FACT_LOCK_WAIT_SECONDS_DEFAULT))
    deadline = time.monotonic() + max(0.0, wait)
    while True:
        with config.single_instance_lock("session_fact_cache") as owned:
            if owned:
                return _read_owned_session_digests(days, progress, True)
        if time.monotonic() >= deadline:
            config.warn_once("[spendguard] session fact cache busy; streaming without cache")
            return _read_owned_session_digests(days, progress, False)
        time.sleep(min(SESSION_FACT_LOCK_POLL_SECONDS, max(0.0, deadline - time.monotonic())))


def _read_owned_session_digests(days=None, progress=None, use_cache=True):
    """The ONE home for reading Claude Code session digests: guard the projects dir, glob every session jsonl, digest
    each (counting each message.id ONCE across resume/branch replays), and keep the sessions with real work
    (cost>0 or tools) within the `days` window. Each kept digest carries `sid` (the session file's short id).

    Returns the digest LIST, or **None** when the projects dir is MISSING/unreadable — which is NOT the same as an empty
    list (dir present, no work). AN UNREADABLE DIRECTORY IS NOT AN EMPTY ONE: glob returns [] for a path that is missing,
    renamed by a Claude Code upgrade, or unreadable — indistinguishable from "you did no work this period" — so a broken
    source would look exactly like an honest zero. The None signal (printed once, here) lets each caller answer it in its
    OWN return convention: _session_digests → [] (its callers iterate), work/story → an int status. This guard+glob was
    copy-pasted into all three and DRIFTED — one returned int 0 where the others returned [], TypeError-ing the callers."""
    if not os.path.isdir(_projects_dir()):
        print(f"no Claude Code session directory at {_projects_dir()} — nothing could be READ, which is not "
              f"the same as no work. Set SPENDGUARD_CC_DIR if your sessions live elsewhere.")
        return None
    cutoff = (datetime.date.today() - datetime.timedelta(days=int(days))).isoformat() if days else None
    out, skipped_empty, skipped_window = SessionFactDigests(), 0, 0          # dropped sessions are COUNTED, not silently discarded (I1)
    try:
        db = _session_cache_open() if use_cache else sqlite3.connect("")
        _session_fact_tables(db)
    except (OSError, sqlite3.Error) as exc:
        config.warn_once("[spendguard] session fact cache unavailable: %s" % exc)
        use_cache = False
        db = sqlite3.connect("")
        _session_fact_tables(db)
    try:
        db.execute("PRAGMA temp_store = FILE")
        db.execute("CREATE TEMP TABLE session_fact_current_paths (path TEXT PRIMARY KEY)")
        db.execute("CREATE TABLE IF NOT EXISTS session_fact_owners (root TEXT, path TEXT, PRIMARY KEY(root, path))")
        db.execute("CREATE TABLE IF NOT EXISTS session_fact_identity (path TEXT PRIMARY KEY, ctime INTEGER)")
        root = os.path.abspath(_projects_dir())
        def list_session_fact_directory(directory):
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.startswith("."):
                        continue
                    if entry.is_dir():
                        list_session_fact_directory(entry.path)
                    elif entry.name.endswith(".jsonl") and entry.is_file():
                        db.execute("INSERT OR IGNORE INTO session_fact_current_paths VALUES (?)", (entry.path,))
        try:
            list_session_fact_directory(root)
        except OSError as exc:
            print(f"Claude Code session directory could not be READ: {exc}; session total is incomplete.")
            return None
        total = db.execute("SELECT count(*) FROM session_fact_current_paths").fetchone()[0]
        db.execute("CREATE TEMP TABLE session_fact_stale_paths AS SELECT path FROM session_fact_owners WHERE root = ? "
                   "AND path NOT IN (SELECT path FROM session_fact_current_paths)", (root,))
        db.execute("DELETE FROM session_fact_owners WHERE root = ? AND path IN (SELECT path FROM session_fact_stale_paths)", (root,))
        db.execute("DELETE FROM session_fact_messages WHERE file_id IN (SELECT id FROM session_fact_paths "
                   "WHERE path IN (SELECT path FROM session_fact_stale_paths) AND path NOT IN "
                   "(SELECT path FROM session_fact_owners))")
        for table in ("session_fact_paths", "session_fact_files", "session_fact_partial", "session_fact_identity"):
            db.execute(f"DELETE FROM {table} WHERE path IN (SELECT path FROM session_fact_stale_paths) "
                       "AND path NOT IN (SELECT path FROM session_fact_owners)")
        db.execute("INSERT OR IGNORE INTO session_fact_owners SELECT ?, path FROM session_fact_current_paths", (root,))
        db.commit()
        byte_count, batch_state = [0], {}
        db.execute("CREATE TEMP TABLE session_fact_seen (message_id TEXT PRIMARY KEY)")

        deleted_paths = set()

        def omit_session_fact(path, reason):
            if isinstance(reason, FileNotFoundError):
                if path not in deleted_paths:
                    deleted_paths.add(path)
                    out.deleted += 1
            else:
                out.gaps[path] = str(reason)
            db.execute("DELETE FROM session_fact_messages WHERE file_id = (SELECT id FROM session_fact_paths WHERE path = ?)", (path,))
            for table in ("session_fact_paths", "session_fact_files", "session_fact_partial", "session_fact_identity", "session_fact_owners"):
                db.execute(f"DELETE FROM {table} WHERE path = ?", (path,))

        def scan_listed_session_fact(path, stat, previous, callback, index):
            for attempt in range(SESSION_FACT_STABILITY_ATTEMPTS):
                cache_identity = _session_sqlite_identity(stat)
                if cache_identity is not None:
                    db.execute("INSERT OR REPLACE INTO session_fact_identity VALUES (?, ?)", (path, cache_identity[3]))
                else:
                    db.execute("DELETE FROM session_fact_identity WHERE path = ?", (path,))
                _scan_session_fact_file(db, path, stat, previous, callback, index, total, byte_count, batch_state)
                row = db.execute("SELECT complete FROM session_fact_files WHERE path = ?", (path,)).fetchone()
                current = os.stat(path)
                if (row and row[0] and (current.st_dev, current.st_ino) == (stat.st_dev, stat.st_ino)
                        and current.st_size >= stat.st_size):
                    return True
                stat, previous = current, None
            omit_session_fact(path, "transcript repeatedly replaced or truncated")
            return False

        def merge_listed_session_fact(path):
            nonlocal skipped_empty, skipped_window
            try:
                merge_stat = os.stat(path)
                row = db.execute("SELECT coalesce(p.metadata, f.metadata) FROM session_fact_files f LEFT JOIN "
                                 "session_fact_partial p ON p.path = f.path WHERE f.path = ? AND f.complete = 1", (path,)).fetchone()
                if not row:
                    config.warn_once("[spendguard] session fact row missing or incomplete; reading %s" % path)
                    if not scan_listed_session_fact(path, os.stat(path), None, None, 0):
                        return
                    row = db.execute("SELECT coalesce(p.metadata, f.metadata) FROM session_fact_files f LEFT JOIN "
                                     "session_fact_partial p ON p.path = f.path WHERE f.path = ? AND f.complete = 1", (path,)).fetchone()
                d = _merge_session_fact_file(db, path, json.loads(row[0]))
            except OSError as exc:
                omit_session_fact(path, exc)
                return
            if not use_cache or _session_sqlite_identity(merge_stat) is None:
                db.execute("DELETE FROM session_fact_messages WHERE file_id = (SELECT id FROM session_fact_paths WHERE path = ?)", (path,))
                for table in ("session_fact_paths", "session_fact_files", "session_fact_partial", "session_fact_identity", "session_fact_owners"):
                    db.execute(f"DELETE FROM {table} WHERE path = ?", (path,))
            if d["cost"] <= 0 and not d["tools"]:
                skipped_empty += 1
            elif cutoff and d["day"] and d["day"] < cutoff:
                skipped_window += 1
            else:
                d["sid"] = os.path.basename(path)[:48]
                out.append(d)

        for index, (path,) in enumerate(db.execute("SELECT path FROM session_fact_current_paths ORDER BY path")):
            try:
                stat = os.stat(path)
                previous = db.execute("SELECT device, inode, size, mtime, offset, fingerprint, version, metadata, complete "
                                      "FROM session_fact_files WHERE path = ?", (path,)).fetchone()
                identity = db.execute("SELECT ctime FROM session_fact_identity WHERE path = ?", (path,)).fetchone()
                if not identity or identity[0] != stat.st_ctime_ns:
                    previous = None
                cache_identity = _session_sqlite_identity(stat)
                if not (cache_identity is not None and previous and previous[:4] == (*cache_identity[:2], stat.st_size, cache_identity[2])
                        and previous[6] == SESSION_FACT_FORMAT_VERSION and previous[8]):
                    if not scan_listed_session_fact(path, stat, previous, progress, index):
                        continue
                if progress:
                    progress(index + 1, total, byte_count[0])
                if not use_cache:
                    merge_listed_session_fact(path)
            except OSError as exc:
                omit_session_fact(path, exc)
        db.commit()
        if use_cache:
            for path, in db.execute("SELECT path FROM session_fact_current_paths ORDER BY path"):
                if path not in out.gaps and path not in deleted_paths:
                    merge_listed_session_fact(path)
            db.commit()
        if out.deleted:
            print(f"Claude Code session transcripts deleted during scan: {out.deleted}")
        if out.gaps:
            import sys
            print(f"Claude Code session total is incomplete: {len(out.gaps)} transcript gap(s):")
            for path, reason in out.gaps.items():
                print(f"  {path}: {reason}")
                print(f"file={path!r} transcript_read_failure count=1", file=sys.stderr)
    finally:
        db.close()
    if (skipped_empty or skipped_window) and os.environ.get("SPENDGUARD_CC_DEBUG"):
        import sys as _sys
        print(f"[claudecode] _read_session_digests: kept {len(out)}, skipped {skipped_empty} empty + "
              f"{skipped_window} out-of-window session(s)", file=_sys.stderr)
    return out


def _session_digests(days=None):
    """Per-SESSION digests (the cwd is an umbrella, so each session is classified on its own content). Returns [] on a
    missing/unreadable projects dir — every caller iterates this (show/classify/day_totals), so a None/int would raise."""
    return _read_session_digests(days) or []          # None (missing dir) OR [] (no work) → [] for the iterating callers


def classify(run=False, days=None, recls=False):
    """Classify Claude Code sessions into org→team×project via the SHARED classifier + taxonomy (NOT the cwd repo
    name — that's an umbrella). Caged, estimate-first. Stored per session in state.cls; reused by day_totals/sync."""
    from ... import attribution
    st = config.load_state("claudecode", {"sessions": {}, "ledger": {}})
    cls = st.setdefault("cls", {})
    # Re-classify a session if it's unclassified OR its cached confidence is 0/missing. A 0 means it was never given a
    # real confidence (stale cache from before confidence-capture, or a genuinely low-confidence read) → the
    # convergence loop re-does it, so CC attributions never silently sit at confidence 0 (the chat path always has one).
    todo = [d for d in _session_digests(days) if d.get("prompt")
            and (recls or not (cls.get(d["sid"]) or {}).get("confidence"))]
    if not todo:
        print("claude-code: nothing to classify (run `claude-code show` to mine first; --reclassify to redo).")
        return 0
    taxo, _ = attribution.taxonomy()
    items = [{"id": d["sid"], "text": f"[{d['project']}] {d['prompt']}"} for d in todo]
    res = attribution.classify_items(items, taxo, run)
    if not run:
        return 0
    cls.update(res)
    _save_claudecode_state(st)
    print(f"claude-code: classified {len(res)}/{len(todo)} sessions into org→team×project.")
    return 0


def day_totals(member_ref, org_label=None):
    """Per-(team, project, model, day) CC rows → server (channel=claude-code, billed=false). Each session maps to its
    CLASSIFIED org→team×project (state.cls); `team` rides along for org→team scope attribution. org_label keeps only
    sessions whose classified org matches (or are unclassified) — for org-routed push."""
    from .session_spend_day_aggregation import aggregate_session_spend_days

    st = config.load_state("claudecode", {"sessions": {}, "ledger": {}})
    return aggregate_session_spend_days((d for d in _session_digests() if not (d["cost"] <= 0)), st.get("cls", {}), member_ref, org_label,
                                        "anthropic", "claude-code")


def sync(dry=False):
    """Push Claude Code spend (channel=claude-code) → the server. Honors visibility + contributor; ORG-ROUTED by the
    session's classified org (only rows whose org matches THIS connection — or are unclassified — push here)."""
    from ...egress import saas_accessors
    c = saas_accessors.resolve_saas_connection()
    if c.get("visibility", "private") == "private":
        return {"skipped": "visibility=private"}
    cok, cwhy = saas_accessors.resolve_contributor_ok()
    if not cok:
        return {"skipped": cwhy}
    rows = day_totals(saas_accessors.resolve_contributor(), org_label=c.get("org"))
    for r in rows:
        r["uid"] = saas_accessors.resolve__row_uid(r)
    if dry:
        return {"day_totals": rows}
    if not rows:
        return {"skipped": "no Claude Code spend for this connection's org"}
    try:
        # day_totals() is the COMPLETE per-session est-value set → declare a replace so the server prunes this
        # contributor's orphaned claude-code rows (re-classification / dedup re-bucketing) instead of stacking them.
        return saas_accessors.resolve__request("POST", "/v1/ledger", {"visibility": c.get("visibility"), "day_totals": rows,
                                                    "replace": [{"channel": "claude-code", "billed": False}]})
    except RuntimeError as e:
        if " 404" in str(e) or " 405" in str(e):
            return {"skipped": "server has no /v1/ledger endpoint yet"}
        raise


def _iso_period(day, by):
    """Kept as a one-line alias so this module's callers read locally, but the PERIOD RULE lives in exactly
    one place. chat and claudecode each had this identical wrapper, and before that each had its own real
    implementation — one of which was missing 'ytd'."""
    from ... import attribution
    return attribution.iso_period(day, by)


def _digest(path, seen=None, ask_verdicts=None):
    """Full per-session digest = a WORK ROW: project, primary day, models, value$, turns, tools, files, and the
    first user prompt (what was ASKED — the 'what the spend was for'). Re-reads the whole session (on-demand).
    Pass a shared `seen` set across sessions to count each assistant message.id ONCE — resume/branch/compaction
    replays earlier messages into new transcript files, so without it the est-value/work double-counts (~2.4x)."""
    proj = None; days = {}; models = set(); cost = 0.0; turns = 0; tools = {}; files = []; prompt = ""; branch = ""
    in_tok = out_tok = cached_tok = 0; modelcost = {}
    recs = _scan_new_lines(path, 0)
    first_day = None
    file_names = set()
    for r in recs:
        if first_day is None:
            first_day = (r.get("timestamp") or "")[:10]
        if proj is None and r.get("cwd"):
            proj = _claudecode_project_of_cwd(r.get("cwd"))
        if not branch and r.get("gitBranch"):
            branch = r.get("gitBranch")
        day = (r.get("timestamp") or "")[:10]
        msg = r.get("message") or {}
        if not prompt and (r.get("type") == "user" or msg.get("role") == "user"):
            c = msg.get("content")
            t = c if isinstance(c, str) else (" ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text") if isinstance(c, list) else "")
            t = (t or "").strip().replace("\n", " ")
            # THE SAME THREE SUBSTRINGS LIVED HERE AND IN conv._is_user_ask, deciding the same thing — "is
            # this a real human ask?" — mechanically, in two places. This is the session's prompt: the answer
            # becomes "what the spend was for" in every work-done row and story. Now one decider, in conv.
            if conv._is_user_ask(r, t, ask_verdicts):
                prompt = t[:200]
        mid = msg.get("id")
        if mid is not None and seen is not None:           # count each API response ONCE across replayed files
            if mid in seen:
                continue
            seen.add(mid)
        u = msg.get("usage") or {}; model = msg.get("model")
        if u and model:
            cu, ai, bo, cr = _row_cost(model, u); cost += cu; turns += 1; models.add(model)
            in_tok += ai; out_tok += bo; cached_tok += cr; modelcost[model] = modelcost.get(model, 0) + cu
            if day:
                days[day] = days.get(day, 0) + cu
        c = msg.get("content")
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tools[b.get("name", "?")] = tools.get(b.get("name", "?"), 0) + 1
                    inp = b.get("input") or {}
                    for fk in _TOOL_FILE_KEYS:
                        if inp.get(fk):
                            name = os.path.basename(str(inp[fk]))
                            if name not in file_names:
                                file_names.add(name)
                                files.append(name)
    primary = max(days, key=days.get) if days else (first_day or "")
    dominant = max(modelcost, key=modelcost.get) if modelcost else (sorted(models)[0] if models else "")
    return {"project": proj or "claude-code", "day": primary, "models": sorted(models), "cost": round(cost, 4),
            "turns": turns, "tools": tools, "files": files, "prompt": prompt, "branch": branch,
            "in_tok": in_tok, "out_tok": out_tok, "cached_tok": cached_tok, "model": dominant}


def show_claudecode_work(by="week", days=None):
    """Conversation-derived WORK DONE — per-session rows (what was asked + cost) bucketed by day/week/month/quarter."""
    digs = _read_session_digests(days)                     # ONE home for the guard + glob (see _read_session_digests)
    if digs is None:                                       # projects dir missing/unreadable (named there) → int status
        return 0
    buckets = {}
    for d in digs:
        p = _iso_period(d["day"], by)
        b = buckets.setdefault(p, {"value": 0.0, "sessions": 0, "rows": []})
        b["value"] += d["cost"]; b["sessions"] += 1; b["rows"].append(d)
    print(f"WORK DONE — by {by}{' · last %sd' % days if days else ''} · from Claude Code conversations (value = usage $)\n")
    for p in sorted(buckets, reverse=True):
        b = buckets[p]
        print(f"  ▸ {p}  —  ${b['value']:.2f} value · {b['sessions']} sessions")
        for d in sorted(b["rows"], key=lambda x: -x["cost"])[:8]:
            tl = " · ".join(f"{k}×{v}" for k, v in sorted(d["tools"].items(), key=lambda x: -x[1])[:3])
            print(f"     {('$%.2f' % d['cost']):>8}  {d['project'][:13]:<14} {(d['prompt'] or '(no prompt captured)')[:66]}")
            if tl:
                print(f"     {'':>8}  {'':<14} └ {tl} · {len(d['files'])} files")
        print()
    print("  ↑ per-session ROWS (what was asked + $). NEXT: a caged LLM 'story' synthesis per period + push to the dashboard.")
    return 0


def _toklen(s):
    try:
        import tiktoken
        return len(tiktoken.get_encoding("o200k_base").encode(s))
    except Exception:
        return max(1, len(s) // 4)


_STORY_SYS = (
    "You turn a developer's AI-assisted work SESSIONS into a WORK LOG. Each session line is: [project] what was "
    "asked | tools used | files. Output STRICT JSON only (no prose outside it):\n"
    '{"story": "<3-5 sentence first-person-plural narrative of what got DONE this period — concrete, no fluff, '
    'no activity counts>",\n'
    ' "insights": [{"type": "finding|decision|gotcha|next", "project": "<proj>", "text": "<a WORK/domain insight: '
    'something LEARNED, a DECISION made, a GOTCHA discovered, or a NEXT step — about the work itself, NOT about '
    'how to use LLMs/cost better>"}]}\n'
    "Give 3-8 insights, substance over activity (what we now KNOW). These are the org's private knowledge.")


def story(by="week", days=7, run=False):
    """Caged synth over the period's work rows → a narrative STORY + private WORK INSIGHTS (findings/decisions/
    gotchas/next — distinct from cost/LLM-usage learnings). Estimate-first; the LLM call is caged under caps.meta."""
    from ... import config, pricing, ui
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    digs = _read_session_digests(days)                     # ONE home for the guard + glob (see _read_session_digests)
    if digs is None:                                       # projects dir missing/unreadable (named there)
        return 0
    if not digs:
        print("no sessions in range — nothing to synthesize."); return 0
    lines = []
    for d in sorted(digs, key=lambda x: -x["cost"])[:40]:
        tl = ",".join(f"{k}×{v}" for k, v in sorted(d["tools"].items(), key=lambda x: -x[1])[:4])
        lines.append(f"- [{d['project']}] {(d['prompt'] or '(no prompt)')[:160]} | tools: {tl} | {len(d['files'])} files")
    prompt = f"Sessions ({len(digs)}, last {days}d):\n" + "\n".join(lines)
    model = config.advisor_model()
    OUT = 1500
    est = pricing.realtime_cost(model, _toklen(_STORY_SYS + prompt), OUT)
    print(f"work story + insights — {model} (caged under caps.meta ${config.meta_cap():.2f}/day)")
    print(f"  ESTIMATE (zero paid calls): {len(digs)} sessions · in~{_toklen(_STORY_SYS + prompt):,} out≤{OUT} -> ~${est:.4f}")
    if not run:
        ui.estimate_only(action="synthesize the work story + private insights", cost=est)
        return 0
    with _call_corpus_accessors.resolve_calls_context(intent="spendguard:worklog"):     # caged → meta budget, excluded from the workload corpus
        r = _execution_accessors.resolve_call(model, prompt, max_tokens=OUT, system=_STORY_SYS)
    if r.get("error"):
        print("  error:", r["error"]); return 1
    from .chat import _parse_story                         # tolerant parse (recovers story + insights if truncated)
    data = _parse_story(r.get("text", ""))
    print("\n=== WORK STORY ===\n" + (data.get("story") or r.get("text", "")[:800]))
    print("\n=== WORK INSIGHTS (private — your IP, never pooled) ===")
    for ins in (data.get("insights") or []):
        print(f"  [{ins.get('type', '?'):<8}] ({ins.get('project', '?')}) {ins.get('text', '')}")
    # `or 0`, not `.get(..., 0)`: the default only applies when the KEY IS ABSENT. _execution_accessors.resolve_call returns
    # cost=None for a model with no price, which reaches :.4f and raises — after the call was paid for.
    print(f"\n  (caged cost ${(r.get('cost') or 0):.4f}; intent spendguard:worklog)")
    return 0


def main(argv=None):
    argv = argv or []
    if registered_cli_option_token('claude-code/--rebuild') in argv:                        # re-bucket: clear the accumulator + watermarks, re-mine at repo level
        st = config.load_state("claudecode", {"sessions": {}, "ledger": {}}); st["ledger"] = {}; st["sessions"] = {}; st["counted_ids"] = {}; _save_claudecode_state(st)
        print("claude-code: state reset — re-mining all transcripts with repo-level buckets + per-message-id dedup")
        argv = [a for a in argv if a != registered_cli_option_token('claude-code/--rebuild')]
    sub = argv[0] if argv else "show"
    if sub == "sync":
        print("claude-code sync:", sync(dry=registered_cli_option_token('claude-code/--dry') in argv))
        return 0
    days = None
    if registered_cli_option_token('claude-code/--days') in argv:
        try:
            days = int(argv[argv.index(registered_cli_option_token('claude-code/--days')) + 1])
        except (ValueError, IndexError):
            pass
    by = "week"
    if registered_cli_option_token('claude-code/--by') in argv:
        try:
            by = argv[argv.index(registered_cli_option_token('claude-code/--by')) + 1]
        except IndexError:
            pass
    limit = None
    if registered_cli_option_token('claude-code/--limit') in argv:
        try:
            limit = int(argv[argv.index(registered_cli_option_token('claude-code/--limit')) + 1])
        except (ValueError, IndexError):
            pass
    if sub == "ingest":                                 # per-turn rows → local spend_events ledger (queryable, idempotent)
        return ingest_events(days=days, limit=limit, reset=registered_cli_option_token('claude-code/--reset') in argv, dry=registered_cli_option_token('claude-code/--dry') in argv)
    if sub in ("overflow", "billing-state", "billing"):  # CALCULATE billing_state from observable overage signals
        return reconcile_billing_state(dry=registered_cli_option_token('claude-code/--dry') in argv)
    if sub == "context":                                # compaction view: sustained-large-context conversations + $/turn
        conv_id = argv[argv.index(registered_cli_option_token('claude-code/--conv')) + 1] if registered_cli_option_token('claude-code/--conv') in argv and argv.index(registered_cli_option_token('claude-code/--conv')) + 1 < len(argv) else None
        return context_cmd(conv_id=conv_id, top=limit or 10)
    if sub in ("conversations", "convs"):               # unified per-conversation view, labeled by human sidebar title
        return conversations_cmd(top=limit or 15)
    if sub == "invoices":                               # ingest the REAL Anthropic charges (by-card CSV) as ground truth
        csvp = argv[argv.index(registered_cli_option_token('claude-code/--csv')) + 1] if registered_cli_option_token('claude-code/--csv') in argv and argv.index(registered_cli_option_token('claude-code/--csv')) + 1 < len(argv) else None
        ingest_invoices(csv_path=csvp, dry=registered_cli_option_token('claude-code/--dry') in argv)
        return 0
    if sub == "attribute":                              # reconcile real invoice overage → conversations
        attribute_overage(top=limit or 12)
        return 0
    if sub in ("overage", "overage-tally"):             # factual per-provider overage tally (invoice + un-invoiced est)
        return overage_tally_cmd()
    if sub == "compact":                                # /compact helper: static snippet, or --tailor = agentic advisor
        from . import compaction
        if registered_cli_option_token('claude-code/--tailor') in argv:
            tp = (argv[argv.index(registered_cli_option_token('claude-code/--transcript')) + 1]
                  if registered_cli_option_token('claude-code/--transcript') in argv and argv.index(registered_cli_option_token('claude-code/--transcript')) + 1 < len(argv) else None)
            if not tp:                                  # default to the CURRENT (newest) session transcript
                fs = sorted(glob.glob(os.path.join(_projects_dir(), "**", "*.jsonl"), recursive=True),
                            key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
                tp = fs[0] if fs else None
            if not tp:
                print("compact --tailor: no transcript found (pass --transcript PATH).")
            else:
                compaction.agentic_advise(tp, run=registered_cli_option_token('claude-code/--run') in argv)
        else:
            print(compaction.compact_snippet())
        return 0
    if sub == "classify":                               # classify sessions into org→team×project (caged, est-first)
        return classify(run=registered_cli_option_token('claude-code/--run') in argv, days=days, recls=registered_cli_option_token('claude-code/--reclassify') in argv)
    if sub == "work":                                   # conversation-derived work rows, bucketed by period
        return show_claudecode_work(by=by, days=days)
    if sub == "story":                                  # caged narrative + private work-insights (estimate-first)
        return story(by=by, days=days or 7, run=registered_cli_option_token('claude-code/--run') in argv)
    return show_claudecode_report(days=days)


from . import spend_capture_accessors
spend_capture_accessors.set__toklen_resolver(_toklen)
