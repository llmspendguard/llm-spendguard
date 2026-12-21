"""call_io — the real prompt+output corpus that makes QUALITY (cost-per-GOOD-result) computable.

The ledger says what a batch COST; it can't say whether the output was any GOOD — and a cheap call that
fails quality is 100% wasted money. So we recover the actual prompts+outputs and judge a sample.

Sources (all ZERO token cost):
  - OpenAI batches: input_file + output_file are downloadable while they exist → full prompt+output.
  - Anthropic batches: results downloadable within a 29-day window; inputs from the local request .jsonl.
  - (conversation/script mining feeds more — see conv.py.)

Storage is BOUNDED: we keep at most `cap` samples per (intent, model) — enough to estimate good% with a
confidence interval, not every request. Shares the spendguard db. Quality is written back by the caged
judge (advisor.reconstruct_advisor_history). RLock — reentrant.
"""

from spendguard.store.call_corpus.content_compression import read_compressed_record_io_sample, read_compressed_unjudged, read_compressed_linked_sample

from ...capability_cli_parsing import add_registered_cli_argument
import json, threading, datetime
import logging
import traceback
from ... import config
from ...ledger_fork_locks import new_fork_reset_ledger_state
from spendguard.store.money_ledger.ledger_write_decorators import best_effort_ledger_function, serialize_ledger_function
from .content_compression import compress_retained_text, decompress_retained_text
from . import call_corpus_accessors as _call_corpus_accessors
from spendguard.store.money_ledger import (ensure_ledger_utc_ms_column,
    LEDGER_TIMESTAMP_UTC_MS_COLUMN, CALL_IO_TIMESTAMP_UTC_MS_INDEX)

_lock = new_fork_reset_ledger_state(globals(), "_lock", threading.RLock)
_callio_logger = logging.getLogger(__name__)
BATCH_RECOVERY_DIRECTORY_PREFIX = "spendguard-batch-recovery-"
BATCH_RECOVERY_INDEX_FILENAME = "requests.sqlite"
# Chars kept per prompt / per output. 800 is enough for the caged JUDGE to rate an answer, and that is what
# this cap was sized for. It is NOT enough to REPLAY a call: a prompt cut at 800 chars is a different task, so
# a replay built on truncated rows measures something other than the work it claims to. Callers that need
# fidelity raise it (`callio.snip_chars` in config) and re-run fetch_history — the provider input/output files
# are still downloadable, so a full-fidelity refill costs no tokens.
_IO_SNIP_DEFAULT = 800
_LINKED_SAMPLE_BODY_PREVIEW = 80
_LINKED_SAMPLE_CONTEXT_PREVIEW = 90
CALL_IO_LEGACY_TRUNCATED_PENDING = 1
CALL_IO_LEGACY_SHAPE_PENDING = 2


def snip_chars():
    try:
        return max(1, int(config._cfg_get("callio", "snip_chars", _IO_SNIP_DEFAULT)))
    except Exception:
        return _IO_SNIP_DEFAULT


IO_SNIP = snip_chars()
DEFAULT_CAP = 50         # samples per (intent, model)
_LIVE_SNIP_DEFAULT = 100000    # LIVE capture keeps far more than the 800-char judge snip: a workload prompt must stay
#                                REPLAYABLE (bakeoff/titration re-run it), so capture it whole up to this bound.


def live_snip_chars():
    """Per-body char cap for LIVE (realtime/lane) capture — replay fidelity, not the judge's 800. Never below
    snip_chars(). Config override: callio.live_snip_chars."""
    try:
        return max(snip_chars(), int(config._cfg_get("callio", "live_snip_chars", _LIVE_SNIP_DEFAULT)))
    except Exception:
        return _LIVE_SNIP_DEFAULT


def capture_live_on():
    """Is capture-as-you-go ENABLED? OFF by default — full-fidelity live bodies are privacy-sensitive, so building the
    replay corpus from live traffic is a DELIBERATE opt-in. Enabled by env SPENDGUARD_CAPTURE_LIVE, else config
    `callio.capture_live` (canonical) OR `callio.store_prompts` (an accepted SYNONYM). The synonym exists because
    `store_prompts` is the name a user reaches for to mean 'store the call_io prompts', and set under [callio] it was
    previously read by NOTHING (the real key was callio.capture_live, and calls.store_prompts is a DIFFERENT corpus) —
    a silent trap that left realtime intents unseedable despite an explicit opt-in. Honor both; register both in
    config_schema so the toggle is discoverable.
    When on, a workload call's prompt+output is recorded so bakeoff/effort-titrate/advise have real tasks WITHOUT a
    batch to fetch — the path that unblocks measuring realtime/lane-only intents."""
    import os as _os
    v = _os.getenv("SPENDGUARD_CAPTURE_LIVE")
    if v is not None and v.strip() != "":
        return v.strip().lower() in ("1", "true", "yes", "on")

    def _cfg_truthy(x):
        return str(x).strip().lower() in ("1", "true", "yes", "on")
    try:
        return (_cfg_truthy(config._cfg_get("callio", "capture_live", "off"))
                or _cfg_truthy(config._cfg_get("callio", "store_prompts", "off")))
    except Exception:
        return False


def _ensure_callio_schema(c):
    """Create the call_io table, its additive columns, and indexes.
    Idempotent; run once per pooled connection by config.pooled_ledger_conn."""
    new_table = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='call_io'").fetchone() is None
    c.execute("""CREATE TABLE IF NOT EXISTS call_io(
        id TEXT PRIMARY KEY, ts TEXT, intent TEXT, provider TEXT, model TEXT,
        batch TEXT, custom_id TEXT, prompt TEXT, output TEXT,
        in_tok INTEGER, out_tok INTEGER,
        quality TEXT, quality_src TEXT, quality_conf REAL, source TEXT,
        conv_id TEXT DEFAULT '', context TEXT DEFAULT '')""")
    ensure_ledger_utc_ms_column(c, "call_io", "ts", LEDGER_TIMESTAMP_UTC_MS_COLUMN, CALL_IO_TIMESTAMP_UTC_MS_INDEX)
    cols = [r[1] for r in c.execute("PRAGMA table_info(call_io)").fetchall()]
    if "conv_id" not in cols:                  # link a recovered call back to its conversation
        c.execute("ALTER TABLE call_io ADD COLUMN conv_id TEXT DEFAULT ''")
    if "context" not in cols:                  # the pre/post chat context (why / outcome)
        c.execute("ALTER TABLE call_io ADD COLUMN context TEXT DEFAULT ''")
    # THE REQUEST SHAPE. A prompt alone does not describe a call. The same prompt under a forced
    # JSON schema answers in 4 tokens and under no schema writes prose: measured on a replay of
    # these very rows, the constrained intents came back 10-32x larger while the free-text ones
    # landed within 10-31%. Without these fields a "replay" is a different call wearing the same
    # name, and its predicted-vs-actual is a fabricated finding.
    for col in ("system", "req_schema"):
        if col not in cols:
            c.execute(f"ALTER TABLE call_io ADD COLUMN {col} TEXT DEFAULT ''")
    if "req_max_tokens" not in cols:
        c.execute("ALTER TABLE call_io ADD COLUMN req_max_tokens INTEGER DEFAULT 0")
    pending = 0
    if "truncated" not in cols:
        # Until the bounded background pass checks the decoded body, fail closed for replay.
        c.execute("ALTER TABLE call_io ADD COLUMN truncated INTEGER DEFAULT 1")
        pending |= CALL_IO_LEGACY_TRUNCATED_PENDING
    if "effort" not in cols:
        c.execute("ALTER TABLE call_io ADD COLUMN effort TEXT")
    if "shape_complete" not in cols:
        c.execute("ALTER TABLE call_io ADD COLUMN shape_complete INTEGER DEFAULT 0")
        pending |= CALL_IO_LEGACY_SHAPE_PENDING
    if "legacy_flags_pending" not in cols:
        c.execute(f"ALTER TABLE call_io ADD COLUMN legacy_flags_pending INTEGER DEFAULT {pending}")
    for name, column_type in (("prompt_item_id", "TEXT"), ("prompt_length", "INTEGER"),
                              ("output_length", "INTEGER"), ("req_schema_empty", "INTEGER"),
                              ("system_empty", "INTEGER")):
        if name not in cols:
            c.execute(f"ALTER TABLE call_io ADD COLUMN {name} {column_type}")
    c.execute("CREATE INDEX IF NOT EXISTS idx_io_im ON call_io(intent, model)")
    if new_table:
        c.execute("CREATE INDEX IF NOT EXISTS idx_io_ts ON call_io(ts)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_io_intent_item ON call_io(intent, prompt_item_id)")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_io_key ON call_io(batch, custom_id)")
    c.commit()


def _callio_db():
    """The call_io table, on the shared pooled ledger connection (config.pooled_ledger_conn, keyed 'callio') —
    reused, tuned, fork-safe. `_lock` still serializes the module's read-modify-write sites."""
    return config.pooled_ledger_conn("callio", _ensure_callio_schema)


def _uid():
    return config.uid()          # one implementation; learn.py carried a byte-identical copy


def count_rows(intent, model):
    with config.ledger_op('callio', _ensure_callio_schema) as ledger_read_handle:
        return ledger_read_handle.execute("SELECT COUNT(*) FROM call_io WHERE intent IS ? AND model=?",
                             (intent, model)).fetchone()[0]


def counts():
    with config.ledger_op('callio', _ensure_callio_schema) as ledger_read_handle:
        return ledger_read_handle.execute("SELECT COALESCE(intent,'(none)'), model, COUNT(*), "
                             "SUM(quality IS NOT NULL) FROM call_io GROUP BY intent, model "
                             "ORDER BY COUNT(*) DESC").fetchall()


@serialize_ledger_function
def record_io_sample(intent, provider, model, batch, custom_id, prompt, output, in_tok=None, out_tok=None, source="batch_io",
           system=None, req_schema=None, req_max_tokens=0, cap_chars=None, finish_reason=None, effort=None):
    """Insert one sample (idempotent on batch+custom_id). Returns id or None if duplicate.

    ``cap_chars`` remains an accepted compatibility parameter, but retained evidence is stored whole. Live capture
    performs its containment check before calling this function; persisted prompt/output bodies are never sliced."""
    cid = _uid()
    ts = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    # The replay guard keys on PROMPT truncation ONLY: bakeoff/titration REPLAY the prompt, so a cut prompt is a
    # different task and must be excluded — but a full prompt with a cut OUTPUT stays perfectly replayable (the output
    # is regenerated). Conflating the two would wrongly exclude a usable prompt. The warning still fires on either cut.
    _trunc = 0
    import spendguard.manage.admission.admission_accessors as bulkgate
    _reply_truncated = bulkgate.resolve_is_truncated(finish_reason)
    schema_text = req_schema if isinstance(req_schema, str) else json.dumps(req_schema) if req_schema else ""
    from spendguard.analyze.measurement import item_id
    try:
        with _lock:
            cur = _callio_db().execute(
                "INSERT OR IGNORE INTO call_io (id,ts,intent,provider,model,batch,custom_id,prompt,output,"
                "in_tok,out_tok,source,system,req_schema,req_max_tokens,truncated,quality,quality_src,quality_conf,effort,shape_complete,"
                "prompt_item_id,prompt_length,output_length,req_schema_empty,system_empty,legacy_flags_pending) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cid, ts, intent, provider, model, batch, str(custom_id),
                 compress_retained_text(prompt or ""), compress_retained_text(output or ""),
                 None if in_tok is None else int(in_tok), None if out_tok is None else int(out_tok), source,
                 compress_retained_text(system or ""),
                 compress_retained_text(schema_text),
                 int(req_max_tokens or 0), _trunc,
                 ("bad" if _reply_truncated else None), ("truncation" if _reply_truncated else None),
                 (1.0 if _reply_truncated else None), effort, 1,
                 item_id(prompt) if prompt else None, len(prompt or ""), len(output or ""),
                 int(schema_text in ("", '""')), int(not system), 0))
            inserted = cur.rowcount == 1        # 0 → the (batch, custom_id) row already existed (IGNORE) = DUPLICATE
            # INSERT OR IGNORE alone makes a refill a NO-OP: a row captured under a smaller snip cap keeps its
            # truncated prompt forever, and `added: 0` reads as "nothing new to get" rather than "the fidelity
            # you asked for was silently discarded". So when the row exists, GROW it — never shrink. A longer
            # capture is strictly more of the same call; a shorter one would destroy fidelity we already paid
            # (in retention window, not tokens) to obtain.
            # EACH COLUMN GROWS ON ITS OWN. One shared WHERE with an OR set BOTH columns whenever EITHER
            # was longer, so a fetch carrying a longer prompt and a shorter output overwrote the stored
            # output with the shorter one. That is the exact truncation this grow-only rule exists to
            # prevent, performed by the rule itself. CASE per column keeps them independent.
            (existing_prompt, existing_output, existing_truncated, existing_system, existing_schema) = read_compressed_record_io_sample(_callio_db(), (batch, str(custom_id))).fetchone()
            existing_prompt, existing_output, existing_system, existing_schema = map(
                decompress_retained_text, (existing_prompt, existing_output, existing_system, existing_schema))
            prompt_grows = len(prompt or "") > len(existing_prompt or "")
            output_grows = len(output or "") > len(existing_output or "")
            if prompt_grows or output_grows:
                _callio_db().execute(
                    "UPDATE call_io SET prompt=?,output=?,truncated=?,prompt_item_id=?,prompt_length=?,output_length=?, "
                    "legacy_flags_pending=legacy_flags_pending & ? WHERE batch=? AND custom_id=?",
                    (compress_retained_text(prompt or "") if prompt_grows else compress_retained_text(existing_prompt or ""),
                     compress_retained_text(output or "") if output_grows else compress_retained_text(existing_output or ""),
                     _trunc if prompt_grows else existing_truncated,
                     item_id(prompt if prompt_grows else existing_prompt) if (prompt if prompt_grows else existing_prompt) else None,
                     len((prompt if prompt_grows else existing_prompt) or ""),
                     len((output if output_grows else existing_output) or ""),
                     ~CALL_IO_LEGACY_TRUNCATED_PENDING if prompt_grows else -1, batch, str(custom_id)))
            # Shape is executable replay evidence, never display text: keep it WHOLE, independent
            # of the prompt/output storage cap. A source refill repairs legacy incomplete shape.
            _callio_db().execute(
                "UPDATE call_io SET system=?, req_schema=?, system_empty=?, req_schema_empty=?, "
                "req_max_tokens=CASE WHEN COALESCE(req_max_tokens,0)=0 THEN ? ELSE req_max_tokens END, "
                "effort=COALESCE(effort,?) WHERE batch=? AND custom_id=?",
                (compress_retained_text(existing_system or system or ""),
                 compress_retained_text(existing_schema or schema_text),
                 int(not (existing_system or system)), int((existing_schema or schema_text) in ("", '""')),
                 int(req_max_tokens or 0), effort, batch, str(custom_id)))
            _callio_db().commit()
        # Honor the docstring ('Returns id or None if duplicate'): a duplicate still GROWS the row above (a
        # refill's fidelity is kept), but returning the fresh cid made callers count it as a NEW sample and
        # inflate `added` / mis-trigger the added>=sample_n early stop. Return None when nothing was inserted.
        return cid if inserted else None
    except Exception as exc:
        _callio_logger.exception("call_io sample persistence failed for batch=%r custom_id=%r", batch, custom_id)
        config.rollback_ledger_conn("callio")
        raise RuntimeError("call_io sample persistence gap for batch=%r custom_id=%r: %r\n%s" %
                           (batch, custom_id, exc, traceback.format_exc())) from exc


def capture_live(intent, provider, model, prompt, output, in_tok=0, out_tok=0,
                 system=None, req_schema=None, req_max_tokens=0, finish_reason=None, effort=None):
    """Capture ONE realtime/lane WORKLOAD call into the call_io replay corpus so bakeoff / effort-titrate / advise
    good% have REAL tasks to sample WITHOUT a batch to fetch. THIS is the path that unblocks measuring realtime/lane-
    only intents: an estate whose work never became an OpenAI/Anthropic batch leaves no provider file for fetch-io to
    recover, so its bodies were previously uncapturable. Bounded and safe, and LOUD where it stops:
      · OPT-IN — a no-op unless capture_live_on() (default off; full bodies are privacy-sensitive).
      · WORKLOAD only — spendguard:* meta intents and untagged '(none)' calls are skipped (the corpus is the user's
        real work, not our own probes).
      · BOUND BY CONTAINMENT, NOT A CUT (the evidence-truncation doctrine): a prompt too large to keep WHOLE is
        SKIPPED and NAMED (warn-once), never stored as a partial the replay judge would read as the whole task.
      · CORPUS CAP is announced — reaching DEFAULT_CAP samples for an (intent, model) pauses capture with a one-time
        warning (never a silent stop), so a full corpus is visible, not invisible.
      · A capture FAILURE is announced (warn-once) and swallowed — capture is best-effort and must never break the
        caller's already-completed call.
      · IDEMPOTENT — keyed by a prompt hash under a synthetic 'live' batch, so the same task captured twice is one row.
    Returns the row id, or None (skipped / capped / duplicate / failed)."""
    try:
        intent = (intent or "").strip()
        if not prompt or not intent or intent.startswith("spendguard:"):
            return None
        if not capture_live_on():
            return None
        _max = live_snip_chars()
        if len(prompt) > _max:                              # too big to keep WHOLE → SKIP + NAME it (never store a partial)
            config.warn_once("[spendguard] call_io live-capture SKIPPED an oversized prompt for intent %r (%d chars > "
                             "callio.live_snip_chars %d) — raise that cap to capture this task whole." % (intent, len(prompt), _max))
            return None
        if count_rows(intent, model) >= DEFAULT_CAP:        # corpus full for this pair → pause LOUDLY, not silently
            config.warn_once("[spendguard] call_io live-capture corpus FULL for (%r, %s) at %d samples — capture paused "
                             "for it; that intent now has enough to bakeoff/effort-titrate." % (intent, model, DEFAULT_CAP))
            return None
        import hashlib
        identity = json.dumps({"prompt": prompt, "system": system, "schema": req_schema,
                               "max_tokens": req_max_tokens, "effort": effort}, sort_keys=True)
        cid = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        # prompt is <= _max (checked above), so it is stored WHOLE — cap_chars is a ceiling that never cuts it here.
        return record_io_sample(intent, provider, model, "live", cid, prompt, output,
                                in_tok=in_tok, out_tok=out_tok, source="live_io",
                                system=system, req_schema=req_schema, req_max_tokens=req_max_tokens, cap_chars=_max,
                                finish_reason=finish_reason, effort=effort)
    except Exception as e:
        config.warn_once("[spendguard] call_io live-capture FAILED for intent %r (%s) — sample not recorded; capture "
                         "is best-effort and never blocks the call." % (intent, type(e).__name__))
        return None


def unjudged(limit=None):
    # `is not None`: unjudged(0) asks for NO rows and used to return EVERY unjudged row, because 0 and
    # "unbounded" are the same thing to a truthiness test. The caller most likely to pass 0 is a budget
    # loop that has run out of room — the worst possible moment to hand back the whole table.
    with config.ledger_op('callio', _ensure_callio_schema) as ledger_read_handle:
        rows = read_compressed_unjudged(ledger_read_handle, limit).fetchall()
    return [(*row[:3], *(decompress_retained_text(value) for value in row[3:])) for row in rows]


@best_effort_ledger_function
def set_quality(io_id, ok, src="judge", conf=None):
    """Label a sampled call's quality after the fact — the call_io twin of calls.feedback, and now with the
    same three guarantees it had and this did not:

      · a missing io_id RETURNS instead of issuing `WHERE id=NULL`, which matches nothing yet still commits
      · a locking/transient DB error does not propagate out of a labelling call and kill the judging pass
      · confidence comes from the SHARED calls._CONF map, so a 'mined' label (0.5) is no longer recorded at
        the hardcoded 0.95 that only ever suited 'judge' — the advisor weights by this number
    """
    if not io_id:
        return
    from .call_corpus_accessors import _CONF                      # one confidence scale for both stores, defined once
    c = conf if conf is not None else _CONF.get(src, 0.7)
    try:
        with _lock:
            _callio_db().execute("UPDATE call_io SET quality=?, quality_src=?, quality_conf=? "
                                 "WHERE id=? AND COALESCE(quality_src,'') != 'truncation'",
                          ("good" if ok else "bad", src, c, io_id))
            _callio_db().commit()
    except Exception:
        raise


def good_rates():
    """Per (intent, model): (n_sampled, n_judged, weighted good rate). The empirical quality signal."""
    with config.ledger_op('callio', _ensure_callio_schema) as ledger_read_handle:
        rows = ledger_read_handle.execute(
            "SELECT COALESCE(intent,'(none)'), model, COUNT(*), "
            "SUM(quality IS NOT NULL), "
            "SUM(CASE WHEN quality='good' THEN COALESCE(quality_conf,0.9) ELSE 0 END), "
            "SUM(CASE WHEN quality IS NOT NULL THEN COALESCE(quality_conf,0.9) ELSE 0 END) "
            "FROM call_io GROUP BY intent, model").fetchall()
    out = {}
    for intent, model, n, judged, gw, lw in rows:
        # Keyed by the model id AS RECORDED. Two vendors hosting one id would merge their quality rates
        # here the way they merged prices in pricing.py and costs in advise.py; call_io records the model
        # exactly as the caller named it, so a vendor-qualified caller stays separate and a bare one is
        # reported bare rather than silently blended with somebody else's.
        out[(intent, model)] = dict(sampled=n, judged=judged or 0,
                                    good_rate=(gw / lw) if lw else None)
    return out


def link_conversations(tdir=None, turns=10):
    """Stamp each recovered per-request row with the conversation that spawned its batch + the RICH pre/post
    context (~`turns` message turns before AND after the batch mention — the why/outcome, not a one-liner). The
    call→conversation join is the batch id. Re-links (overwrites) so old one-line snippets upgrade. Returns rows."""
    from ... import conv
    ctxs = conv.batch_contexts(tdir, turns=turns)
    return _apply_callio_conversation_links(ctxs)


@serialize_ledger_function
def _apply_callio_conversation_links(ctxs):
    """Apply prepared conversation contexts without running discovery on the writer."""
    n = 0
    with _lock:
        db = _callio_db()
        for bid, d in ctxs.items():
            ctx = (d.get("before", "") + "\n--- [batch ran here: " + (d.get("at", "") or "") + "] ---\n" + d.get("after", "")).strip()
            r = db.execute(
                "UPDATE call_io SET conv_id=?, context=? WHERE batch=?",
                (d.get("conv", ""), compress_retained_text(ctx), bid),
            )
            n += r.rowcount
        db.commit()
    return n


def linked_sample(limit=5):
    """A few recovered calls WITH their conversation context — proves the depth layer (prompt + output + why)."""
    with config.ledger_op('callio', _ensure_callio_schema) as ledger_read_handle:
        rows = read_compressed_linked_sample(ledger_read_handle, (limit,)).fetchall()
    return [(*row[:3],
             *((decompress_retained_text(value) or "")[:length] for value, length in zip(
                 row[3:], (_LINKED_SAMPLE_BODY_PREVIEW, _LINKED_SAMPLE_BODY_PREVIEW,
                           _LINKED_SAMPLE_CONTEXT_PREVIEW)))) for row in rows]


# ─────────────────────────── provider retrieval (free) ───────────────────────────
def _runs_with_intent():
    from ... import learn
    with learn.insights_ledger_op() as ledger_read_handle:
        rows = ledger_read_handle.execute(
            "SELECT id, label, attrs FROM graph_nodes WHERE type='run' ORDER BY ts DESC").fetchall()
    out = []
    for rid, label, attrs in rows:
        a = json.loads(attrs or "{}")
        prov = "openai" if rid.startswith("batch_") else "anthropic"
        # backfill stored model in the node LABEL as "provider:model" (not in attrs)
        model = a.get("model") or (label.split(":", 1)[1] if label and ":" in label else "?")
        out.append((rid, a.get("intent"), model, prov))
    return out


def _oai_client():
    from openai import OpenAI
    return OpenAI(api_key=config.api_key("OPENAI_API_KEY"))


def _anthropic_client():
    import anthropic
    return anthropic.Anthropic(api_key=config.api_key("ANTHROPIC_API_KEY"))


def fetch_openai(client, batch_id, intent, model, cap, sample_n):
    """Sample one OpenAI batch via STREAMING (stop after sample_n lines — never download the whole
    multi-MB file). Pairs output+input by custom_id. Free."""
    from spendguard.platform import iter_jsonl_records

    b = client.batches.retrieve(batch_id)
    if not getattr(b, "output_file_id", None):
        return 0, "no output_file (expired/failed)"
    if sample_n <= 0:
        return 0, None                                # sample_n<=0 requests ZERO samples — don't stream/insert any (the
        #                                               post-insert `len(want) >= sample_n` break would otherwise add 1)
    want = {}
    scanned = 0
    with client.files.with_streaming_response.content(b.output_file_id) as resp:
        for ln in iter_jsonl_records(resp.iter_bytes()):
            if not ln or not ln.strip():
                continue
            scanned += 1
            if scanned > max(sample_n * 4, 400):         # safety net: non-chat format (e.g. embeddings) → bail
                break
            try:
                o = json.loads(ln)
            except Exception:
                continue
            cid = o.get("custom_id")
            body = (o.get("response") or {}).get("body") or {}
            msg = ((body.get("choices") or [{}])[0].get("message") or {}).get("content")
            if cid and msg is not None:
                want[cid] = {"output": msg if isinstance(msg, str) else json.dumps(msg),
                             "out_tok": (body.get("usage") or {}).get("completion_tokens"),
                             "finish_reason": (body.get("choices") or [{}])[0].get("finish_reason")}
            if len(want) >= sample_n:
                break                                   # ← early stop: don't pull the rest of the file
    # pull the matching prompts from the input file (also streamed, stop once all found)
    if getattr(b, "input_file_id", None) and want:
        need = set(want)
        with client.files.with_streaming_response.content(b.input_file_id) as resp:
            for ln in iter_jsonl_records(resp.iter_bytes()):
                if not need:
                    break
                if not ln or not ln.strip():
                    continue
                try:
                    o = json.loads(ln)
                except Exception:
                    continue
                cid = o.get("custom_id")
                if cid in need:
                    body_in = o.get("body") or {}
                    msgs = body_in.get("messages") or []
                    pm = msgs[-1].get("content") if msgs else ""
                    want[cid]["prompt"] = pm if isinstance(pm, str) else json.dumps(pm)
                    # The SYSTEM message and the output contract were being dropped here. Taking msgs[-1]
                    # alone keeps the question and throws away the instructions that shaped the answer.
                    sysm = next((m.get("content") for m in msgs if m.get("role") == "system"), "")
                    want[cid]["system"] = sysm if isinstance(sysm, str) else json.dumps(sysm)
                    rf = body_in.get("response_format") or body_in.get("tools")
                    want[cid]["req_schema"] = json.dumps(rf) if rf else ""
                    want[cid]["req_max_tokens"] = int(body_in.get("max_tokens")
                                                      or body_in.get("max_completion_tokens") or 0)
                    want[cid]["effort"] = body_in.get("reasoning_effort") or (body_in.get("reasoning") or {}).get("effort")
                    need.discard(cid)
    added = 0
    for cid, d in want.items():
        if count_rows(intent, model) >= cap:
            break
        if record_io_sample(intent, "openai", model, batch_id, cid, d.get("prompt", ""), d["output"],
                  out_tok=d.get("out_tok", 0), system=d.get("system"),
                  req_schema=d.get("req_schema"), req_max_tokens=d.get("req_max_tokens", 0),
                  finish_reason=d.get("finish_reason"), effort=d.get("effort")):
            added += 1
    return added, None


def fetch_anthropic(client, batch_id, intent, model, cap, sample_n, jsonl_inputs=None):
    """Download results for one Anthropic batch (29-day window); inputs from local jsonl if provided. Free."""
    b = client.messages.batches.retrieve(batch_id)
    if not getattr(b, "results_url", None):
        return 0, "no results (expired >29d or not ended)"
    added = 0
    for res in client.messages.batches.results(batch_id):
        if count_rows(intent, model) >= cap or added >= sample_n:
            break
        r = res.result
        if getattr(r, "type", None) != "succeeded":
            continue
        txt = "".join(blk.text for blk in r.message.content if getattr(blk, "type", None) == "text")
        out_tok = getattr(getattr(r.message, "usage", None), "output_tokens", None)
        try:                                              # batch-LINE truncation: anthropic stop_reason states the fact
            import spendguard.manage.admission.admission_accessors as bulkgate
            if not (intent or "").startswith("spendguard:"):
                bulkgate.resolve_note_response(bulkgate.resolve_sig(model or "", template_id=intent or None), model or "",
                                       out_tok, finish_reason=getattr(r.message, "stop_reason", None))
        except Exception:
            pass
        prompt = (jsonl_inputs or {}).get(res.custom_id, "")
        if record_io_sample(intent, "anthropic", model, batch_id, res.custom_id, prompt, txt, out_tok=out_tok,
                            finish_reason=getattr(r.message, "stop_reason", None)):
            added += 1
    return added, None


def fetch_history(cap=DEFAULT_CAP, sample_n=None, limit_batches=None):
    """Fill call_io from provider batch I/O, bounded to `cap` per (intent, model). Zero token cost.
    Skips a batch entirely once its (intent, model) quota is met — so total downloads stay bounded.

    Runs inside budget.resolve_reading_history(): downloading a batch INPUT file hands the gate bytes that look
    exactly like a batch about to be submitted, and it duly estimated them as new spend — one read-only pass
    wrote $359.63 of charges for work that had already been billed months earlier, and the daily cap then
    blocked every real call. "Zero token cost" in this docstring was true and still produced a bill."""
    import spendguard.manage.admission.admission_accessors as budget
    with budget.resolve_reading_history("callio.fetch_history"):
        # `is None`: sample_n=0 asks for NO samples and used to become `cap`, i.e. the maximum. The caller
        # most likely to pass 0 is one that has decided not to sample this batch at all.
        sample_n = cap if sample_n is None else sample_n
        runs = _runs_with_intent()
        oc = None
        try:
            oc = _oai_client()
        except Exception:
            pass
        ac = None
        try:
            import anthropic
            ac = anthropic.Anthropic(api_key=config.api_key("ANTHROPIC_API_KEY"))
        except Exception:
            pass
        # `limit_batches is not None` below: 0 asks for NO batches and used to fetch every one of them,
        # because 0 is falsy. The caller most likely to pass 0 is a budget check that has run out of room.
        added_total, fetched, skipped_full, errors = 0, 0, 0, 0
        for i, (bid, intent, model, prov) in enumerate(runs):
            if limit_batches is not None and fetched >= limit_batches:
                break
            if "embedding" in (model or "").lower():    # embeddings are vectors, not judgeable text output
                continue
            if count_rows(intent, model) >= cap:
                skipped_full += 1
                continue
            try:
                if prov == "openai" and oc:
                    n, err = fetch_openai(oc, bid, intent, model, cap, sample_n)
                elif prov == "anthropic" and ac:
                    n, err = fetch_anthropic(ac, bid, intent, model, cap, sample_n)
                else:
                    continue
                fetched += 1
                added_total += n
                if err and n == 0:
                    errors += 1
                if fetched % 5 == 0:
                    print(f"  …{fetched} batches fetched, {added_total} samples so far", flush=True)
            except Exception:
                errors += 1
        return dict(added=added_total, batches_fetched=fetched, skipped_quota=skipped_full, errors=errors)


def batch_status(batch_ids, client=None):
    """Poll one or more OpenAI batches THROUGH spendguard (the OpenAI client stays inside) — the status step
    between guarded_submit and guarded_collect, so a consumer never touches the OpenAI SDK. Returns
    {batch_id: {status, output_ready, completed, failed, total}}. $0 (a status read, no generation)."""
    client = client or _oai_client()
    if isinstance(batch_ids, str):
        batch_ids = [batch_ids]
    out = {}
    for bid in batch_ids:
        b = client.batches.retrieve(bid)
        rc = getattr(b, "request_counts", None)
        out[bid] = {"status": getattr(b, "status", None),
                    "output_ready": bool(getattr(b, "output_file_id", None) or getattr(b, "error_file_id", None)),
                    "completed": getattr(rc, "completed", None) if rc else None,
                    "failed": getattr(rc, "failed", None) if rc else None,
                    "total": getattr(rc, "total", None) if rc else None}
    return out


# A hard ceiling on the reconcile scan: reaching it means the scan could NOT reach the end of the batch list within this
# many batches, so the function RAISES rather than concluding 'none' — a None from a truncated scan would be read as 'no
# existing batch, submit fresh' and duplicate a paid batch. Sized far above any sane account's total batches; a real
# overflow is a loud, retryable error, never a silent duplicate.
_RECONCILE_SCAN_CEILING = 20000


def find_live_batch_by_metadata(key_field, key_value, dead_statuses=(), client=None):
    """Scan recent OpenAI batches (most-recent first) for a LIVE one carrying metadata[key_field]==key_value, and return
    its id — else None. The exactly-once RECONCILIATION read behind batch_tracker.submit_offload: the provider's own
    batch list, tagged at create with a deterministic offload key, IS the durable record of "did this offload already
    submit", so a crash-retried offload adopts the existing batch instead of paying for a second.

    'LIVE' = status NOT in `dead_statuses`: a terminal-bad batch (expired/failed/cancelled) carrying the key is a DEAD
    prior-cycle job whose rows already fell back, so it is SKIPPED — a legitimate re-offer of the same rows then submits
    fresh rather than re-adopting a dead batch.

    AGE-INDEPENDENT by design — no time cap. The offload key is derived from lane_queue row ids, which are INTEGER
    PRIMARY KEY AUTOINCREMENT (never reused, even after purge), so the key is GLOBALLY UNIQUE to one set of rows: a batch
    carrying it is THIS offload's batch whatever its age. An earlier fixed 24h cap was a duplicate path — a completed
    batch whose rows are re-offered after a long drain outage would fall outside the cap, read as 'none', and be
    duplicated — so there is deliberately no age boundary here.

    None means DEFINITIVELY no such live batch — never 'I stopped looking'. The scan runs recent-first to the END of the
    list (a crash-orphan is recent, so it is found early; a genuine first-submit scans to list-end and returns None). If
    it would pass `_RECONCILE_SCAN_CEILING` batches before the list end it RAISES (loud, retryable) rather than returning
    None from a truncated scan (the evidence-truncation hazard: an orphan just past a cap read as 'none' would DUPLICATE);
    a matched batch with no id RAISES too (never read as 'none'). $0 (a control-plane list). A deliberate spend/deadline
    stop propagates; any other list error RAISES (the caller must NOT silently proceed to submit on a failed reconcile)."""
    client = client or _oai_client()
    seen, after = 0, None
    while True:
        page = client.batches.list(limit=100, **({"after": after} if after else {}))
        data = list(getattr(page, "data", None) or [])
        if not data:
            return None                                        # list exhausted with no match → DEFINITIVELY none
        for b in data:
            if seen >= _RECONCILE_SCAN_CEILING:                # checked PER BATCH so a single huge page is bounded too
                raise RuntimeError(
                    "batch reconcile scan passed %d batches without reaching the end of the list — cannot confirm no "
                    "live keyed batch exists, so refusing to conclude 'none' (that would risk a DUPLICATE paid batch). "
                    "An extreme batch volume; raise the ceiling if an account legitimately holds this many batches."
                    % _RECONCILE_SCAN_CEILING)
            seen += 1
            md = getattr(b, "metadata", None) or {}
            if md.get(key_field) == key_value and getattr(b, "status", None) not in dead_statuses:
                bid = getattr(b, "id", None)
                if not bid:                                    # a MATCHED live batch with no id: an integrity anomaly. Do NOT
                    raise RuntimeError(                        # return None — that reads as 'no match' and DUPLICATES. Fail loud.
                        "a live batch matched offload key %r=%r but carries no id — cannot adopt it, and refusing to "
                        "conclude 'none' (that would risk a DUPLICATE paid batch)." % (key_field, key_value))
                return bid
        after = getattr(data[-1], "id", None)
        if not after or not getattr(page, "has_more", False):   # end of the list, no match → DEFINITIVELY none
            return None


def index_batch_recovery_requests(client, input_file_id, cleanup):
    """Index the complete input once on scratch disk for bounded-memory recovery."""
    import sqlite3
    import tempfile
    from spendguard.platform import iter_jsonl_records

    directory = cleanup.enter_context(tempfile.TemporaryDirectory(prefix=BATCH_RECOVERY_DIRECTORY_PREFIX))
    from pathlib import Path
    connection = sqlite3.connect(str(Path(directory) / BATCH_RECOVERY_INDEX_FILENAME))
    cleanup.callback(connection.close)
    connection.execute("CREATE TABLE requests (custom_id TEXT PRIMARY KEY, payload TEXT)")
    try:
        with client.files.with_streaming_response.content(input_file_id) as inputs:
            for input_line in iter_jsonl_records(inputs.iter_bytes()):
                try:
                    request = json.loads(input_line)
                except (TypeError, ValueError):
                    continue
                if isinstance(request, dict) and request.get("custom_id"):
                    connection.execute(
                        "INSERT INTO requests VALUES (?, ?) ON CONFLICT(custom_id) DO UPDATE SET payload=NULL",
                        (request["custom_id"], json.dumps(request)))
        connection.commit()
    except (OSError, ValueError, TypeError) as exc:
        return None, f"batch input could not be read: {exc}"
    return connection, None


def guarded_collect(batch_ids, intent, model, client=None, record_io=False):
    """Consumer-facing: pull the FULL result set of one or more finished OpenAI batches back THROUGH spendguard
    (the OpenAI client stays inside) as an UNBOUNDED generator of (custom_id, text, usage) — the collect twin of
    submit.guarded_submit, and the piece fetch_openai / fetch_history do NOT provide (both sample/cap for the
    quality corpus, never hand the caller the whole set). Reuses the exact streaming download + custom_id pairing
    fetch_openai uses, but yields EVERY row to the caller.

    $0: it only STREAMS the finished output file(s) — the generation already billed at submit time; a file
    download carries no token cost. STREAMING, so a 60k-row batch stays constant-memory. Attributed to `intent`:
    intent scopes the pull and, when record_io=True, each row is also captured in the call_io corpus under
    (intent, model) via the idempotent record_io_sample() (re-collecting never double-counts — UNIQUE on batch+custom_id).
    A batch whose output is not ready (poll batch_status first) is SKIPPED with a stderr note, never a silent
    empty. A per-request FAILURE yields (custom_id, None, {"error": <message>}) so the caller sees which items
    failed instead of losing them; likewise an unparseable / non-object / custom_id-less output row is surfaced as
    an anomaly (None, None, {"error": …, "raw": …}) — on a pull-EVERYTHING API a lost row is never a silent drop."""
    from spendguard.platform import iter_jsonl_records

    import sys
    from contextlib import ExitStack
    client = client or _oai_client()
    if isinstance(batch_ids, str):
        batch_ids = [batch_ids]
    for bid in batch_ids:
        b = client.batches.retrieve(bid)
        file_ids = [fid for fid in (getattr(b, "output_file_id", None),
                                   getattr(b, "error_file_id", None)) if fid]
        if not file_ids:
            print(f"[callio] batch {bid} has no output yet (status={getattr(b, 'status', '?')}) — poll "
                  f"batch_status until output_ready before collecting; skipping.", file=sys.stderr)
            continue
        with ExitStack() as recovery_cleanup:
            recovery_index = None
            recovery_index_gap = None
            for file_id in file_ids:
                with client.files.with_streaming_response.content(file_id) as resp:
                    for ln in iter_jsonl_records(resp.iter_bytes()):
                        if not ln or not str(ln).strip():
                            continue
                        try:
                            o = json.loads(ln)
                        except Exception:
                            # A malformed output line is a LOST result on a "pull everything" API — surface it as an anomaly
                            # row (custom_id None) so the caller can count/log it, never a silent drop.
                            yield (None, None, {"error": "unparseable batch output line", "raw": str(ln)[:120]})
                            continue
                        if not isinstance(o, dict):
                            yield (None, None, {"error": "batch output line is not a JSON object", "raw": str(ln)[:120]})
                            continue
                        cid = o.get("custom_id")
                        if not cid:
                            yield (None, None, {"error": "batch output row missing custom_id", "raw": str(ln)[:120]})
                            continue
                        rsp = o.get("response") if isinstance(o.get("response"), dict) else {}
                        body = rsp.get("body") if isinstance(rsp.get("body"), dict) else {}
                        err = o.get("error") or rsp.get("error") or body.get("error")
                        if err:
                            detail = {"error": err.get("message") if isinstance(err, dict) else str(err)}
                            if isinstance(err, dict):
                                detail["provider_error"] = err
                            from spendguard.generate.execution import (BATCH_UNSERVED_LANE, is_model_not_found_result,
                                                                      resolve_unserved_model)
                            if is_model_not_found_result(detail):
                                from spendguard.store.reference_data import resolve_merge_lane_observation
                                request = None
                                if getattr(b, "input_file_id", None):
                                    if recovery_index is None and recovery_index_gap is None:
                                        recovery_index, recovery_index_gap = index_batch_recovery_requests(
                                            client, b.input_file_id, recovery_cleanup)
                                    if recovery_index is not None:
                                        indexed = recovery_index.execute(
                                            "SELECT payload FROM requests WHERE custom_id = ?", (cid,)).fetchone()
                                        if indexed and indexed[0] is not None:
                                            request = json.loads(indexed[0])
                                    if recovery_index_gap:
                                        detail["recovery_gap"] = recovery_index_gap
                                if request is None:
                                    detail.setdefault("recovery_gap", "batch input row unavailable; rejected model cannot be verified")
                                    yield (cid, None, detail)
                                    continue
                                requested = (request.get("body") or {}).get("model") or model
                                requested = requested.split(":", 1)[-1]
                                def audit_batch_model_mark_transition(changed_model, marked):
                                    _call_corpus_accessors.resolve_calls_record_call(
                                        provider="openai", model=changed_model, kind="subscription", cost=0.0,
                                        executor=BATCH_UNSERVED_LANE, intent="spendguard:lane-unserved" if marked else
                                        "spendguard:lane-unserved-cleared", outcome="gate_refused",
                                        disposition_reason="lane model marked unserved" if marked else
                                        "lane model unserved mark cleared")
                                resolve_merge_lane_observation(BATCH_UNSERVED_LANE, [], [requested],
                                                               audit_transition=audit_batch_model_mark_transition,
                                                               retain_rejected=True)
                                successor, notice = resolve_unserved_model("openai", requested, reason="model_not_found")
                                if notice:
                                    detail["substitution_notice"] = notice
                                    if request is not None:
                                        detail["resubmit_payload"] = {**request, "body": {
                                            **request["body"], "model": successor}}
                                else:
                                    detail["recovery_gap"] = "no supported successor could be resolved"
                            yield (cid, None, detail)
                            continue
                        usage = body.get("usage") or {}
                        msg = ((body.get("choices") or [{}])[0].get("message") or {}).get("content")
                        text = msg if isinstance(msg, str) else (json.dumps(msg) if msg is not None else None)
                        if record_io and text is not None:
                            record_io_sample(intent, "openai", model, bid, cid, "", text,
                                         in_tok=usage.get("prompt_tokens"), out_tok=usage.get("completion_tokens"))
                        yield (cid, text, usage)


def collect_chat_tasks(batch_ids, intent, model, require_ready=True, record_io=False):
    """The SETTLE twin of submit.submit_chat_tasks — pull the FULL result set of chat batches back and key it by
    custom_id, closing the loop (submit → wait → collect) so submitted results never sit uncollected. A THIN wrapper
    over batch_status (readiness) + guarded_collect (the streaming, $0, custom_id-paired full pull) — it never
    re-implements the download; it materialises the generator into a settled dict the caller can join to its tasks.

    Returns {results, failed, anomalies, not_ready, collected, batches}:
      · results   {custom_id: text}   — every succeeded row, keyed by the custom_id submit_chat_tasks assigned
                                          (a dict task's own id, or 'task-<i>' positional WITHIN the submitted set);
      · failed    {custom_id: error}  — a per-request failure, surfaced by id (never a silent drop);
      · anomalies [ {error, raw} ]    — an output row with a missing/unparseable custom_id (nothing to key it by);
      · not_ready [batch_id]          — with require_ready, a batch whose output file isn't ready yet is SKIPPED
                                          here (poll again later): the async 24h window is never blocked on;
      · collected int, batches int.
    $0 (a finished batch already billed at submit; this only STREAMS the output file). OpenAI-only (the chat Batch API
    is). record_io=True also captures each row into the (intent, model) quality corpus (idempotent on batch+custom_id).
    For a very large pull where even the results dict is too big to hold, use guarded_collect directly (it streams)."""
    if isinstance(batch_ids, str):
        batch_ids = [batch_ids]
    ids = [b for b in (batch_ids or []) if b]
    out = {"results": {}, "failed": {}, "anomalies": [], "not_ready": [], "collected": 0, "batches": len(ids)}
    if not ids:
        return out
    st = batch_status(ids)
    ready = []
    for b in ids:
        if (st.get(b) or {}).get("output_ready"):
            ready.append(b)
        else:
            out["not_ready"].append(b)              # NAMED in both modes so a caller can settle what landed and re-poll the rest
    if not require_ready:
        ready = ids                                 # require_ready=False: still ATTEMPT every id (guarded_collect skips the unready)
    measured = {"in_tok": 0, "out_tok": 0, "cache_read": 0}
    for cid, text, usage in guarded_collect(ready, intent, model, record_io=record_io):
        if cid is None:                             # an anomaly row (no/unparseable custom_id — nothing to key it by)
            out["anomalies"].append(usage if isinstance(usage, dict) else {"error": str(usage)})
        elif text is None:                          # a per-request FAILURE — surface it by id, never lose it
            out["failed"][cid] = (usage or {}).get("error") if isinstance(usage, dict) else str(usage)
            if isinstance(usage, dict) and usage.get("provider_error") is not None:
                out.setdefault("failed_details", {})[cid] = usage["provider_error"]
            if isinstance(usage, dict) and usage.get("recovery_gap"):
                out.setdefault("recovery_gaps", {})[cid] = usage["recovery_gap"]
            if isinstance(usage, dict) and usage.get("substitution_notice"):
                out.setdefault("substitutions", {})[cid] = {
                    "substitution_notice": usage["substitution_notice"],
                    "resubmit_payload": usage["resubmit_payload"]}
        else:
            out["results"][cid] = text
            out["collected"] += 1
        if text is not None and not isinstance(usage, dict):
            measured["in_tok"] = measured["out_tok"] = None
        if isinstance(usage, dict) and not usage.get("error"):
            measured["in_tok"] = _sum_reported_token_count(measured["in_tok"], usage.get("prompt_tokens"))
            measured["out_tok"] = _sum_reported_token_count(measured["out_tok"], usage.get("completion_tokens"))
            measured["cache_read"] += int((usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0)
    if ready:
        measured["token_usage_complete"] = measured["in_tok"] is not None and measured["out_tok"] is not None
        out["usage"] = measured
    if len(ready) == 1:                              # one aggregate maps unambiguously to one provisional booking
        from ... import pricing
        import spendguard.manage.admission.admission_accessors as budget
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
        try:
            actual = (None if not measured["token_usage_complete"] else
                      pricing.batch_cost(model, measured["in_tok"], measured["out_tok"], measured["cache_read"]))
        except (KeyError, TypeError, ValueError):
            actual = None                       # unpriced actual: keep the estimate; never invent a dollar value
        if actual is not None:
            budget.resolve_reconcile_money_batch_estimate("openai", pricing.normalize(model), intent,
                                                  measured["in_tok"], measured["out_tok"], actual)
            _call_corpus_accessors.resolve_calls_reconcile_calls_batch_estimate("openai", pricing.normalize(model), intent,
                                                 measured["in_tok"], measured["out_tok"], actual)
    return out


def _sum_reported_token_count(accumulated, reported):
    """Combine telemetry without treating a missing measurement as a measured zero."""
    return None if accumulated is None or reported is None else accumulated + int(reported)


def collect_message_batch(batch_ids, intent, model, require_ready=True, record_io=False):
    """SETTLE twin of submit.submit_message_batch — pull the FULL result set of Anthropic Message Batch(es) back and key
    it by custom_id, closing submit→wait→collect so a submitted batch never sits uncollected. The Anthropic analogue of
    collect_chat_tasks (OpenAI). Returns {results, failed, anomalies, not_ready, collected, batches, usage}:
      · results   {custom_id: text}   — every SUCCEEDED result, keyed by the custom_id submit assigned. For a
                                          forced-tool/schema batch the structured tool_use.input is returned as JSON;
                                          otherwise the message's text blocks joined.
      · failed    {custom_id: error}  — a per-request errored/canceled/expired result, surfaced by id (never dropped);
      · anomalies [ {error, raw} ]    — a result with no custom_id (nothing to key it by) — surfaced, never a silent drop;
      · not_ready [batch_id]          — a batch not ENDED yet (poll again later) — the 29-day window is never blocked on;
      · collected int, batches int;
      · usage {in_tok, out_tok, cache_read, cache_creation} — the REAL billed tokens summed from each result's own
                                          usage (BOTH axes — this is the input half fetch_anthropic does not capture), so
                                          the caller sees actual consumption. ($ truth still trues up at reconcile via
                                          provider billing; this records real usage, it does not write a second $ row.)
    $0 (a finished batch already billed at submit; this STREAMS the results). Anthropic-only (the Message Batches API is).
    record_io=True also captures each succeeded row into the (intent, model) quality corpus with REAL in_tok+out_tok
    (idempotent on batch+custom_id, so re-collecting never double-counts)."""
    client = _anthropic_client()
    if isinstance(batch_ids, str):
        batch_ids = [batch_ids]
    ids = [b for b in (batch_ids or []) if b]
    out = {"results": {}, "failed": {}, "anomalies": [], "not_ready": [], "collected": 0, "batches": len(ids),
           "usage": {"in_tok": 0, "out_tok": 0, "cache_read": 0, "cache_creation": 0}}
    for bid in ids:
        b = client.messages.batches.retrieve(bid)
        # processing_status ∈ {in_progress, canceling, ended} (a FIXED API enum → parsing, not a judgement); results are
        # only downloadable once ENDED, and results_url is absent after the 29-day window — either way, poll later.
        if (require_ready and getattr(b, "processing_status", None) != "ended") or not getattr(b, "results_url", None):
            out["not_ready"].append(bid)
            continue
        batch_in_tok = batch_out_tok = batch_cache_read = 0
        for res in client.messages.batches.results(bid):
            cid = getattr(res, "custom_id", None)
            r = getattr(res, "result", None)
            rtype = getattr(r, "type", None)
            if not cid:
                out["anomalies"].append({"error": "batch result missing custom_id", "raw": str(res)[:120]})
                continue
            if rtype != "succeeded":                 # errored / canceled / expired — surface by id, never a silent drop
                err = getattr(r, "error", None)
                out["failed"][cid] = str(err) if err is not None else (rtype or "unknown")
                continue
            msg = getattr(r, "message", None)
            tool_input, texts = None, []
            for blk in (getattr(msg, "content", None) or []):
                bt = getattr(blk, "type", None)
                if bt == "tool_use":                 # a forced-tool/schema result — the structured object is the answer
                    tool_input = getattr(blk, "input", None)
                elif bt == "text":
                    texts.append(getattr(blk, "text", "") or "")
            text = json.dumps(tool_input) if tool_input is not None else "".join(texts)
            usage = getattr(msg, "usage", None)
            # Anthropic reports input_tokens as the FRESH (uncached) input; a cache READ is a SEPARATE count. The total
            # read-side input is fresh + cache_read — the SAME normalization the realtime path applies (adapters._call_once:
            # `in_tok = input_tokens + cache_read`), so batch and realtime record input CONSISTENTLY and pricing._cost
            # (which derives fresh = total - cached) stays correct. Recording input_tokens alone under-reports by the hit.
            cache_read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
            fresh_input = getattr(usage, "input_tokens", None)
            in_tok = None if fresh_input is None else int(fresh_input) + cache_read
            out_tok = getattr(usage, "output_tokens", None)
            out["usage"]["in_tok"] = _sum_reported_token_count(out["usage"]["in_tok"], in_tok)
            out["usage"]["out_tok"] = _sum_reported_token_count(out["usage"]["out_tok"], out_tok)
            out["usage"]["cache_read"] += cache_read
            out["usage"]["cache_creation"] += int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
            batch_in_tok = _sum_reported_token_count(batch_in_tok, in_tok)
            batch_out_tok = _sum_reported_token_count(batch_out_tok, out_tok)
            batch_cache_read += cache_read
            if record_io:                            # REAL both axes (fetch_anthropic records out_tok only)
                record_io_sample(intent, "anthropic", model, bid, cid, "", text, in_tok=in_tok, out_tok=out_tok)
            out["results"][cid] = text
            out["collected"] += 1
        from ... import pricing
        import spendguard.manage.admission.admission_accessors as budget
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
        if batch_in_tok is None or batch_out_tok is None:
            config.warn_once("[spendguard] batch usage/value unknown: missing token telemetry; monetary estimate retained")
            continue
        actual = pricing.batch_cost(model, batch_in_tok, batch_out_tok, batch_cache_read, provider="anthropic")
        normalized_model = pricing.normalize(model)
        budget.resolve_reconcile_money_batch_estimate("anthropic", normalized_model, intent,
                                              batch_in_tok, batch_out_tok, actual)
        _call_corpus_accessors.resolve_calls_reconcile_calls_batch_estimate("anthropic", normalized_model, intent,
                                             batch_in_tok, batch_out_tok, actual)
    out["usage"]["token_usage_complete"] = out["usage"]["in_tok"] is not None and out["usage"]["out_tok"] is not None
    return out


def status_rows(intents=None):
    """Per (intent, model): total samples, REPLAYABLE (truncated=0 — the rows bakeoff/effort-titrate actually
    sample), LIVE (source='live_io'), and JUDGED. Optionally kept to intents whose name CONTAINS any of `intents`
    (substring, mechanical — same filter shape as the matrices). $0, read-only: the corpus-fill view to consult
    BEFORE estimating a sweep, so you can see which intents have enough replay bodies yet."""
    with config.ledger_op('callio', _ensure_callio_schema) as ledger_read_handle:
        rows = ledger_read_handle.execute(
            "SELECT COALESCE(intent,'(none)'), model, COUNT(*), "
            "SUM(CASE WHEN COALESCE(truncated,0)=0 AND shape_complete=1 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN source='live_io' THEN 1 ELSE 0 END), "
            "SUM(quality IS NOT NULL) "
            "FROM call_io GROUP BY COALESCE(intent,'(none)'), model ORDER BY COUNT(*) DESC").fetchall()
    out = [{"intent": r[0], "model": r[1], "sampled": r[2], "replayable": r[3] or 0,
            "live": r[4] or 0, "judged": r[5] or 0} for r in rows]
    if intents:
        want = [s.strip() for s in intents if s.strip()]
        out = [d for d in out if any(w in d["intent"] for w in want)]
    return out


def status_main(argv=None):
    """`spendguard callio-status` — how full is the replay corpus, per (intent, model)? Shows sampled · replayable
    (truncated=0, what a sweep samples) · live (captured from realtime/lane traffic) · judged, and whether live
    capture is even ON. $0. Use it before `effort-titrate`/`bakeoff` to see which intents have replay bodies yet."""
    import argparse
    ap = argparse.ArgumentParser(prog="spendguard callio-status")
    add_registered_cli_argument(ap, 'callio-status/callio.status_main/ap/--intent')
    add_registered_cli_argument(ap, 'callio-status/callio.status_main/ap/--json')
    a = ap.parse_args(argv)
    rows = status_rows(a.intent.split(",") if a.intent else None)
    if a.json:
        print(json.dumps(rows, indent=2))
        return 0
    on = capture_live_on()
    print(f"call_io corpus — replay samples per (intent, model)   [live capture: {'ON' if on else 'OFF'}"
          f"{'' if on else ' — set SPENDGUARD_CAPTURE_LIVE=1 to capture realtime/lane work'}]")
    if not rows:
        print("  (empty) — nothing captured yet. Turn capture on and run the work, or `spendguard fetch-io` for batches.")
        return 0
    print(f"  {'intent':<28}{'model':<22}{'sampled':>8}{'replay':>8}{'live':>7}{'judged':>8}")
    for d in rows[:50]:
        print(f"  {d['intent'][:27]:<28}{d['model'][:21]:<22}{d['sampled']:>8}{d['replayable']:>8}"
              f"{d['live']:>7}{d['judged']:>8}")
    print("  replay = truncated=0 rows a sweep SAMPLES (an intent needs replay>0 before effort-titrate/bakeoff can run).")
    print("  Next: spendguard effort-titrate <intent> --estimate   |   spendguard bakeoff <intent> --candidates … --estimate")
    return 0


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="spendguard fetch-io")
    add_registered_cli_argument(ap, 'fetch-io/callio.main/ap/--cap', type=int, default=DEFAULT_CAP)
    add_registered_cli_argument(ap, 'fetch-io/callio.main/ap/--limit-batches', type=int)
    add_registered_cli_argument(ap, 'fetch-io/callio.main/ap/--link-only')
    a = ap.parse_args(argv)
    if not a.link_only:
        print(f"fetch-io — recovering real prompt+output samples from providers (free; cap {a.cap}/intent+model)…")
        r = fetch_history(cap=a.cap, limit_batches=a.limit_batches)
        print(f"  added {r['added']} samples · {r['batches_fetched']} batches fetched · "
              f"{r['skipped_quota']} skipped (quota full) · {r['errors']} unrecoverable (expired files)")
    linked = link_conversations()                       # depth layer: tie each per-request call to its chat
    print(f"  linked {linked} calls to their conversation (batch id → transcript) for pre/post context")
    print(f"{'intent':<24}{'model':<22}{'sampled':>8}{'judged':>8}")
    for intent, model, n, judged in counts()[:25]:
        print(f"{intent[:23]:<24}{model[:21]:<22}{n:>8}{judged or 0:>8}")
    print("Next: `spendguard reconstruct --run` to judge these (caged Haiku) → real $/good-result.")
    return 0


_call_corpus_accessors.set__anthropic_client_resolver(_anthropic_client)
_call_corpus_accessors.set__ensure_callio_schema_resolver(_ensure_callio_schema)
_call_corpus_accessors.set_batch_status_resolver(batch_status)
_call_corpus_accessors.set_capture_live_resolver(capture_live)
_call_corpus_accessors.set_collect_chat_tasks_resolver(collect_chat_tasks)
_call_corpus_accessors.set_collect_message_batch_resolver(collect_message_batch)
_call_corpus_accessors.set_find_live_batch_by_metadata_resolver(find_live_batch_by_metadata)
_call_corpus_accessors.set_good_rates_resolver(good_rates)
_call_corpus_accessors.set_set_quality_resolver(set_quality)
_call_corpus_accessors.set_unjudged_resolver(unjudged)

# The embedding collector shares the same client factory without changing chat collection.
# Resolve it lazily so existing clients and test substitutes remain authoritative.
_call_corpus_accessors.set__oai_client_resolver(_oai_client)
