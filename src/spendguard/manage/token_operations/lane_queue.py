"""Durable LANE WORK QUEUE — accept work even when every lane is saturated, then DRAIN it onto idle plan capacity.

The problem this closes (Ash: "a queuing system so that even with high utilization we can address"). The dispatch
GOVERNOR (dispatch.py) is an in-process ADMISSION queue: overflow WAITS, and at the caller's deadline it raises
DispatchTimeout → the call FAILS or falls back to the metered API. Its author drew the line on purpose — "a broker
would be a different product" — because that layer is one job's I/O fan-out, ephemeral by design. A backlog that
must survive high utilization (and process restarts, and time) is a DIFFERENT need, and it is the one below.

This is a THIN durable layer ABOVE the governor, not a replacement for it (dispatch is left exactly as-is). It
mirrors the pattern the repo already trusts — saas.pull_commands/run_commands (the server enqueues, the client
leases + drains locally) — pointed at a LOCAL sqlite table instead:

  • enqueue() requires fresh call-class gate evidence and accepts work at any lane utilization.
  • drain()    leases a batch and runs it through the EXISTING lane_balance.bulk_delegate (governor admission +
               bandit routing + $0 plan-served, never a metered API fallback). So the queue adds durability,
               PRIORITY, and crash-recovery; bulk_delegate still does the concurrent, governed execution.
  • LEASE model — a leased row carries a lease_until; a worker that dies leaves its rows to be RECLAIMED (back to
    pending) once the lease expires, so a crash never loses work and never double-commits it. attempts is bounded
    by max_attempts; an exhausted task is marked `failed`, never retried forever.
  • PRIORITY — interactive work enqueues HIGH, bulk backfill LOW; each drain round serves the highest-priority
    pending intent first, so a 6k-item backfill never starves an interactive ask.
  • Two "high utilizations": lane saturation (the queue absorbs it, drains onto whichever plan frees first at $0)
    AND local CPU saturation (a load ceiling pauses leasing when the machine itself is thrashing).

PURE STATE persisted in the `lane_queue` table (the base sqlite, like lane_bandit) so nothing is re-paid or lost.
Queue write guard, deliberate-stop, lock, and programming errors propagate rather than becoming empty data; transient
sqlite operational failures degrade loudly where the caller can retry. Knobs are named constants + advisor.* config.
"""

from spendguard.platform import iter_jsonl_records
from spendguard.platform import sqlite_file_identity_or_oserror
from spendguard.platform import sqlite_file_times
from spendguard.generate.execution import execution_accessors as _execution_accessors
from spendguard.manage.routing import routing_accessors
import datetime
import errno
import contextlib
import contextvars
import json
import logging
import math
import os
import pathlib
import sqlite3
import sys
import threading
import time
import traceback
import uuid

from ... import config
from spendguard.store.money_ledger.schema_indexes import (install_search_index_if_needed,
    maintain_call_search_index, search_index_definitions_installed)

_MAINTENANCE_STATUS_DEADLINE = contextvars.ContextVar("maintenance_status_deadline", default=None)
_RECEIPT_QUEUE_READ_STRICT = contextvars.ContextVar("receipt_queue_read_strict", default=False)
LANE_DRAIN_NEVER_RAN = -math.inf
MAINTENANCE_HISTORY_LIMIT = 100
MAINTENANCE_TRACEBACK_CHARACTER_LIMIT = 8192
MAINTENANCE_STATUS_FILENAME = "background_maintenance_status.json"
MAINTENANCE_MIGRATION_BUDGET_SECONDS = 20.0
RECEIPT_REFRESH_INTERVAL_SECONDS_DEFAULT = 300.0
QUEUE_MAINTENANCE_TICK_BUDGET_SECONDS_DEFAULT = 20.0
QUEUE_SNAPSHOT_VERIFICATION_BUDGET_SECONDS_DEFAULT = 300.0
RECEIPT_MAINTENANCE_SHARE = 0.25
MAINTENANCE_LOCK_RETRY_SECONDS = 0.05
QUEUE_ARCHIVE_INDEX_PREFIX = "queue_archive_index_"
QUEUE_ARCHIVE_FILENAME = "lane_queue_archive.jsonl"
QUEUE_LEASE_ORDER_SQL = ("priority DESC, (sla_class='realtime') DESC, "
                         "(deadline_ts IS NULL) ASC, deadline_ts ASC, id ASC")
QUEUE_BATCH_ORDER_SQL = "priority DESC, id"
QUEUE_BLOCKED_EXPIRY_INDEX_NAME = "lane_queue_blocked_expiry"
QUEUE_TERMINAL_RETENTION_INDEX_NAME = "lane_queue_terminal_retention"
QUEUE_STATUS_SCAN_HINT_SQL = "NOT INDEXED"
QUEUE_DEADLINE_SEARCH_INDEX_DEFINITION = (
    "lane_queue_state_deadline", "CREATE INDEX IF NOT EXISTS lane_queue_state_deadline "
    "ON lane_queue(state, deadline_ts)")
QUEUE_SEARCH_INDEX_DEFINITIONS = (
    ("lane_queue_pick", "CREATE INDEX IF NOT EXISTS lane_queue_pick ON lane_queue(state, priority DESC, id)"),
    ("lane_queue_pick_sla", "CREATE INDEX IF NOT EXISTS lane_queue_pick_sla ON lane_queue("
     "state, " + QUEUE_LEASE_ORDER_SQL + ")"),
    ("lane_queue_intent_pick", "CREATE INDEX IF NOT EXISTS lane_queue_intent_pick ON lane_queue("
     "state, intent, " + QUEUE_LEASE_ORDER_SQL + ")"),
    QUEUE_DEADLINE_SEARCH_INDEX_DEFINITION,
    ("lane_queue_state_lease_until", "CREATE INDEX IF NOT EXISTS lane_queue_state_lease_until "
     "ON lane_queue(state, lease_until)"),
)


def queue_deadline_expiration_index_hint(connection):
    """Use the deadline search when complete; a partial installation keeps the old scan."""
    if search_index_definitions_installed(connection, (QUEUE_DEADLINE_SEARCH_INDEX_DEFINITION,)):
        return "INDEXED BY " + QUEUE_DEADLINE_SEARCH_INDEX_DEFINITION[0]
    return "NOT INDEXED"


def maintain_queue_search_index(connection):
    """Build one missing ordered queue index under the background owner."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lane_queue'").fetchone() is None:
        return {"status": "complete", "built": None}
    for name, definition in QUEUE_SEARCH_INDEX_DEFINITIONS:
        if install_search_index_if_needed(connection, name, definition):
            return {"status": "progress", "built": name}
    return {"status": "complete", "built": None}


def maintain_queue_search_index_from_owner(deadline_at):
    """Open the queue file only after the serialized maintenance owner wins."""
    queue_path = pathlib.Path(config.lane_queue_db_path())
    if not queue_path.exists():
        return {"status": "complete", "built": None}
    with contextlib.closing(config.open_ledger_maintenance_connection(
            queue_path, read_only=False, timeout=max(0.0, deadline_at - time.monotonic()))) as connection:
        return maintain_queue_search_index(connection)

QUEUE_SETTLEMENT_RETRY_SECONDS = 0.05
LEASE_S_DEFAULT = 300.0         # a leased task must settle within this window or it is reclaimed (worker presumed dead)
MAX_ATTEMPTS_DEFAULT = 10       # DURABLE retry budget: re-enqueue a RETRYABLE (transient) failure up to this many times
#   before marking it `failed`. This is the home of the "retry up to 10 to ENSURE success" guarantee (vendor_call.py
#   §RETRYABLE doctrine: in-process keeps a small 3 so a realtime caller isn't blocked, and the queue owns the 10 —
#   a queued call therefore gets up to (in-process 3) × (queue 10) tries, ASYNC, without blocking anyone). settle()
#   only spends this budget on TRANSIENT outcomes; a DETERMINISTIC failure fails FAST (see settle, class-aware retry).
# PARKING (Step 4 — backpressure): a task that could not get a governor slot (reason='dispatch_saturated') NEVER RAN,
# so it is not a failure — it is DEFERRED and retried when capacity frees, WITHOUT burning a failure-attempt. A park
# waits PARK_BACKOFF_S (so drain does not immediately re-saturate) and is bounded by MAX_PARKS (a no-SLA task can't
# park forever) AND by the row's own SLA deadline_ts (parking never pushes a call past the deadline it promised).
MAX_PARKS_DEFAULT = 50         # give up (→ failed) after this many capacity deferrals — the no-SLA safety ceiling
PARK_BACKOFF_S_DEFAULT = 10.0  # seconds a rate-blocked task waits before it can be re-leased (capacity-free backpressure)
RETRY_BACKOFF_S_DEFAULT = 15.0 # seconds a TRANSIENT-failed task waits before re-lease — without it a retryable failure
#                                re-leased instantly (defer_until=None) and burned max_attempts in milliseconds, churning
#                                CPU + lane handshakes (and metered fallback) with no pause for the outage to clear (F4)
IDLE_ROUNDS_DEFAULT = 2         # foreground drain stops after this many consecutive EMPTY leases (queue drained)
IDLE_SLEEP_DEFAULT = 2.0        # seconds to wait between empty leases / overload re-checks (foreground + daemon)
RETAIN_DAYS_DEFAULT = 7.0       # terminal rows (done/failed) older than this are archived to a log + removed from the
#                                 live queue, so it never accumulates forever (recent ones stay for --queue review)
PURGE_CHUNK_DEFAULT = 2000      # purge deletes terminal rows in bounded chunks — each a SHORT txn that releases the
#                                 write lock between chunks, so a backlog purge never holds the lock for minutes or
#                                 fetches the whole match-set into memory (the 2.7GB-under-lock scan, measured 2026-10-08)
PURGE_MIN_INTERVAL_S_DEFAULT = 3600.0   # purge is O(terminal rows), leasing is O(batch) — so DECOUPLE them: run purge at
#                                 most once/hour, not every drain cycle (every 300s was the 4-min-CPU cause)
ARCHIVE_MAX_MB_DEFAULT = 64.0   # Rotate the live queue archive into retained compressed segments.
QUEUE_ACTIVE_ARCHIVE_MAX_BYTES = 1024 * 1024  # Maximum stable active archive size after each append.
QUEUE_MIGRATION_TIMEOUT_S = 30
_RESULT_CAP = 4000            # bytes of result JSON retained per row (audit/debug, not the whole payload)
QUEUE_PURGE_STAMP_KEY = "last_purge_ts"
_QUEUE_RESULT_GAP = "lane_queue_result_invalid_json"
QUEUE_STALE_DAYS_DEFAULT = 1.0  # hook classifications describe the triggering edit; after a day they are obsolete
QUEUE_MANAGER_IDLE_ROUNDS_DEFAULT = 1
QUEUE_MANAGER_MAX_ITERS_DEFAULT = 100
QUEUE_VACUUM_PAGES_DEFAULT = 8192
QUEUE_BLOCKED_RETENTION_DAYS_DEFAULT = 1.0
QUEUE_RECLAIM_MIN_FREE_PAGES_DEFAULT = 128
QUEUE_PROMPT_EXPIRED_MESSAGE = "prompt expired; resubmit"
QUEUE_MILLISECONDS_PER_SECOND = 1000
QUEUE_UPDATED_INSTANT_COLUMN = ("INTEGER GENERATED ALWAYS AS "
    "(unixepoch(updated_ts) * 1000 + CAST(substr(strftime('%f', updated_ts), 4, 3) AS INTEGER)) VIRTUAL")
QUEUE_LEASE_INSTANT_COLUMN = ("INTEGER GENERATED ALWAYS AS "
    "(unixepoch(lease_until) * 1000 + CAST(substr(strftime('%f', lease_until), 4, 3) AS INTEGER)) VIRTUAL")
QUEUE_BOUND_INSTANT_SQL = "(unixepoch(?) * 1000 + CAST(substr(strftime('%f', ?), 4, 3) AS INTEGER))"
QUEUE_RECLAIM_BUSY_TIMEOUT_MS = 100
QUEUE_RECLAIM_TIMEOUT_S_DEFAULT = 30.0
QUEUE_RECLAIM_PROGRESS_OPS = 1000
QUEUE_SIZE_LIMIT_BYTES_DEFAULT = 2 * 1024 * 1024 * 1024
QUEUE_FREELIST_RATIO_LIMIT_DEFAULT = 0.40
QUEUE_OLD_TERMINAL_LIMIT_DEFAULT = 0
TERMINAL_STATES = ("done", "failed", "retired")
QUEUE_ARCHIVE_COLUMNS = ("id", "intent", "task", "system", "reasoning", "priority", "state", "lease_until",
                         "attempts", "max_attempts", "worker", "result", "lane", "billed", "sla_class",
                         "deadline_ts", "defer_until", "parks", "fingerprint", "batch_handle", "batch_model",
                         "result_payload", "result_gap", "result_migrated", "terminal_reason", "terminal_ts",
                         "created_ts", "updated_ts", "gate_sig")

# Priority convention (higher drains first): a delegated task someone is WAITING on jumps ahead of a big backfill,
# so a 6k-item bulk enqueue never starves interactive work sharing the same queue.
PRIORITY_BULK = 0               # backfill — the default for a large enqueue_many / `--enqueue`
PRIORITY_INTERACTIVE = 10       # a `delegate(enqueue=True)` task the caller wants back soon


def _qcfg(name, default):
    """A numeric advisor.* queue knob, defaulted — every queue parameter is CONFIG, never a hardcoded magic number.
    Delegates to the ONE advisor-knob reader (config.advisor_num), coerced to the default's declared type (int or
    float), so there is no second copy of the read / None / bad-value logic (an explicit 0 is honored; a bad value →
    the default)."""
    return config.advisor_num(name, default)


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(dt):
    # UTC + timespec='seconds' → ISO strings sort lexicographically == chronologically, so lease-expiry can be a
    # plain string comparison (every timestamp this module writes uses THIS format, so the ordering is total).
    return dt.isoformat(timespec="seconds")


def _deadline_iso(sla_s):
    """An absolute SLA deadline (ISO ts) `sla_s` seconds from now, or None when no SLA is given — same ISO format as
    every other timestamp here, so the scheduler compares deadlines with a plain string ordering."""
    if sla_s is None:
        return None
    try:
        return _iso(_utcnow() + datetime.timedelta(seconds=float(sla_s)))
    except (TypeError, ValueError):
        return None


# The queue's connections are POOLED + tuned by the ONE shared implementation in config (pooled_ledger_conn /
# ledger_op / fresh_ledger_conn), keyed "lane_queue" — the per-op sqlite3.connect() dominated this write hot path
# (route_through_queue records every labelled call) and reuse is ~60x. These are thin, named delegations so the call
# sites + tests read `_queue_op` / `_queue_conn` / `_queue_db` locally while the pooling lives in ONE place.
_QUEUE_KEY = "lane_queue"


def _ensure_queue_schema(c):
    """Create the lane_queue table + its forward-only additive columns + the lease index (idempotent, cross-process
    safe). Every new connection runs the full ensure, including after same-file table drops."""
    c.execute("CREATE TABLE IF NOT EXISTS gate_queue_intent_binding ("
              "intent TEXT NOT NULL, sig TEXT NOT NULL, bound_at REAL NOT NULL, PRIMARY KEY(intent,sig))")
    c.execute("CREATE TABLE IF NOT EXISTS lane_queue_meta(key TEXT PRIMARY KEY, value TEXT)")
    c.execute("""CREATE TABLE IF NOT EXISTS lane_queue(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        intent TEXT NOT NULL, task TEXT, system TEXT, reasoning TEXT,
        priority INTEGER DEFAULT 0,
        state TEXT DEFAULT 'pending',        -- pending | leased | done | failed | retired
        lease_until TEXT, attempts INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 3,
        worker TEXT, result TEXT, lane TEXT, billed INTEGER DEFAULT 0,
        created_ts TEXT, updated_ts TEXT)""")
    queue_table_info = c.execute("PRAGMA table_info(lane_queue)").fetchall()
    task_column = next((column for column in queue_table_info if column[1] == "task"), None)
    if task_column and task_column[3]:
        _migrate_queue_task_to_nullable(c, queue_table_info)
    # FORWARD-ONLY additive migration for tables created before these columns existed: a queue item carries its
    # SERVICE CLASS ('realtime' | 'batch'), an absolute SLA DEADLINE, and PARKING state (defer_until = NOT leasable
    # until this ts, for capacity backpressure; parks = how many times deferred for saturation, bounded by MAX_PARKS,
    # distinct from failure `attempts`). SQLite has no ADD COLUMN IF NOT EXISTS; the repo pattern (bulkgate) is to
    # inspect metadata before ALTER so already-migrated scoped connections stay cheap. Keep the OperationalError
    # catch: concurrent connections can both observe a missing column before one adds it, and the second ALTER
    # then raises "duplicate column name". The metadata fast path must preserve that race-safe migration behavior.
    queue_existing_columns = {row[1] for row in c.execute("PRAGMA table_xinfo(lane_queue)")}
    for _col, _decl in (("sla_class", "TEXT DEFAULT 'batch'"), ("deadline_ts", "TEXT"),
                        ("defer_until", "TEXT"), ("parks", "INTEGER DEFAULT 0"),
                        ("fingerprint", "TEXT"), ("batch_handle", "TEXT"), ("batch_model", "TEXT"),
                        ("result_payload", "TEXT"), ("result_gap", "TEXT"), ("terminal_reason", "TEXT"),
                        ("terminal_ts", "TEXT"), ("gate_sig", "TEXT"),
                        ("result_migrated", "INTEGER DEFAULT 0"),
                        ("updated_utc_ms", QUEUE_UPDATED_INSTANT_COLUMN),
                        ("lease_utc_ms", QUEUE_LEASE_INSTANT_COLUMN)):
        if _col in queue_existing_columns:
            continue
        try:
            c.execute(f"ALTER TABLE lane_queue ADD COLUMN {_col} {_decl}")
        except sqlite3.OperationalError:
            if _col in {row[1] for row in c.execute("PRAGMA table_xinfo(lane_queue)")}:
                continue
            raise
    from .lane_queue_collection import ensure_queue_collection_schema
    ensure_queue_collection_schema(c)
    # index the lease hot-path (pick highest-priority oldest pending) so a deep backlog stays cheap to poll.
    if (not search_index_definitions_installed(c, QUEUE_SEARCH_INDEX_DEFINITIONS)
            and c.execute("SELECT 1 FROM lane_queue LIMIT 1").fetchone() is None):
        for search_index_name, search_index_sql in QUEUE_SEARCH_INDEX_DEFINITIONS:
            install_search_index_if_needed(c, search_index_name, search_index_sql)
    # index the PURGE path (terminal rows older than a cutoff). Without this, purge narrowed by state then SCANNED
    # every terminal row comparing updated_ts — on 137k terminal rows in a 2.7GB table that read most of the file
    # under the write lock every drain cycle (measured 2026-10-08). (state, updated_ts) makes it a bounded range scan.
    c.execute("CREATE INDEX IF NOT EXISTS lane_queue_purge ON lane_queue(state, updated_ts)")
    c.execute("CREATE INDEX IF NOT EXISTS lane_queue_blocked_expiry ON lane_queue(state, updated_utc_ms)")
    c.execute("CREATE INDEX IF NOT EXISTS lane_queue_terminal_retention ON lane_queue(state, terminal_ts)")
    # Index content-addressed coalescing for enqueue and settle.
    c.execute("CREATE INDEX IF NOT EXISTS lane_queue_fingerprint ON lane_queue(fingerprint)")
    # The migration predicate must stay indexed: scoped readers ensure this schema on every open.
    # Retain the predicate rather than a process/file marker so late legacy rows are still repaired.
    from ...schema_indexes import ensure_ordered_index_coverage
    ensure_ordered_index_coverage(c, "lane_queue", ("result_migrated",))
    for rid, payload in c.execute("SELECT id,result FROM lane_queue WHERE result_migrated=0").fetchall():
        parsed = _decode_queue_audit(rid, payload)
        c.execute("UPDATE lane_queue SET batch_handle=?,batch_model=?,result_payload=?,"
                  "lane=COALESCE(lane,?),result_gap=?,result_migrated=1 WHERE id=? AND result_migrated=0",
                  (parsed.get("batch"), parsed.get("batch_model"), payload, parsed.get("lane"),
                   parsed.get("_gap"), rid))


def _migrate_queue_task_to_nullable(queue_connection, queue_table_info):
    """Rebuild the legacy table once so archived terminal payloads can be represented by SQL NULL."""
    legacy_table = "lane_queue_task_not_null_legacy"
    queue_connection.execute(f"ALTER TABLE lane_queue RENAME TO {legacy_table}")
    queue_connection.execute("""CREATE TABLE lane_queue(
        id INTEGER PRIMARY KEY AUTOINCREMENT, intent TEXT NOT NULL, task TEXT, system TEXT, reasoning TEXT,
        priority INTEGER DEFAULT 0, state TEXT DEFAULT 'pending', lease_until TEXT,
        attempts INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 3, worker TEXT, result TEXT, lane TEXT,
        billed INTEGER DEFAULT 0, created_ts TEXT, updated_ts TEXT, sla_class TEXT DEFAULT 'batch',
        deadline_ts TEXT, defer_until TEXT, parks INTEGER DEFAULT 0, fingerprint TEXT, batch_handle TEXT,
        batch_model TEXT, result_payload TEXT, result_gap TEXT, result_migrated INTEGER DEFAULT 0,
        terminal_reason TEXT, terminal_ts TEXT, gate_sig TEXT)""")
    source_columns = [column[1] for column in queue_table_info]
    destination_columns = source_columns + (["terminal_ts"] if "terminal_ts" not in source_columns else [])
    source_expressions = source_columns + (["CASE WHEN state IN ('done','failed','retired') THEN updated_ts END"]
                                           if "terminal_ts" not in source_columns else [])
    queue_connection.execute(
        f"INSERT INTO lane_queue({','.join(destination_columns)}) SELECT {','.join(source_expressions)} "
        f"FROM {legacy_table}")
    queue_connection.execute(f"DROP TABLE {legacy_table}")


def _decode_queue_audit(row_id, payload):
    """Corrupt legacy evidence is a named, counted gap, never a successful empty result."""
    try:
        parsed = json.loads(payload) if payload else {}
        if not isinstance(parsed, dict):
            raise ValueError("queue result must be an object")
        return parsed
    except (ValueError, TypeError):
        logging.getLogger(__name__).warning("%s row=%s", _QUEUE_RESULT_GAP, row_id)
        return {"_gap": _QUEUE_RESULT_GAP, "_row_id": row_id}


def _queue_result_gap_count():
    """Derive affected-row count from durable evidence, never from process read history."""
    with _queue_op() as c:
        return c.execute("SELECT COUNT(*) FROM lane_queue WHERE result_gap IS NOT NULL OR "
                         "(result IS NOT NULL AND NOT json_valid(result)) OR "
                         "CASE WHEN json_valid(result) THEN json_extract(result,'$._truncated')=1 ELSE 0 END").fetchone()[0]


def _queue_result_storage(result):
    """Validate bounded audit before entering best-effort DB handling; retain the entire answer."""
    audit = _serialize_queue_audit(result)
    assert isinstance(json.loads(audit), dict), "lane queue audit must be a JSON object"
    return audit, json.dumps(result), result.get("batch"), result.get("batch_model")


def _read_queue_result(row_id, audit, payload, recorded_gap):
    """Expose audit gaps explicitly while recovering full answer evidence independently."""
    parsed = _decode_queue_audit(row_id, audit)
    answer = _decode_queue_audit(row_id, payload) if payload else {}
    answer.update(parsed)
    if recorded_gap:
        answer.update({"_gap": recorded_gap, "_row_id": row_id})
    return answer


def _serialize_queue_audit(result):
    """Bound audit storage structurally; executable control and answer text live separately."""
    payload = json.dumps(result)
    size = len(payload.encode("utf-8"))
    if size > _RESULT_CAP:
        payload = json.dumps({"_truncated": True, "_orig_bytes": size})
    assert json.loads(payload) is not None, "lane queue audit must be valid JSON"
    return payload


def _fingerprint(intent, task, system=None, reasoning=None):
    """Content-address of the RESULT-DETERMINING inputs — the queue's dedup key. A stable SHA-256 of
    (intent, task, system, reasoning): the fields that determine the rendered prompt, hence the answer. This is the
    'plan fingerprint' — HASHING a fixed set of fields (parsing/addressing), NOT a judgement about meaning, so a hash
    is the correct tool here (two byte-identical prompts ARE the same work; the model/lane is chosen at drain time and
    is deliberately NOT in the key — the caller wants the task answered, not a specific lane's answer). Length-prefixes
    each field so no delimiter collision can make distinct inputs hash equal. $0, pure."""
    import hashlib
    h = hashlib.sha256()
    for p in (intent or "", task or "", system or "", reasoning or ""):
        b = str(p).encode("utf-8", "surrogatepass")
        h.update(str(len(b)).encode())
        h.update(b":")
        h.update(b)
        h.update(b"|")
    return h.hexdigest()


def _queue_conn():
    """This thread's pooled, tuned, schema-ensured queue connection (reused; see config.pooled_ledger_conn). Opens the
    queue's OWN file (config.lane_queue_db_path()), NOT the spend.db money ledger — see lane_queue_db_path for why."""
    return config.pooled_ledger_conn(_QUEUE_KEY, _ensure_queue_schema, path=config.lane_queue_db_path())


def _reset_queue_conn():
    """Drop this thread's pooled queue connection (self-heal after an error); see config.reset_ledger_conn."""
    config.reset_ledger_conn(_QUEUE_KEY)
    from ...ledger_writer import exclusive_ledger_writer_connection
    with exclusive_ledger_writer_connection(config.lane_queue_db_path()) as connection:
        schema_keys = getattr(connection, "_ledger_writer_schema_keys", None)
        if schema_keys is not None:
            schema_keys.discard(_QUEUE_KEY)


@contextlib.contextmanager
def _queue_op():
    """Reserve the queue database owner for one committed, rollback-safe operation."""
    from ...ledger_writer import exclusive_ledger_writer_connection
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_request_scope as ledger_request_scope
    queue_path = config.lane_queue_db_path()
    try:
        with ledger_request_scope(deadline_s=config.LEDGER_WRITE_TIMEOUT_S), exclusive_ledger_writer_connection(queue_path):
            with config.ledger_op(_QUEUE_KEY, _ensure_queue_schema, path=queue_path) as connection:
                yield connection
    except BaseException:
        # A caller may also hold a legacy read lease. Discard that thread's
        # cached handle after a failed operation, while retaining the rolled-back
        # owner for the next serialized mutation.
        config.reset_ledger_conn(_QUEUE_KEY)
        raise


def _queue_db():
    """A FRESH, closeable queue connection for EXTERNAL/one-off use (a test's manual setup, a CLI) — never the pooled
    connection, so closing it can't corrupt the pool. The hot internal path uses `_queue_op()` / `_queue_conn()`. See
    config.fresh_ledger_conn."""
    return config.fresh_ledger_conn(_ensure_queue_schema, path=config.lane_queue_db_path())


def _queue_readonly_preview_connection():
    """Fresh read-only connection for dry-run/operator previews; never tunes or ensures schema."""
    queue_uri = pathlib.Path(config.lane_queue_db_path()).expanduser().resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(queue_uri, uri=True)


def migrate_from_ledger():
    """ONE-TIME move of the queue out of the spend.db money ledger into its own lane_queue.db (see
    config.lane_queue_db_path). Copies the NON-TERMINAL rows (pending/leased — the live work) and DROPs the old
    `lane_queue` table from the ledger, reclaiming its pages (every .backup snapshot + the B2 backup copy only used
    pages, so they shrink immediately; the live ledger file reuses the freed pages over time or on a later VACUUM).

    Terminal rows (done/failed) are NOT re-imported — they are the archival backlog purge() discards; migrating 137k
    of them would just recreate the bloat. `id` is NOT copied (the new db assigns fresh ids; a migrated leased row's
    stale lease simply expires and it is re-leased). Idempotent + re-runnable: once the ledger has no lane_queue table
    it is a no-op. Run with the drain DISABLED and AFTER the long-lived writers are on this code (so none recreates the
    table in the ledger via _ensure_queue_schema). Returns {moved, dropped, note} or {error}. Never raises."""
    import contextlib
    ledger = config.db_path()
    if ledger == config.lane_queue_db_path():
        return {"moved": 0, "dropped": False, "note": "queue db IS the ledger (no separate path configured) — nothing to move"}
    try:
        with contextlib.closing(config.open_ledger_connection(ledger, timeout=QUEUE_MIGRATION_TIMEOUT_S)) as lc:
            lc.execute(f"PRAGMA busy_timeout={QUEUE_MIGRATION_TIMEOUT_S * 1000}")
            if not lc.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lane_queue'").fetchone():
                return {"moved": 0, "dropped": False, "note": "ledger has no lane_queue table (already migrated)"}
            src_cols = [r[1] for r in lc.execute("PRAGMA table_info(lane_queue)")]
            live = lc.execute("SELECT %s FROM lane_queue WHERE state NOT IN ('done','failed') ORDER BY id"
                              % ",".join(src_cols)).fetchall()
        moved = 0
        if live:
            source_identity = str(pathlib.Path(ledger).expanduser().resolve())
            with _queue_op() as c:                               # ensures the new-db schema, then inserts
                c.execute("CREATE TABLE IF NOT EXISTS lane_queue_migration_identity ("
                          "source TEXT NOT NULL, source_id INTEGER NOT NULL, destination_id INTEGER NOT NULL, "
                          "PRIMARY KEY(source,source_id))")
                dst_cols = {r[1] for r in c.execute("PRAGMA table_info(lane_queue)")}
                use = [col for col in src_cols if col in dst_cols and col != "id"]   # fresh ids in the new db
                idx = [src_cols.index(col) for col in use]
                for row in live:
                    source_id = row[src_cols.index("id")]
                    values = [row[i] for i in idx]
                    mapped = c.execute("SELECT destination_id FROM lane_queue_migration_identity "
                                       "WHERE source=? AND source_id=?", (source_identity, source_id)).fetchone()
                    if mapped:
                        actual = c.execute("SELECT %s FROM lane_queue WHERE id=?" % ",".join(use), mapped).fetchone()
                        if actual != tuple(values):
                            raise RuntimeError("queue_migration_destination_mismatch")
                        continue
                    inserted = c.execute("INSERT INTO lane_queue (%s) VALUES (%s)" %
                                         (",".join(use), ",".join("?" * len(use))), values)
                    c.execute("INSERT INTO lane_queue_migration_identity VALUES (?,?,?)",
                              (source_identity, source_id, inserted.lastrowid))
                    moved += 1
        from ...ledger_writer import run_ledger_write, current_ledger_writer_connection

        def drop_migrated_ledger_queue_table():
            source = current_ledger_writer_connection(ledger)
            source.execute("BEGIN IMMEDIATE")
            current = source.execute("SELECT %s FROM lane_queue WHERE state NOT IN ('done','failed') ORDER BY id"
                                     % ",".join(src_cols)).fetchall()
            if current != live:
                raise RuntimeError("queue_migration_source_changed")
            source.execute("DROP TABLE lane_queue")

        run_ledger_write(drop_migrated_ledger_queue_table, path=ledger)
        return {"moved": moved, "dropped": True,
                "note": "copied %d live row(s) to lane_queue.db; dropped lane_queue from the ledger" % moved}
    except Exception as e:
        return {"moved": 0, "dropped": False, "error": str(e)[:160]}


def optimize_queue_db():
    """Run `PRAGMA optimize` (refresh the query planner's stats) on the pooled connection. Called PERIODICALLY — at the
    end of a foreground drain — NOT per op: optimize can run ANALYZE, so on a per-op connection it would ADD cost, the
    opposite of the tuning goal. $0, best-effort, never raises."""
    try:
        with _queue_op() as connection:
            connection.execute("PRAGMA optimize")
    except Exception:
        pass


def bind_queue_intent_gate(intent, gate_sig):
    """Bind an intent to a freshly evaluated call-class signature."""
    from ..admission import admission_accessors as bulkgate
    if not intent or not gate_sig:
        raise _queue_gate_exception()("Queue gate binding requires an intent and call-class signature")
    status = bulkgate.resolve_gate_status(gate_sig)
    if not status["fresh"]:
        raise _queue_gate_exception()("Cannot bind queue intent %r to an unproven signature: %s" %
                                   (intent, status.get("reason")))
    with _queue_op() as connection:
        # This queue metadata instant is persisted.
        connection.execute("INSERT OR REPLACE INTO gate_queue_intent_binding(intent,sig,bound_at) VALUES (?,?,?)",
                           (intent, gate_sig, time.time()))
        connection.commit()


def queue_intent_gate_bound(intent, gate_sig):
    """Return whether the producer explicitly associated this signature with this intent."""
    with _queue_op() as connection:
        return connection.execute("SELECT 1 FROM gate_queue_intent_binding WHERE intent=? AND sig=?",
                                  (intent, gate_sig)).fetchone() is not None


def _queue_bound_intents_for_signature(gate_sig):
    """Read all intent bindings for a signature together for one receipt render."""
    with contextlib.closing(_queue_readonly_preview_connection()) as connection:
        rows = connection.execute("SELECT intent FROM gate_queue_intent_binding WHERE sig=?", (gate_sig,))
        return {row[0] for row in rows.fetchall()}


def _queue_gate_exception():
    from ..admission import admission_accessors
    return admission_accessors.resolve_GateBlocked()


def _require_queue_gate(intent, gate_sig, count):
    """Require fresh call-class proof, even for one queued item (items can accumulate)."""
    from ..admission import admission_accessors as bulkgate
    status = bulkgate.resolve_gate_status(gate_sig) if gate_sig else {"fresh": False, "reason": "missing gate signature"}
    if status["fresh"] and not queue_intent_gate_bound(intent, gate_sig):
        status = {"fresh": False, "reason": "signature is not bound to this intent"}
    if not status["fresh"]:
        bulkgate.resolve__log_block(gate_sig or "lane-queue", "lanes", count, 0, "blocked")
        raise _queue_gate_exception()("Queue intent %r refused: %s; establish estimate, test and eval before enqueue" %
                                   (intent, status.get("reason")))


class QueueOwnedRowId(int):
    """An integer row identifier carrying the lease captured at acquisition."""
    def __new__(cls, value, worker, lease_until):
        instance = super().__new__(cls, value)
        instance.worker = worker
        instance.lease_until = lease_until
        return instance


def report_queue_lease_loss(row_id):
    """Surface a rejected stale worker write."""
    print("[spendguard] queue lost lease for row %s" % row_id, file=sys.stderr, flush=True)


def queue_claim_still_owned(claim):
    """Distinguish a failed settlement from a lease transferred to another worker."""
    deadline = claim.get("lease_until")
    with _queue_op() as connection:
        row = connection.execute("SELECT worker,lease_utc_ms=" + QUEUE_BOUND_INSTANT_SQL
                                 + " FROM lane_queue WHERE id=? AND state='leased'",
                                 (deadline, deadline, claim["id"])).fetchone()
    return bool(row and claim.get("worker") is not None and row[0] == claim["worker"] and row[1])


def recheck_queue_offload_rows(intent, rows):
    """Read queue-backed requests afresh; leave independent requests untouched."""
    accepted, refused = [], []
    with _queue_op() as connection:
        for request in rows:
            lease_bound = request.get("lease_until")
            row = connection.execute("SELECT state,intent,task,system,worker,lease_utc_ms="
                                     + QUEUE_BOUND_INSTANT_SQL + " FROM lane_queue WHERE id=?",
                                     (lease_bound, lease_bound, request["id"])).fetchone()
            if row is None and request.get("worker") is not None:
                refused.append({"id": request["id"], "reason": "lost_lease"})
            elif row is None:
                accepted.append(request)
            elif row[0] not in ("leased", "admitted", "queued_batch"):
                refused.append({"id": request["id"], "reason": row[0]})
            elif row[1] != intent:
                refused.append({"id": request["id"], "reason": "intent_mismatch"})
            elif request.get("worker") is None or request.get("worker") != row[4] or not row[5]:
                refused.append({"id": request["id"], "reason": "lost_lease"})
            elif not row[2]:
                refused.append({"id": request["id"], "reason": "empty_body"})
            else:
                accepted.append({**request, "task": row[2], "system": row[3]})
    return accepted, refused


def submit_queue_offload_with_refusals(submit_checked, intent, rows, batch_model, refused, **options):
    """Keep refusal details alongside results for the remaining requests."""
    if not rows:
        return {"batch_id": None, "marked": 0, "error": "no eligible rows", "refused": refused}
    outcome = submit_checked(intent, rows, batch_model, **options)
    outcome["refused"] = refused
    return outcome


def queue_offload_shard_size(requested, minimum, count):
    """Select a shard size that respects the bulk resilience minimum."""
    return minimum - 1 if requested is None and minimum > 1 and count >= minimum else requested


def queue_offload_owned_ids(rows):
    """Carry the captured ownership through the integer batch marking API."""
    return [QueueOwnedRowId(row["id"], row["worker"], row["lease_until"])
            if row.get("worker") is not None else row["id"] for row in rows]


def _record_blocked_queue_rows(rows):
    """Quarantine invalid leased rows once, preserving them for operator inspection."""
    now = _iso(_utcnow())
    changed = 0
    with _queue_op() as connection:
        for row in rows:
            cursor = connection.execute("UPDATE lane_queue SET state='gate_blocked', terminal_reason='gate_blocked', "
                "lease_until=NULL,worker=NULL,updated_ts=? WHERE id=? AND state='leased' AND worker=? AND lease_utc_ms=" + QUEUE_BOUND_INSTANT_SQL,
                (now, row["id"], row.get("worker"), row.get("lease_until"), row.get("lease_until")))
            changed += cursor.rowcount
            if not cursor.rowcount:
                report_queue_lease_loss(row["id"])
        connection.commit()
    return changed


# A row with no gate signature records a call its own process makes: enqueueing work always requires a signature.
# Nothing else may run such a row, so it only ever ends as done or failed, never as pending.
QUEUE_UNSIGNED_ROW_SQL = "(gate_sig IS NULL OR gate_sig='')"
QUEUE_DIRECT_CALL_BLOCK_REASON = "no gate signature: direct-call record"
QUEUE_DIRECT_CALL_OWNER_GONE = "direct_call_owner_gone"
QUEUE_GATE_REFUSED_EARLIER_REASON = "refused by the gate when it was drained; its signature is fresh now"


def _direct_call_failure_reason(result):
    """Name why a direct call's record failed: the recorded error class, else the runner's reason or outcome."""
    if result.get("_free_hold_owner_finished"):
        return "free_hold_finished:" + str(result.get("outcome") or result.get("reason") or "unknown")
    if result.get("reason") == QUEUE_AMBIGUOUS_ADMISSION:
        return QUEUE_AMBIGUOUS_ADMISSION
    return "direct_call_failed:" + str(result.get("error_type") or result.get("reason")
                                       or result.get("outcome") or "unclassified")


def _failed_queue_row_reason(result, *, direct_call, admitted, saturated, hold_owner_finished, retryable):
    """Name the terminal reason of a row that settles as failed."""
    if direct_call:
        return _direct_call_failure_reason(result)
    if admitted:
        return result.get("reason") or QUEUE_AMBIGUOUS_ADMISSION
    if result.get("reason") == QUEUE_AMBIGUOUS_ADMISSION:
        return QUEUE_AMBIGUOUS_ADMISSION
    if saturated:
        return "parking_limit_or_deadline"
    if result.get("shape_miss") or result.get("reason") == "shape_miss":
        return "shape_miss"
    if (result.get("status_code") == 400
            and result.get("error_code") in _execution_accessors.UNSERVABLE_MODEL_ERROR_CODES):
        return "unservable_model"
    if hold_owner_finished:
        return "free_hold_finished:" + str(result.get("outcome") or result.get("reason") or "unknown")
    if result.get("outcome") is None or retryable:
        return "retry_budget_exhausted"
    return "non_retryable:" + str(result.get("outcome"))


def _queue_row_gate_refusal(intent, signature, state, status_by_signature, bindings):
    """Return why the gate holds this row back, or None when nothing does. Reads each signature once per caller."""
    from ..admission import admission_accessors as bulkgate
    if not signature:
        return None if state == "leased" else QUEUE_DIRECT_CALL_BLOCK_REASON   # leased: its caller is making the call
    if signature not in status_by_signature:
        status_by_signature[signature] = bulkgate.resolve_gate_status(signature, readonly=True)
    status = status_by_signature[signature]
    if not status["fresh"]:
        return status.get("reason") or "gate refused this signature"
    if signature not in bindings:
        bindings[signature] = _queue_bound_intents_for_signature(signature)
    if intent not in bindings[signature]:
        return "signature is not bound to this intent"
    return QUEUE_GATE_REFUSED_EARLIER_REASON if state == "gate_blocked" else None


def queue_gate_blocked_summary():
    """Return blocked live and quarantined work grouped by intent and reason, with the oldest timestamp.

    `reauthorizable` is false for direct-call records: no caller waits for them, so no signature may make them run."""
    with contextlib.closing(_queue_readonly_preview_connection()) as connection:
        rows = connection.execute("SELECT intent,gate_sig,state,COUNT(*),MIN(created_ts), defer_until FROM lane_queue "
                                  + QUEUE_STATUS_SCAN_HINT_SQL + " "
                                  "WHERE state IN ('pending','leased','gate_blocked') "
                                  "GROUP BY intent,gate_sig,state,defer_until "
                                  "ORDER BY intent,gate_sig,state,defer_until").fetchall()
    grouped = {}
    status_by_signature = {}
    bindings = {}
    now = _iso(_utcnow())
    for intent, signature, state, count, oldest, defer_until in rows:
        reason = _queue_row_gate_refusal(intent, signature, state, status_by_signature, bindings)
        if reason is None:
            continue
        entry = grouped.setdefault((intent, reason), {"intent": intent, "count": 0, "oldest_ts": oldest,
                                                      "reason": reason, "reauthorizable": bool(signature)})
        entry["count"] += count
        entry["reauthorizable"] = entry["reauthorizable"] and bool(signature)
        entry[state] = entry.get(state, 0) + count
        entry["parked_pending"] = entry.get("parked_pending", 0) + (count if state == "pending" and defer_until and defer_until > now else 0)
        if oldest and (not entry["oldest_ts"] or oldest < entry["oldest_ts"]):
            entry["oldest_ts"] = oldest
    return list(grouped.values())


def reauthorize_queue_intent(intent, gate_sig):
    """Attach a freshly proved call-class signature and requeue quarantined work for an intent.

    Only signed rows are queued work; a direct-call record stays quarantined because nobody waits for its answer."""
    _require_queue_gate(intent, gate_sig, 1)
    with _queue_op() as connection:
        expired = connection.execute("SELECT COUNT(*) FROM lane_queue WHERE intent=? AND state='prompt_expired'", (intent,)).fetchone()[0]
        cursor = connection.execute("UPDATE lane_queue SET gate_sig=?,state='pending',terminal_reason=NULL, "
                                    "attempts=MAX(0,attempts-1),updated_ts=? "
                                    "WHERE intent=? AND state='gate_blocked' AND NOT " + QUEUE_UNSIGNED_ROW_SQL,
                                    (gate_sig, _iso(_utcnow()), intent))
        connection.commit()
        released = cursor.rowcount
    if expired:
        raise ValueError(f"{QUEUE_PROMPT_EXPIRED_MESSAGE}; {expired} expired, {released} released")
    return released


def enqueue(intent, task, system=None, reasoning=None, priority=0, max_attempts=None,
            sla_class="batch", deadline_ts=None, dedup=True, gate_sig=None):
    """Append ONE gated task without running it: work is accepted at any utilization and
    sits `pending` until a drainer has lane capacity. Returns a plain row id, or None for a transient sqlite operational
    failure; other errors propagate. `dedup` (default True): see enqueue_many — identical work is coalesced instead
    of re-bought."""
    return (enqueue_many(intent, [task], system=system, reasoning=reasoning, priority=priority,
                         max_attempts=max_attempts, sla_class=sla_class, deadline_ts=deadline_ts, dedup=dedup, gate_sig=gate_sig)
            or [None])[0]


def _degrade_transient_lane_queue_write_error(operation, error):
    """Log a transient sqlite write failure; propagate every guard, deliberate stop, and programming error."""
    from ... import provider_tokens as _pt
    if _pt._stop_or_locked(error) or not isinstance(error, sqlite3.OperationalError):
        raise error
    import sys as _sys
    print("[spendguard] lane_queue.%s: transient DB error (%s: %s) — returning [] so the caller degrades "
          "HONESTLY (never silent empty data)." % (operation, type(error).__name__, str(error)),
          file=_sys.stderr, flush=True)


def enqueue_many(intent, tasks, system=None, reasoning=None, priority=0, max_attempts=None,
                 sla_class="batch", deadline_ts=None, dedup=True, gate_sig=None):
    """Enqueue tasks and return plain row identifiers."""
    claims = enqueue_queue_claims(intent, tasks, system, reasoning, priority, max_attempts,
                                  sla_class, deadline_ts, dedup, gate_sig=gate_sig, _plain_submitter=True)
    return [claim["id"] for claim in claims]


def enqueue_queue_claims(intent, tasks, system=None, reasoning=None, priority=0, max_attempts=None,
                         sla_class="batch", deadline_ts=None, dedup=True, gate_sig=None, _plain_submitter=False):
    """Append many tasks of ONE intent in a single transaction (a 6k-item backfill is one commit). `sla_class`
    ('realtime' | 'batch') and `deadline_ts` (absolute ISO SLA deadline, or None) are stamped on every row so the
    scheduler/drain can serve tight-deadline realtime work first within capacity. Returns the row ids in order; empty
    input or a transient sqlite OperationalError returns [] (the latter with a loud stderr diagnostic). Guard,
    deliberate-stop, lock, and programming errors propagate.

    Identical tasks coalesce while their row remains in the queue. A caller requesting independent
    repeats can pass dedup=False. Returned claims remain 1:1 with tasks; each has its own claim token."""
    tasks = [t for t in (tasks or []) if t is not None]
    if not intent or not tasks:
        return []
    _require_queue_gate(intent, gate_sig, len(tasks))
    maxa = int(max_attempts if max_attempts is not None else _qcfg("queue_max_attempts", MAX_ATTEMPTS_DEFAULT))
    now = _utcnow().isoformat()
    try:
        with _queue_op() as c:
            cur = c.cursor()
            ids = []
            seen_fp = {}                              # fingerprint -> id already inserted/matched in THIS call (intra-batch dedup)
            for t in tasks:
                fp = _fingerprint(intent, t, system, reasoning)
                from .lane_queue_collection import append_queue_claim
                if dedup:
                    row = seen_fp.get(fp)
                    if row is None:
                        # Prefer a completed row over in-flight work; both retain their submitter claims.
                        row = cur.execute(
                            "SELECT id,state,claim_tokens,has_plain_submitter FROM lane_queue INDEXED BY lane_queue_fingerprint WHERE fingerprint=? AND state IN ('pending','leased','admitted','queued_batch','done') AND gate_sig=? "
                            "ORDER BY (state='done') DESC, id ASC LIMIT 1", (fp, gate_sig)).fetchone()
                    if row is not None:
                        hit, state, stored_claims, has_plain = row
                        if _plain_submitter:
                            if not has_plain:
                                cur.execute("UPDATE lane_queue SET has_plain_submitter=1 WHERE id=?", (hit,))
                            has_plain = True
                            ids.append({"id": hit})
                        else:
                            claim, stored_claims = append_queue_claim(cur, hit, state, stored_claims, has_plain)
                            ids.append(claim)
                        seen_fp[fp] = (hit, state, stored_claims, has_plain)
                        continue
                token = None if _plain_submitter else uuid.uuid4().hex
                claims = None if _plain_submitter else json.dumps({"legacy": False, "tokens": {token: False},
                                     "submitted": {token: _utcnow().isoformat()}, "inflight_joins": 0})
                cur.execute("INSERT INTO lane_queue(intent,task,system,reasoning,priority,state,attempts,"
                            "max_attempts,sla_class,deadline_ts,fingerprint,created_ts,updated_ts,gate_sig,claim_tokens,has_plain_submitter) "
                            "VALUES(?,?,?,?,?, 'pending', 0, ?,?,?,?,?,?,?,?,?)",
                            (intent, t, system, reasoning, int(priority), maxa, sla_class, deadline_ts, fp, now, now, gate_sig, claims, int(_plain_submitter)))
                seen_fp[fp] = (cur.lastrowid, "pending", claims, _plain_submitter)
                ids.append({"id": cur.lastrowid} if _plain_submitter else {"id": cur.lastrowid, "claim_token": token})
            c.commit()
            return ids
    except Exception as error:
        _degrade_transient_lane_queue_write_error("enqueue_many", error)
        return []


def dedup_pending_against_done(chunk=5000):
    """CONSUMER-SIDE content-addressed dedup, enforced by the DRAIN (which always runs current code) so it holds even
    when the ENQUEUER runs OLDER code that inserts NULL-fingerprint rows bypassing enqueue-time dedup. Measured
    2026-10-10: 371 pending rows were all NULL-fp, enqueued post-restart by long-lived pre-0.12.16 processes in other
    venvs (honestreview, 7thsense) — so enqueue-time dedup alone could not close the re-buy; 11 already duplicated a
    done result. The fix does not depend on every enqueuer rolling: the fingerprint is computable from the row's OWN
    stored columns, so the drain re-derives it and dedups at the point of spend. Two steps, both $0, no LLM:
      1) BACKFILL — compute each NULL-fingerprint row's fingerprint from (intent, task, system, reasoning) and store it
         (bounded chunks → short write txns), so dedup/coalescing can address it;
      2) SETTLE-FROM-DONE — settle any PENDING row whose fingerprint already has a completed DONE result FROM that
         result (state=done, lane='content-addressed-dedup', billed=0) instead of re-executing it on drain.
    Returns {fingerprinted, settled}. Best-effort — a dedup hiccup must never block draining; a deliberate spend/lock
    stop still propagates."""
    fingerprinted = settled = 0
    try:
        # 1) BACKFILL null fingerprints from each row's own columns, in bounded chunks (short write txns)
        while True:
            with _queue_op() as c:
                rows = c.execute("SELECT id, intent, task, system, reasoning FROM lane_queue "
                                 "WHERE fingerprint IS NULL ORDER BY id LIMIT ?", (int(chunk),)).fetchall()
                if not rows:
                    break
                c.executemany("UPDATE lane_queue SET fingerprint=? WHERE id=?",
                              [(_fingerprint(r[1], r[2], r[3], r[4]), r[0]) for r in rows])
                c.commit()
                fingerprinted += len(rows)
            if len(rows) < int(chunk):
                break
        # 2) SETTLE every PENDING row whose fingerprint already has a DONE result — from that result, $0. One set-wise
        #    UPDATE with a correlated subquery (fingerprint is indexed), so a deep backlog stays cheap.
        now = _iso(_utcnow())
        with _queue_op() as c:
            cur = c.execute(
                "UPDATE lane_queue SET "
                "  result=(SELECT d.result FROM lane_queue d INDEXED BY lane_queue_fingerprint WHERE d.fingerprint=lane_queue.fingerprint "
                "          AND d.state='done' AND d.result IS NOT NULL AND d.result!='' ORDER BY d.id LIMIT 1), "
                "  state='done', lane='content-addressed-dedup', billed=0, lease_until=NULL, defer_until=NULL, "
                "  terminal_reason='content_addressed_dedup',terminal_ts=?,updated_ts=? "
                "WHERE state='pending' AND fingerprint IS NOT NULL AND EXISTS ("
                "  SELECT 1 FROM lane_queue d INDEXED BY lane_queue_fingerprint WHERE d.fingerprint=lane_queue.fingerprint AND d.state='done' "
                          "          AND d.result IS NOT NULL AND d.result!='')", (now, now))
            settled = cur.rowcount
            c.commit()
    except Exception as _e:
        from ... import provider_tokens as _pt                  # CANONICAL stop-or-locked predicate (same as settle)
        if _pt._stop_or_locked(_e):
            raise                                             # spend refusal / ledger LOCK propagates — never swallowed
    return {"fingerprinted": fingerprinted, "settled": settled}


def _roll_back_open_queue_transaction(connection):
    """Undo a failed queue write without hiding the error that broke it.

    SQLite ends the transaction itself on some failures (a full disk, an I/O error), and a second rollback then
    raises. The caller re-raises its own error, so a rollback that fails is only reported here; `_queue_op` drops
    the connection after any error."""
    if not connection.in_transaction:
        return
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error as rollback_error:
        print(f"[spendguard] lane_queue: rollback failed too ({type(rollback_error).__name__}: {rollback_error})",
              file=sys.stderr)


def reclaim_expired_leases(connection=None, now=None):
    """Reclaim every expired lease using the queue's single retry-budget rule.

    A direct-call record (no gate signature) has no owner left once its lease expires, so it fails at once
    (it has no attempt left to spend, so `failed_exhausted` counts it; its row states the owner-gone reason).

    When ``connection`` is supplied, its caller already owns the write transaction (the claim path uses this form),
    so reclaim and claim remain atomic.  Otherwise this function takes the same queue write lock itself.  Returns
    counts by outcome; failures are named rather than raised into a queue caller.
    """
    from spendguard.store.spend_search.ledger_read_accessors import resolve_normalize_ledger_time_bound as normalize_ledger_time_bound, resolve_bind_ledger_time_bound as bind_ledger_time_bound
    now = now if now is not None and now != "" else _iso(_utcnow())
    lease_cutoff = normalize_ledger_time_bound(now, "now", "<")
    now = normalize_ledger_time_bound(now, "now", "<=")

    def _reclaim_locked(active_connection):
        admitted_failed = active_connection.execute(
            "UPDATE lane_queue SET state='failed', terminal_reason=?,terminal_ts=?,updated_ts=? "
            "WHERE state='admitted' AND lease_until<?",
            (QUEUE_AMBIGUOUS_ADMISSION, now, now, bind_ledger_time_bound(lease_cutoff))).rowcount
        failed = active_connection.execute(
            "UPDATE lane_queue SET state='failed', terminal_ts=?,updated_ts=?,terminal_reason=CASE WHEN " + QUEUE_UNSIGNED_ROW_SQL
            + " THEN ? ELSE 'retry_budget_exhausted' END "
            "WHERE state='leased' AND lease_until<? AND (attempts>=max_attempts OR " + QUEUE_UNSIGNED_ROW_SQL + ")",
            (now, now, QUEUE_DIRECT_CALL_OWNER_GONE, bind_ledger_time_bound(lease_cutoff))).rowcount
        pending = active_connection.execute(
            "UPDATE lane_queue SET state='pending', worker=NULL, updated_ts=? "
            "WHERE state='leased' AND lease_until<? AND attempts<max_attempts", (now, bind_ledger_time_bound(lease_cutoff))).rowcount
        result = {"reclaimed_to_pending": pending, "failed_exhausted": failed}
        if admitted_failed:
            result["failed_after_admission"] = admitted_failed
        return result

    if connection is not None:
        return _reclaim_locked(connection)
    try:
        with _queue_op() as queue_connection:
            queue_connection.execute("BEGIN IMMEDIATE")
            try:
                result = _reclaim_locked(queue_connection)
                queue_connection.execute("COMMIT")
                return result
            except Exception:
                _roll_back_open_queue_transaction(queue_connection)
                raise
    except Exception as error:
        return {"reclaimed_to_pending": 0, "failed_exhausted": 0, "error": str(error)[:120]}


# A lease token is written to the database and then to the claim that carries it; both writers hold this lock so
# an admission never presents a token the heartbeat has just replaced.
_queue_lease_token_lock = threading.Lock()


def renew_queue_claim_leases(claims, lease_s=None):
    """Extend owned leases atomically, updating the tokens used for settlement."""
    duration = float(lease_s if lease_s is not None else _qcfg("queue_lease_s", LEASE_S_DEFAULT))
    now_dt = _utcnow()
    now = _iso(now_dt)
    until = _iso(now_dt + datetime.timedelta(seconds=duration))
    with _queue_lease_token_lock, _queue_op() as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            renewed = []
            for claim in claims:
                old = claim["lease_until"]
                cursor = connection.execute(
                    "UPDATE lane_queue SET lease_until=?,updated_ts=? WHERE id=? AND state IN ('leased','admitted') "
                    "AND worker=? AND lease_utc_ms=" + QUEUE_BOUND_INSTANT_SQL,
                    (until, now, claim["id"], claim["worker"], old, old))
                if cursor.rowcount:
                    renewed.append(claim)
                else:
                    report_queue_lease_loss(claim["id"])
            connection.commit()
            for claim in renewed:
                claim["lease_until"] = until
                claim["id"].lease_until = until
        except BaseException:
            connection.rollback()
            raise


@contextlib.contextmanager
def keep_queue_claims_owned(claims, lease_s):
    """Renew these claims in the background while the body runs; on exit every token is final and can be settled."""
    from .lane_queue_collection import heartbeat_submission_queue_claims
    stop = threading.Event()
    heartbeat = threading.Thread(target=heartbeat_submission_queue_claims,
                                 args=(sys.modules[__name__], claims, lease_s, stop), daemon=True)
    heartbeat.start()
    try:
        yield
    finally:
        stop.set()
        heartbeat.join()


def lease(n, worker=None, lease_s=None, row_ids=None):
    """Atomically claim up to `n` pending tasks of the MOST URGENT pending intent. `n` may be a
    callable receiving that intent and its ready row count, evaluated inside the lease lock. SLA/priority order: highest
    priority, then REALTIME before batch, then the tightest SLA deadline (deadline_ts asc, nulls last), then oldest —
    marking them `leased` with a fresh lease_until and attempts+1. First, within the SAME write lock, RECLAIMS
    expired leases (worker died): those under max_attempts return to `pending`, those at/over it become `failed`.
    Returns a list of {id,intent,task,system,reasoning,sla_class} dicts (empty if nothing is pending). A transient
    sqlite OperationalError returns [] with a loud stderr diagnostic; guard, deliberate-stop, lock, and programming
    errors propagate.

    Intent-UNIFORM by design: a batch shares one intent so bulk_delegate routes it with that intent's bandit arms;
    a higher-priority row of a DIFFERENT intent is simply picked up on the next round."""
    selected_intent_width = n if callable(n) else None
    if selected_intent_width is None:
        n = max(1, int(n))
    lease_s = float(lease_s if lease_s is not None else _qcfg("queue_lease_s", LEASE_S_DEFAULT))
    # A worker may reacquire within the same timestamp second; distinguish each lease.
    worker = f"{worker or f'drain-{os.getpid()}'}:{uuid.uuid4().hex}"
    deadline_result = {"error": "queue deadline expired", "outcome": "deadline_exceeded"}
    deadline_audit, deadline_payload, _, _ = _queue_result_storage(deadline_result)
    now_dt = _utcnow()
    now, until = _iso(now_dt), _iso(now_dt + datetime.timedelta(seconds=lease_s))
    try:
        with _queue_op() as c:
            c.execute("BEGIN IMMEDIATE")                       # take the write lock BEFORE selecting → cross-process safe
            try:
                # A dead synchronous hold may never become a later purchase, even if its
                # cleanup write failed. Deadline is durable admission evidence.
                c.execute("UPDATE lane_queue " + queue_deadline_expiration_index_hint(c)
                          + " SET state='failed', result=?, result_payload=?, batch_handle=NULL, batch_model=NULL,  result_gap=NULL, result_migrated=1, lease_until=NULL,terminal_reason='deadline_exceeded',terminal_ts=?,updated_ts=? "
                          "WHERE state IN ('leased','pending') AND deadline_ts IS NOT NULL AND deadline_ts<=?",
                          (deadline_audit, deadline_payload, now, now, now))
                # reclaim expired leases: exhausted → failed, else → pending (retryable). attempts was already
                # incremented at lease time, so `attempts>=max_attempts` here means every allowed try is spent.
                reclaim_expired_leases(connection=c, now=now)
                # SLA/PRIORITY SCHEDULER (2b): pick the MOST URGENT pending intent — highest priority, then REALTIME
                # before batch, then the TIGHTEST deadline (deadline_ts ASC, nulls last), then oldest. So a realtime
                # item with a near SLA deadline preempts a batch backfill within the same capacity — 'what is needed
                # in the time that is available'. The order is TOTAL (id ASC breaks every tie), so leasing is stable.
                _ORDER = QUEUE_LEASE_ORDER_SQL
                # Parked rows are eligible only after their defer window passes.
                _ready = "(defer_until IS NULL OR defer_until<=?)"
                if row_ids is not None:
                    _ready += " AND id IN (SELECT value FROM json_each(?))"
                ready_args = (now,) if row_ids is None else (now, json.dumps(list(row_ids)))
                top = c.execute("SELECT intent FROM lane_queue WHERE state='pending' AND " + _ready
                                + " ORDER BY " + _ORDER + " LIMIT 1", ready_args).fetchone()
                if not top:
                    c.execute("COMMIT")
                    return []
                intent = top[0]
                if selected_intent_width is not None:
                    ready_count = c.execute("SELECT COUNT(*) FROM lane_queue WHERE state='pending' AND intent=? AND "
                                            + _ready, (intent, *ready_args)).fetchone()[0]
                    n = max(1, int(selected_intent_width(intent, ready_count)))
                cand = c.execute("SELECT id,intent,task,system,reasoning,sla_class,fingerprint,gate_sig FROM lane_queue "
                                 "WHERE state='pending' AND intent=? AND " + _ready + " ORDER BY " + _ORDER
                                 + " LIMIT ?", (intent, *ready_args, n)).fetchall()
                # Lease one row per fingerprint; settle coalesces twins. NULL fingerprints remain distinct.
                rows, _seen_fp = [], set()
                for r in cand:
                    fp = r[6]
                    if fp is not None:
                        if fp in _seen_fp:
                            continue
                        _seen_fp.add(fp)
                    rows.append(r)
                for r in rows:
                    c.execute("UPDATE lane_queue SET state='leased', lease_until=?, attempts=attempts+1, "
                              "worker=?, updated_ts=? WHERE id=?", (until, worker, now, r[0]))
                c.execute("COMMIT")
                return [{"id": QueueOwnedRowId(r[0], worker, until), "intent": r[1], "task": r[2], "system": r[3], "reasoning": r[4],
                         "sla_class": r[5], "gate_sig": r[7], "worker": worker, "lease_until": until} for r in rows]
            except Exception:
                _roll_back_open_queue_transaction(c)
                raise
    except Exception as error:
        _degrade_transient_lane_queue_write_error("lease", error)
        return []


QUEUE_AMBIGUOUS_ADMISSION = "broker_connection_lost_after_admission"


def admit_queue_owned_row(row, execution_s=None):
    """Durably admit an owned lease once, before its provider write.

    `execution_s` is how long the admitted call may run. The lease then lasts that long plus one ordinary lease for
    settlement, so reclaim cannot fail the row of a call that is still inside its deadline."""
    now_dt = _utcnow()
    now = _iso(now_dt)
    with _queue_lease_token_lock, _queue_op() as connection:
        held = until = row["lease_until"]
        if execution_s is not None:
            settle_s = float(_qcfg("queue_lease_s", LEASE_S_DEFAULT))
            until = max(held, _iso(now_dt + datetime.timedelta(seconds=float(execution_s) + settle_s)))
        cursor = connection.execute(
            "UPDATE lane_queue SET state='admitted',lease_until=?,updated_ts=? WHERE id=? AND state='leased' "
            "AND worker=? AND lease_utc_ms=" + QUEUE_BOUND_INSTANT_SQL + " AND lease_until>?",
            (until, now, row["id"], row["worker"], held, held, now))
        connection.commit()
        if cursor.rowcount == 1 and until != held:
            row["lease_until"] = row["id"].lease_until = until
        return cursor.rowcount == 1


def admit_queue_offload_rows(rows):
    """Atomically reserve every queue-backed row before a batch provider write."""
    now = _iso(_utcnow())
    with _queue_op() as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            for row in rows:
                stored = connection.execute("SELECT state FROM lane_queue WHERE id=?", (row["id"],)).fetchone()
                if stored is None:
                    if row.get("worker") is not None:
                        connection.rollback()
                        return False
                    continue
                until = row.get("lease_until")
                cursor = connection.execute(
                    "UPDATE lane_queue SET state='admitted',updated_ts=? WHERE id=? AND state='leased' "
                    "AND worker=? AND lease_utc_ms=" + QUEUE_BOUND_INSTANT_SQL + " AND lease_until>?",
                    (now, row["id"], row.get("worker"), until, until, now))
                if cursor.rowcount != 1:
                    connection.rollback()
                    return False
            connection.commit()
            return True
        except BaseException:
            connection.rollback()
            raise


def settle(row_id, result, *, worker=None, lease_until=None, owner_finished=False):
    """Retry transient settlement write failures while the owned lease remains valid."""
    until = lease_until if lease_until is not None else getattr(row_id, "lease_until", None)
    while True:
        settled = _settle_queue_once(row_id, result, worker=worker, lease_until=lease_until,
                                     owner_finished=owner_finished)
        if settled is not None:
            return settled
        if not until or _iso(_utcnow()) >= until:
            print("[spendguard] queue settlement write failed before lease expiry; admission remains durable",
                  file=sys.stderr, flush=True)
            return False
        remaining = (datetime.datetime.fromisoformat(until) - _utcnow()).total_seconds()
        if remaining > 0:
            time.sleep(min(QUEUE_SETTLEMENT_RETRY_SECONDS, remaining))


def _settle_queue_once(row_id, result, *, worker=None, lease_until=None, owner_finished=False):
    """Record the outcome of one leased task from a bulk_delegate result dict {text,lane,use_name,billed,error,reason}.
    Success (text and no error) → `done`. A task that could NOT get a governor slot (reason='dispatch_saturated') never
    RAN — it is not a failure but a capacity block, so it is PARKED (Step 4): deferred PARK_BACKOFF_S and retried when
    capacity frees, WITHOUT burning a failure-attempt (the lease's attempt is refunded), bounded by MAX_PARKS AND by the
    row's own SLA deadline_ts (a park never pushes a call past the deadline it promised). Any OTHER failure is settled
    CLASS-AWARE: a TRANSIENT outcome (_execution_accessors.RETRYABLE) retries (→ `pending`, counting an attempt) while attempts
    remain, else `failed`; a DETERMINISTIC outcome fails FAST (no wasted retries). A direct-call record (no gate
    signature) is never parked or retried: its caller already has the outcome, so it is done or failed. A spend refusal / ledger LOCK
    propagates; any other hiccup is best-effort (the lease reclaims the row)."""
    worker = worker if worker is not None else getattr(row_id, "worker", None)
    lease_until = lease_until if lease_until is not None else getattr(row_id, "lease_until", None)
    result = result if isinstance(result, dict) else {}
    audit, full_payload, batch_handle, batch_model = _queue_result_storage(result)
    ok = (bool(result.get("text")) and not result.get("error")
          and result.get("outcome") != _execution_accessors.DEADLINE_EXCEEDED)
    # 'dispatch_saturated' is the STRUCTURED reason the runner emits when the governor had no slot within the deadline
    # (a fixed status code, not a meaning judgement) — retryable later unless the deadline has expired.
    saturated = ((not ok) and result.get("reason") == "dispatch_saturated"
                 and result.get("outcome") != _execution_accessors.DEADLINE_EXCEEDED)
    # 'queued_batch' is the STRUCTURED reason bulk_delegate(on_miss='batch') emits when it OFFLOADED this task to the
    # Batch API (the planner's predictive shed): the task neither failed nor finished — it is ASYNC in a batch, so it
    # must NOT retry realtime and must NOT count a failure-attempt. It becomes its own 'queued_batch' state holding the
    # batch handle, settled later by collect_batched. A fixed reason code + a present handle, never prose.
    # 'queued_batch' reason means bulk_delegate OFFLOADED this task to the Batch API (which BILLS it), so it must NEVER
    # be retried realtime — doing so bills a SECOND time. The decision rides the REASON alone; whether the `batch` HANDLE
    # is present only changes HOW we hold it (F7): handle → the normal queued_batch state (collect_batched settles it);
    # no handle → a broken offload we cannot route, so we PARK for re-mark rather than run realtime (money-safe: at worst
    # the row waits, never a double-bill).
    batched = (not ok) and result.get("reason") == "queued_batch"
    batched_has_handle = batched and bool(result.get("batch"))
    now_dt = _utcnow()
    now = _iso(now_dt)
    try:
        with _queue_op() as c:
            row = c.execute("SELECT attempts, max_attempts, parks, deadline_ts, fingerprint, state, gate_sig FROM lane_queue WHERE id=?",
                            (row_id,)).fetchone()
            if not row:
                if worker is not None:
                    report_queue_lease_loss(row_id)
                return False
            attempts, maxa, parks, deadline_ts, fp = row[0], row[1], (row[2] or 0), row[3], row[4]
            admitted = row[5] in ("admitted", "queued_batch")
            direct_call = not row[6]
            hold_owner_finished, retryable = False, False
            if ok:
                state, defer_until, new_attempts, new_parks = "done", None, attempts, parks
            elif (admitted or direct_call) and not batched_has_handle:
                state, defer_until, new_attempts, new_parks = "failed", None, attempts, parks
            elif saturated:
                backoff = float(_qcfg("queue_park_backoff_s", PARK_BACKOFF_S_DEFAULT))
                defer = _iso(now_dt + datetime.timedelta(seconds=backoff))
                over_sla = bool(deadline_ts) and defer >= deadline_ts     # a park would miss the SLA → honest deadline fail
                if parks >= int(_qcfg("queue_max_parks", MAX_PARKS_DEFAULT)) or over_sla:
                    state, defer_until, new_attempts, new_parks = "failed", None, attempts, parks
                else:                                                     # PARK: deferred, park counted, attempt REFUNDED
                    state, defer_until, new_attempts, new_parks = "pending", defer, max(0, attempts - 1), parks + 1
            elif batched_has_handle:                                      # OFFLOADED to the Batch API — await collection,
                state, defer_until, new_attempts, new_parks = "queued_batch", None, attempts, parks  # never realtime-retry
            elif batched:                                                 # F7: queued_batch reason but NO handle — a broken
                # offload we cannot collect. The batch may already be BILLED, so running realtime would double-bill. PARK
                # (deferred, attempt REFUNDED) so the next drain re-marks/adopts it; never fall to the realtime retry below.
                backoff = float(_qcfg("queue_park_backoff_s", PARK_BACKOFF_S_DEFAULT))
                state, defer_until, new_attempts, new_parks = (
                    "pending", _iso(now_dt + datetime.timedelta(seconds=backoff)), max(0, attempts - 1), parks + 1)
            else:
                # CLASS-AWARE durable retry: only a TRANSIENT outcome (_execution_accessors.RETRYABLE — transport_error /
                # overloaded) is worth re-enqueuing; re-running it can genuinely get a different answer, and this is
                # where the retry-to-10 reliability guarantee is spent. A DETERMINISTIC failure (payload_rejected,
                # refused, unfunded, deadline, truncated, empty, schema) fails IDENTICALLY on retry — the vendor_call
                # doctrine's "breaks on first occurrence regardless" — so it fails FAST, never burning the budget on a
                # hopeless re-run (Ash: "reduce retry, batch off"). The outcome is the vendor_call KIND the runner
                # stamped on the result; an ABSENT/unknown outcome is treated as retryable (conservative — matches the
                # pre-class behavior for a row a runner didn't classify, e.g. a governor/dispatch hiccup).
                from ... import vendor_call as _vc
                oc = result.get("outcome")
                hold_owner_finished = owner_finished or bool(result.get("_free_hold_owner_finished"))
                deterministic_failure = (
                    hold_owner_finished
                    or result.get("reason") == QUEUE_AMBIGUOUS_ADMISSION
                    or
                    bool(result.get("shape_miss"))
                    or result.get("reason") == "shape_miss"
                    or (result.get("status_code") == 400
                        and result.get("error_code") in _execution_accessors.UNSERVABLE_MODEL_ERROR_CODES)
                )
                retryable = (not deterministic_failure) and ((oc is None) or (oc in _vc.RETRYABLE))
                state = ("pending" if attempts < maxa else "failed") if retryable else "failed"
                new_attempts, new_parks = attempts, parks
                if state == "pending":                 # F4: a transient-failed retry waits a backoff before re-lease —
                    rb = float(_qcfg("queue_retry_backoff_s", RETRY_BACKOFF_S_DEFAULT))   # without it the row re-leases
                    defer_until = _iso(now_dt + datetime.timedelta(seconds=rb)) if rb > 0 else None   # instantly & churns
                else:
                    defer_until = None
            terminal_reason = None
            if state == "done":
                terminal_reason = "completed"
            elif state == "failed":
                terminal_reason = _failed_queue_row_reason(result, direct_call=direct_call, admitted=admitted, saturated=saturated,
                                                           hold_owner_finished=hold_owner_finished, retryable=retryable)
            # F2: STATE-GUARD the write — only a row still leased (realtime path) or queued_batch (collect path) may be
            # settled. Without the guard a late collect_batched result could overwrite a row realtime already settled
            # `done` (or vice-versa) — a cross-path double-settle/double-deliver. rowcount==0 means another path already
            # settled it: do NOT overwrite and do NOT let a caller count it again.
            cur = c.execute("UPDATE lane_queue SET state=?, result=?, result_payload=?, batch_handle=?, batch_model=?,  result_gap=NULL, result_migrated=1, lane=?, billed=?, lease_until=CASE WHEN ?='queued_batch' THEN lease_until ELSE NULL END, defer_until=?, "
                            "attempts=?, parks=?,terminal_reason=?,terminal_ts=CASE WHEN ? IS NULL THEN terminal_ts ELSE ? END,updated_ts=? WHERE id=? AND ((state IN ('leased','admitted') AND worker=? AND lease_utc_ms=" + QUEUE_BOUND_INSTANT_SQL + ") OR (state='queued_batch' AND ? IS NULL))",
                            (state, audit, full_payload, batch_handle, batch_model, result.get("lane"),
                             1 if result.get("billed") else 0, state, defer_until, new_attempts, new_parks,
                             terminal_reason, terminal_reason, now, now, row_id, worker, lease_until, lease_until, worker))
            settled = cur.rowcount > 0                   # True only if THIS call settled it (not an already-settled row)
            if not settled and (worker is not None or row[5] in ("leased", "admitted")):
                report_queue_lease_loss(row_id)
            if ok and settled and fp:
                # CONTENT-ADDRESSED COALESCE: this row produced a result for fingerprint `fp`. Any OTHER PENDING row
                # with the SAME fingerprint is byte-identical work — settle it FROM THIS result for $0 rather than let
                # the drain re-execute it. This closes the concurrent-enqueue race (two enqueues both missed the dedup
                # lookup and inserted) and drains any pre-existing duplicates. Only PENDING rows: a leased dup is being
                # worked and its own settle + the F2 state guard handle it; billed=0 — a coalesced row incurs no spend.
                c.execute("UPDATE lane_queue SET state='done', result=?, result_payload=?, batch_handle=?, batch_model=?,  result_gap=NULL, result_migrated=1, lane='content-addressed-dedup', billed=0, "
                          "lease_until=NULL,defer_until=NULL,terminal_reason='content_addressed_dedup',terminal_ts=?,updated_ts=? WHERE fingerprint=? AND state='pending' AND id!=?",
                          (audit, full_payload, batch_handle, batch_model, now, now, fp, row_id))
            c.commit()
            return settled
    except Exception as _e:
        from ... import provider_tokens as _pt          # the CANONICAL stop-or-locked predicate (same as _enqueue_leased)
        if _pt._stop_or_locked(_e):
            raise                                      # spend refusal / ledger LOCK PROPAGATES — never swallowed
        # else best-effort: a transient settle failure never crashes the drain loop (the lease reclaims the row) — but it
        # RETURNS FALSE so a caller (collect_batched) does NOT count an UN-settled row as done/failed/collected (F1).
        return None


def row_results(row_ids):
    """Read the current (state, parsed result, AND the originating request) for a set of rows by id — the durable read
    the storm batch executor polls after collect_batched settles. Returns {id: {"state": state, "result": {...},
    "task": <prompt str>, "system": <system str|None>}} for the rows FOUND (empty if none).

    WHY `task`/`system` are returned, not just the result: a reply can be meaningless WITHOUT the request that produced
    it — the classic case is an ORDINAL-into-a-candidate-list answer ("2" means candidates[2]), which is unparseable
    unless the exact candidate list (carried in the prompt) is still available at COLLECTION time. Collection happens
    hours later and may be a FRESH process whose in-memory custom_id→candidates map is gone, so the prompt must come
    back FROM THE DURABLE ROW. It is persisted at submit (lane_queue.task, written by _enqueue_leased), and surfacing it
    here lets the result and its parsing context travel together — the durable read is self-describing.

    A read failure PROPAGATES (not swallowed to {}) — a swallowed DB error would be indistinguishable from 'row not yet
    settled' and could become a FALSE poll-ceiling; the caller must see the failure and retry. Corrupt audit JSON returns a named _gap, distinct from an absent result."""
    ids = [int(r) for r in (row_ids or [])]
    if not ids:
        return {}
    out = {}
    with _queue_op() as c:
        rows = c.execute("SELECT id, state, result, task, system, result_payload, result_gap, terminal_reason FROM lane_queue WHERE id IN (%s)"
                         % ",".join("?" * len(ids)), ids).fetchall()
        missing_ids = set(ids) - {row[0] for row in rows}
        expired_outcomes = (c.execute("SELECT id FROM lane_queue_outcome WHERE disposition='prompt_expired' AND id IN (%s)"
                                      % ",".join("?" * len(missing_ids)), tuple(missing_ids)).fetchall()
                            if missing_ids else ())
    for rid, state, rjson, task, system, payload, gap, terminal_reason in rows:
        res = _read_queue_result(rid, rjson, payload, gap)
        if terminal_reason == QUEUE_AMBIGUOUS_ADMISSION and not res:
            res = {"error": QUEUE_AMBIGUOUS_ADMISSION, "reason": QUEUE_AMBIGUOUS_ADMISSION}
        if state == "prompt_expired":
            res = {"error": QUEUE_PROMPT_EXPIRED_MESSAGE}
        out[rid] = {"state": state, "result": res, "task": task, "system": system}
    for (rid,) in expired_outcomes:
        out.setdefault(rid, {"state": "prompt_expired", "result": {"error": QUEUE_PROMPT_EXPIRED_MESSAGE},
                             "task": None, "system": None})
    return out


def mark_batched(row_ids, batch_id, batch_model=None, *, lease_rows=None):
    """Move leased rows to the 'queued_batch' state, recording the batch handle (batch_id + model) so collect_batched
    can settle them later BY custom_id (== row id). Called by the drain OFFLOAD path right after submit_chat_tasks
    returns a batch_id. Stores the handle in dedicated uncapped columns plus the audit JSON, retains the owner for re-offer, and does NOT count a
    failure-attempt (the work is not failing — it moved to the async path). Returns the count marked. Uses the same
    stop-or-locked propagation as settle (a ledger LOCK on a DB write must propagate, which is_deliberate_stop alone
    would not catch)."""
    ids = [r for r in (row_ids or []) if r]
    if not ids or not batch_id:
        return 0
    handle, full_payload, _, _ = _queue_result_storage(
        {"reason": "queued_batch", "batch": batch_id, "batch_model": batch_model})
    now = _iso(_utcnow())
    owners = {row["id"]: row for row in (lease_rows or [])}
    try:
        marked = 0
        with _queue_op() as c:
            for rid in ids:
                owner = owners.get(rid, {"worker": getattr(rid, "worker", None),
                                         "lease_until": getattr(rid, "lease_until", None)})
                # state IN ('leased','queued_batch'): a leased row on FIRST submit, OR a queued_batch row being
                # RE-POINTED to a new batch_id when the tracker resubmits an expired/failed batch. COMMIT PER ROW so a
                # crash mid-loop leaves the already-marked rows DURABLE (never a whole-mark rollback); count the rows
                # ACTUALLY changed (a row in any other state is skipped) — never over-report by returning len(ids).
                cur = c.execute("UPDATE lane_queue SET state='queued_batch', result=?, result_payload=?, batch_handle=?, batch_model=?,  result_gap=NULL, result_migrated=1, lane='batch', "
                                "updated_ts=? WHERE id=? AND state IN ('leased','admitted','queued_batch') AND worker=? AND lease_utc_ms=" + QUEUE_BOUND_INSTANT_SQL,
                                (handle, full_payload, batch_id, batch_model, now, rid, owner.get("worker"), owner.get("lease_until"), owner.get("lease_until")))
                if not cur.rowcount:
                    current = c.execute("SELECT state FROM lane_queue WHERE id=?", (rid,)).fetchone()
                    if owner.get("worker") is not None or (current and current[0] == "leased"):
                        report_queue_lease_loss(rid)
                c.commit()
                marked += cur.rowcount if (cur.rowcount and cur.rowcount > 0) else 0
        return marked
    except Exception as _e:
        from ... import provider_tokens as _pt
        if _pt._stop_or_locked(_e):
            raise
        import sys as _sysmb                           # NAMED trace (never a silent swallow): the affected rows + batch
        print("[spendguard] lane_queue.mark_batched: transient DB error (%s) — %d row(s) %s NOT marked queued_batch "
              "for batch %s; they stay LEASED and reclaim on lease expiry (work not lost, re-offloaded next round)"
              % (type(_e).__name__, len(ids), ids[:5], batch_id), file=_sysmb.stderr, flush=True)
        return 0


def collect_batched(limit=2000, model=None):
    """SETTLE side of the planner's batch offload: pull + settle rows in the 'queued_batch' state. Reads them, groups
    by their batch handle (batch_id, from its uncapped column), pulls each via callio.collect_chat_tasks, and settles each row BY
    custom_id (== the row id). NOTHING is abandoned — every row is either settled or LEFT queued_batch to be retried on
    the NEXT collection round:
      · a result → settle done(text);
      · a per-request failure → terminal failed (the batch was already purchased);
      · a batch whose output is NOT ready → its rows stay queued_batch, re-collected next round (never blocks the 24h
        window);
      · a batch whose collect FAILS transiently → its rows stay queued_batch, re-collected next round (a NAMED entry in
        `collect_errors`, not a drop);
      · a row absent from BOTH results and failures (partial pull) → stays queued_batch, re-collected next round;
      · an ORPHANED row (its stored handle is missing/corrupt) stays queued_batch with a named gap in
        `collect_errors`; missing evidence cannot authorize purchasing the same request again.
    $0 (a finished batch was already billed at submit). `model` defaults to config advisor.batch_model. A DELIBERATE
    spend/deadline stop from a collect propagates. Returns {rows, batches, done, failed, not_ready, collected,
    orphaned, result_gaps, collect_errors}."""
    from ... import config
    model = model or config._cfg_get("advisor", "batch_model", None)
    try:
        with _queue_op() as c:
            rows = c.execute("SELECT id, intent, result, batch_handle, batch_model, result_payload, result_gap FROM lane_queue WHERE state='queued_batch' ORDER BY " + QUEUE_BATCH_ORDER_SQL + " LIMIT ?",
                             (int(limit),)).fetchall()
    except Exception as _e:
        from ... import provider_tokens as _pt
        if _pt._stop_or_locked(_e):
            raise
        import sys as _syscb                           # NAMED trace: the read failed → collection skipped THIS round,
        print("[spendguard] lane_queue.collect_batched: transient DB error reading queued_batch rows (%s) — "
              "collection deferred to next round (queued_batch rows are durable, not lost)"
              % type(_e).__name__, file=_syscb.stderr, flush=True)
        return {"rows": 0, "batches": 0, "done": 0, "failed": 0, "not_ready": 0, "collected": 0, "orphaned": 0,
                "collect_errors": [{"error": "queue read failed: %s" % type(_e).__name__}]}
    groups, orphaned, group_model = {}, [], {}          # (batch_id, intent) -> [row_id]; orphaned = no usable handle
    result_gaps = []
    for rid, intent, result_json, handle, _bmodel, payload, gap in rows:
        evidence = _read_queue_result(rid, result_json, payload, gap)
        if evidence.get("_gap") or evidence.get("_truncated"):
            result_gaps.append({"row": rid, "result": evidence})
        if handle:
            groups.setdefault((handle, intent), []).append(rid)
            group_model[(handle, intent)] = _bmodel     # the batch's OWN model → its provider (picks the collect twin)
        else:
            orphaned.append(rid)                       # a queued_batch row with no usable batch handle — uncollectable
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    import spendguard.manage.admission.admission_accessors as _gate
    out = {"rows": len(rows), "batches": len(groups), "done": 0, "failed": 0, "not_ready": 0, "collected": 0,
           "orphaned": len(orphaned), "not_settled": 0, "result_gaps": len(result_gaps),
           "collect_errors": list(result_gaps), "unprocessed_rows": {}}
    # Missing control evidence cannot authorize a second purchase. Keep these rows durable and named.
    if orphaned:
        out["not_settled"] += len(orphaned)
        out["collect_errors"].append({"_gap": "lane_queue_batch_handle_missing", "rows": orphaned})
    result_gap_rows = {gap["row"] for gap in result_gaps}
    for (batch_id, intent), ids in groups.items():
        # The batch's OWN model (from its handle) picks the collect twin by provider — an Anthropic Message Batch settles
        # via collect_message_batch, an OpenAI chat batch via collect_chat_tasks; both return the same {results, failed,
        # not_ready, …} shape. Falls back to the function's `model` (and OpenAI) for an old row whose handle predates
        # batch_model being stored — unchanged behaviour for those.
        _bm = group_model.get((batch_id, intent)) or model
        try:
            _prov = _execution_accessors.resolve_provider_for(_bm) if _bm else "openai"
        except Exception:
            _prov = "openai"
        try:
            if _prov == "anthropic":
                res = _call_corpus_accessors.resolve_collect_message_batch(batch_id, intent, _bm)
            else:
                res = _call_corpus_accessors.resolve_collect_chat_tasks(batch_id, intent, _bm)
        except Exception as e:
            if _gate.resolve_is_deliberate_stop(e):
                raise                                  # a spend/deadline refusal HALTS collection, never continues past it
            # NAMED gap (never a silent skip — each batch is a unit of work): its rows stay queued_batch and are
            # RE-COLLECTED next round; the miss is surfaced by batch_id + row count so it is visible while it retries.
            out["collect_errors"].append({"batch_id": batch_id, "intent": intent, "rows": len(ids),
                                          "error": "%s: %s" % (type(e).__name__, str(e)[:60])})
            continue
        if batch_id in (res.get("not_ready") or []):
            out["not_ready"] += len(ids)
            continue                                   # output not ready → rows stay queued_batch, re-collected next round
        # KEY TYPE: a row id is an int, but custom_id round-trips through the Batch API as a STRING (submit coerces it),
        # so the collector returns STRING-keyed results. Match on str(rid) so an int row id finds its str-keyed result —
        # without this, real offloaded rows never settle (they sit queued_batch forever). Coerce both maps once.
        results = {str(k): v for k, v in (res.get("results") or {}).items()}
        failed = {str(k): v for k, v in (res.get("failed") or {}).items()}
        from ...work_integrity import WorkIntegrityProof
        proof = WorkIntegrityProof("exactly-once-collect")
        # Partial output stays durably queued; overlapping terminal outcomes are a bug.
        proof.assert_work_partition(ids, [[rid for rid in ids if str(rid) in results],
                                         [rid for rid in ids if str(rid) in failed],
                                         [rid for rid in ids if str(rid) not in results and str(rid) not in failed]])
        for rid in ids:
            _k = str(rid)
            if _k in results:
                # count done/collected ONLY when settle actually recorded it — a transient settle failure returns
                # falsy, and counting it would report the row collected while it stays queued_batch (F1). An un-settled
                # row is NAMED and stays queued_batch → re-collected next round (never lost, never over-reported).
                if settle(rid, {"text": results[_k], "lane": "batch"}):   # → done(text)
                    recorded = row_results([rid])
                    proof.assert_work_partition([rid], [[r for r, value in recorded.items()
                                                        if value["state"] == "done" and value["result"].get("text")]])
                    out["done"] += 1
                    out["collected"] += 1
                else:
                    out["collect_errors"].append({"batch_id": batch_id, "row": rid, "error": "settle failed — stays queued_batch"})
            elif _k in failed:
                if settle(rid, {"error": failed[_k]}):                    # → terminal failed
                    out["failed"] += 1
                    out["collected"] += 1
                else:
                    out["collect_errors"].append({"batch_id": batch_id, "row": rid, "error": "settle failed — stays queued_batch"})
            else:
                # id absent from BOTH results and failed (a partial pull — the batch returned some rows, not this one).
                # It stays queued_batch and is re-collected next round (never dropped) — but it is COUNTED (not_settled),
                # so a partially-returned batch never SILENTLY skips a row (each row is a unit of work).
                out["not_settled"] += 1
                if rid not in result_gap_rows and not res.get("anomalies"):
                    out["unprocessed_rows"].setdefault(batch_id, []).append(rid)
    return out


class QueueBatchHandleGap(RuntimeError):
    """A durable queued row cannot be attributed to a batch from its remaining evidence."""

    def __init__(self, row_id, evidence):
        self.row_id = row_id
        self.evidence = evidence
        super().__init__(f"lane_queue_batch_handle_missing row={row_id}")


def batched_rows(batch_id):
    """The queued_batch rows STILL awaiting collection for `batch_id` — [{id, task, system, reasoning}] — so the batch
    tracker can RESUBMIT the unsettled remainder when a batch expires/fails (job-level retry). A row already settled
    (done/pending/failed) has LEFT queued_batch and is not returned. Returns None (NOT []) on a transient read failure,
    so the tracker treats it as 'unknown, retry next tick' and never mistakes a DB hiccup for 'all rows settled' (which
    would prematurely close the job). An unattributable queued row raises QueueBatchHandleGap, so missing control
    evidence cannot be mistaken for an empty batch. Returned rows include named audit gaps in `result`.
    A stop/lock propagates. $0 read."""
    try:
        with _queue_op() as c:
            rows = c.execute("SELECT id, task, system, reasoning, result, batch_handle, result_payload, result_gap FROM lane_queue "
                             "WHERE state='queued_batch' ORDER BY " + QUEUE_BATCH_ORDER_SQL).fetchall()
    except Exception as _e:
        from ... import provider_tokens as _pt
        if _pt._stop_or_locked(_e):
            raise
        return None                                    # UNKNOWN (read failed) — never [] (which reads as 'all settled')
    out = []
    for rid, task, system, reasoning, result_json, handle, payload, gap in rows:
        evidence = _read_queue_result(rid, result_json, payload, gap)
        if handle == batch_id:
            out.append({"id": rid, "task": task, "system": system, "reasoning": reasoning, "result": evidence})
        elif not handle:
            # Attribution is unknown: a typed gap prevents treating unknown membership as an empty batch.
            raise QueueBatchHandleGap(rid, evidence)
    return out


def requeue_from_batch(row_ids, reason, evidence=None):
    """Requeue proven unprocessed rows; otherwise fail admitted rows without resending.
    STATE-GUARDED + IDEMPOTENT (WHERE state='queued_batch'): a row already moved is left
    untouched, so a retried poll never re-processes it (the transition is safe to repeat — the batch_tracker relies on
    this for its non-atomic 'requeue rows then mark job failed' sequence). Commits PER ROW (durable partial progress).
    Returns the count ACTUALLY moved. A stop/lock propagates; any other transient error is logged with the ids (never a
    silent swallow) and returns the count moved so far (the rest stay queued_batch, retried next tick)."""
    ids = [r for r in (row_ids or []) if r]
    if not ids:
        return 0
    payload, full_payload, _, _ = _queue_result_storage({"error": reason})
    now = _iso(_utcnow())
    moved = 0
    try:
        with _queue_op() as c:
            for rid in ids:
                if _execution_accessors.provider_definitely_not_executed(evidence):
                    cur = c.execute("UPDATE lane_queue SET state='pending', result=?, result_payload=?, batch_handle=NULL, batch_model=NULL, result_gap=NULL, result_migrated=1, lane=NULL, worker=NULL, "
                                    "lease_until=NULL, updated_ts=? WHERE id=? AND state='queued_batch'",
                                    (payload, full_payload, now, rid))
                else:
                    cur = c.execute("UPDATE lane_queue SET state='failed', result=?, result_payload=?, batch_handle=NULL, batch_model=NULL, result_gap=NULL, result_migrated=1, lane=NULL, worker=NULL, "
                                    "lease_until=NULL, updated_ts=?, terminal_ts=?, terminal_reason=? WHERE id=? AND state='queued_batch'",
                                    (payload, full_payload, now, now, reason, rid))
                c.commit()
                moved += cur.rowcount if (cur.rowcount and cur.rowcount > 0) else 0
        return moved
    except Exception as _e:
        from ... import provider_tokens as _pt
        if _pt._stop_or_locked(_e):
            raise
        import sys as _sysrq                           # NAMED trace: the rows not yet moved stay queued_batch (retried)
        print("[spendguard] lane_queue.requeue_from_batch: transient DB error (%s) after moving %d/%d row(s) — the "
              "rest stay queued_batch and are retried next tick (not lost)"
              % (type(_e).__name__, moved, len(ids)), file=_sysrq.stderr, flush=True)
        return moved


def _enqueue_leased(intent, tasks, *, system=None, reasoning=None, priority=PRIORITY_INTERACTIVE,
                    sla_class="realtime", deadline_ts=None, lease_s=None, gate_sig=None, bookkeeping=False,
                    return_claims=False):
    """Enqueue rows ALREADY OWNED by this worker (state='leased', attempts=1, a fresh lease_until) — the atomic
    enqueue the SYNC submit() fast-path needs so the drain daemon never races it for the just-added rows. Returns the
    ids in task order. A DELIBERATE stop (spend refusal / ledger LOCK) PROPAGATES — never swallowed to a [] that reads
    as 'nothing queued'; any OTHER hiccup returns [] LOUDLY (stderr) so the caller sees < len(tasks) rows and degrades
    honestly. If this worker dies before settle, the lease expires and the daemon reclaims the rows to 'pending'
    (a `bookkeeping` row carries no gate signature and fails instead: only its caller may make that call)."""
    tasks = [t for t in (tasks or []) if t is not None]
    if not intent or not tasks:
        return []
    if not bookkeeping:
        _require_queue_gate(intent, gate_sig, len(tasks))
    maxa = int(_qcfg("queue_max_attempts", MAX_ATTEMPTS_DEFAULT))
    lease_s = float(lease_s if lease_s is not None else _qcfg("queue_lease_s", LEASE_S_DEFAULT))
    worker = "submit-%d:%s" % (os.getpid(), uuid.uuid4().hex)
    now_dt = _utcnow()
    now, until = _iso(now_dt), _iso(now_dt + datetime.timedelta(seconds=lease_s))
    try:
        with _queue_op() as c:
            cur = c.cursor()
            ids = []
            for t in tasks:
                token = uuid.uuid4().hex if return_claims else None
                claims = json.dumps({"legacy": False, "tokens": {token: False},
                    "submitted": {token: now}, "inflight_joins": 0}) if return_claims else None
                cur.execute("INSERT INTO lane_queue(intent,task,system,reasoning,priority,state,attempts,"
                            "max_attempts,sla_class,deadline_ts,lease_until,worker,created_ts,updated_ts,gate_sig,claim_tokens,has_plain_submitter) "
                            "VALUES(?,?,?,?,?, 'leased', 1, ?,?,?,?,?,?,?,?,?,?)",
                            (intent, t, system, reasoning, int(priority), maxa, sla_class, deadline_ts,
                             until, worker, now, now, gate_sig, claims, int(not return_claims)))
                owned_id = QueueOwnedRowId(cur.lastrowid, worker, until)
                ids.append({"id": owned_id, "claim_token": token, "worker": worker, "lease_until": until} if return_claims else owned_id)
            c.commit()
            return ids
    except Exception as _e:
        from ... import provider_tokens as _pt          # reuse the CANONICAL stop-or-locked predicate (no duplicate name)
        if _pt._stop_or_locked(_e):
            raise                                      # spend refusal / ledger LOCK PROPAGATES — never a silent []
        import sys as _sys
        print("[spendguard] lane_queue._enqueue_leased: durable enqueue FAILED (%s: %s) — returning [] so the caller "
              "degrades HONESTLY (never a silent 'queued')." % (type(_e).__name__, str(_e)[:60]), file=_sys.stderr)
        return []


def submit(intent, tasks, *, priority=PRIORITY_INTERACTIVE, sla_class="realtime", sla_s=None, wait=True,
           system=None, reasoning=None, deadline_s=None, **bulk_kwargs):
    """THE FRONT DOOR — every request enters the durable queue here (priority + service class + SLA), so it is
    recorded, prioritisable and crash-recoverable. Two modes:
      • wait=True: claim pending rows, execute them inline, and wait for any existing owner to finish.
        Return results in task order; acknowledge each collected result.
      • wait=False (async / batch backfill): enqueue 'pending' and RETURN {queued: ids, durable}; the lane-drain
        daemon runs them on spare capacity. A 6k-item backfill enqueues in one commit and never blocks.
    If the durable store is unavailable, return an error without executing potentially duplicated work. A DELIBERATE
    stop (a spend refusal / ledger
    LOCK from the durable store, or a spend refusal from the run) PROPAGATES as a typed signal, never swallowed. The
    SLA (`sla_s` seconds) becomes an absolute deadline_ts on every row AND bounds the inline run's deadline. Extra
    bulk_delegate kwargs (schema, on_miss, base_fallback, lanes, …) pass through."""
    tasks = list(tasks)
    if not intent or not tasks:
        empty_receipt = {"queued": [], "results": ([] if wait else None), "durable": True}
        if not wait:
            empty_receipt.update({"accepted": False, "queued_count": 0, "will_process": False,
                                  "status_handles": [], "status_query": "spendguard dispatch --id <id>"})
        return empty_receipt
    _dl = _deadline_iso(sla_s)
    if not wait:
        ids = enqueue_many(intent, tasks, system=system, reasoning=reasoning, priority=priority,
                           sla_class=sla_class, deadline_ts=_dl, gate_sig=bulk_kwargs.get("gate_sig"))
        durable = len(ids) == len(tasks)
        return {"accepted": bool(ids), "queued": ids, "queued_count": len(ids), "results": None,
                "durable": durable, "will_process": bool(ids), "status_handles": ids,
                "status_query": "spendguard dispatch --id <id>"}
    from .lane_queue_collection import submit_coalesced_queue_results
    bulk_kwargs["refuse_billed"] = True
    bulk_kwargs["on_miss"] = "error"
    bulk_kwargs.pop("record_route", None)
    run_deadline = float(deadline_s if deadline_s is not None else (sla_s if sla_s else LEASE_S_DEFAULT))
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_request_scope as ledger_request_scope
    from ...ledger_writer import require_ledger_writer_request_live
    with ledger_request_scope(deadline_s=run_deadline) as scope:
        ids, results, durable, collected = submit_coalesced_queue_results(
            sys.modules[__name__], intent, tasks, system, reasoning, priority, sla_class, _dl,
            scope.deadline_at, bulk_kwargs, require_ledger_writer_request_live)
    return {"queued": ids, "results": results, "durable": durable}


def record_open(intent, task, *, priority=PRIORITY_INTERACTIVE, sla_class="realtime", sla_s=None, lease_s=None):
    """Open a durable record for ONE synchronous call about to run via its NORMAL path (the adapters
    route_through_queue front door): a leased row = observability + crash-recovery + priority/SLA metadata. Returns
    an owned row id. An unavailable durable store fails closed. A DELIBERATE stop (ledger
    lock / spend refusal) from the durable write PROPAGATES. The caller must durably admit the owned row immediately
    before its provider write. Pair with record_close(rid, res)."""
    if lease_s is not None:
        lease_s = max(float(lease_s), float(_qcfg("queue_lease_s", LEASE_S_DEFAULT)))
    ids = _enqueue_leased(intent, [task], priority=priority, sla_class=sla_class, deadline_ts=_deadline_iso(sla_s),
                          bookkeeping=True, lease_s=lease_s)
    if not ids:
        raise RuntimeError("durable queue admission unavailable")
    return ids[0]


def record_close(rid, result):
    """Settle a record_open() row with the call's outcome: done, or failed with the error class (never retried).
    No-op when rid is None (the open was unavailable). PROPAGATES a deliberate spend-refusal / ledger-LOCK (settle
    re-raises those, and the queue contract — see queue_depth — requires they halt), but SWALLOWS any other settle
    hiccup: a cleanup-time settle of an already-completed call must not crash the caller on a transient DB error."""
    if rid is None:
        return
    try:
        settle(rid, result if isinstance(result, dict) else {"error": "no result"})
    except Exception as e:
        import spendguard.manage.admission.admission_accessors as gate
        if gate.resolve_is_deliberate_stop(e):
            raise                                         # spend refusal / ledger lock → propagate (queue contract)
        import sys as _sys
        print(f"[spendguard] record_close: settle({rid}) hiccup swallowed ({type(e).__name__}: {str(e)[:60]}) — the "
              "record fails when its lease expires, never crashing this caller.", file=_sys.stderr)


def hold_free_recovery(intent, task, invoke, *, deadline_s, poll_s, deadline_at=None, wait_for_poll=None):
    """Hold a synchronous recovery in the existing durable queue until success or deadline.

    The active caller owns its lease; the drainer must not duplicate in-flight work. A deadline bounds
    admission of another attempt, never cancels an attempt already running.
    """
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_request_scope as ledger_request_scope
    from ...ledger_writer import require_ledger_writer_request_live
    if deadline_s <= 0:
        # No attempt is admitted, but its durable terminal bookkeeping still
        # uses the queue operation's independently configured storage budget.
        rid = record_open(intent, task, sla_s=deadline_s)
        end = time.monotonic() + deadline_s
    else:
        with ledger_request_scope(deadline_s=config.LEDGER_WRITE_TIMEOUT_S):
            rid = record_open(intent, task, sla_s=deadline_s)
            require_ledger_writer_request_live()
        end = time.monotonic() + deadline_s
    if deadline_at is not None:
        end = min(end, deadline_at)
    result = {"error": "free lane recovery deadline exhausted", "outcome": _execution_accessors.DEADLINE_EXCEEDED}
    polls = 0
    started = time.monotonic()
    try:
        if time.monotonic() < end:
            owned = {"id": rid, "worker": rid.worker, "lease_until": rid.lease_until}
            prior = _execution_accessors.bulk_fan_admission_context.get()
            admitted = False
            def record_hold_admission():
                nonlocal admitted
                if prior is not None and not prior[1]():
                    return False
                admitted = True
                longest = max(0.0, max(end, deadline_at or end) - time.monotonic())
                return admit_queue_owned_row(owned, execution_s=current[2].graced_budget(longest)
                                             if len(current) > 2 else longest)
            if prior is None:
                from spendguard.manage.routing import FanAdmissionClock
                bound = max(0.0, end - time.monotonic())
                clock = FanAdmissionClock([rid], admission_bound=bound, execution_bound=bound,
                                          monotonic=time.monotonic,
                                          admission_callback=lambda _index: record_hold_admission())
                current = (clock.admission_deadline, lambda: clock.record_fan_admission(rid),
                           clock.task_deadlines(rid))
            else:
                current = (prior[0], record_hold_admission, *prior[2:])
            token = _execution_accessors.bulk_fan_admission_context.set(current)
            try:
                while time.monotonic() < end:
                    result = invoke()
                    polls += 1
                    if admitted or (result.get("text") and not result.get("error")):
                        break
                    remaining = max(0.0, end - time.monotonic())
                    if remaining:
                        from . import lane_recovery
                        delay = max(poll_s, lane_recovery.lane_retry_delay(result, polls))
                        if wait_for_poll is None:
                            time.sleep(min(delay, remaining))
                        else:
                            if wait_for_poll(min(delay, remaining), end, time.sleep) is False:
                                break
            finally:
                _execution_accessors.bulk_fan_admission_context.reset(token)
        succeeded = bool(result.get("text") and not result.get("error"))
        result = {**result, "_free_hold_owner_finished": True,
                  "_free_hold": {"deadline_s": deadline_s, "elapsed_s": time.monotonic() - started,
                                 "polls": polls, "deadline_exhausted": not succeeded}}
        return result
    finally:
        record_close(rid, result)
        # A failed terminal write must not turn a completed/expired hold into a future purchase.
        from ...work_integrity import WorkIntegrityProof
        states = row_results([rid]) if rid is not None else {}
        terminal = [r for r, value in states.items() if value["state"] in ("done", "failed")]
        result.setdefault("_free_hold", {})["durable_disposition"] = bool(terminal)
        WorkIntegrityProof("free-hold-terminal").assert_work_partition([rid], [terminal])


def queue_depth():
    """Return queue counts; receipt rendering preserves ordinary read errors."""
    try:
        now = _iso(_utcnow())
        with contextlib.closing(_queue_readonly_preview_connection()) as c:
            rows = c.execute("SELECT state, COUNT(*) FROM lane_queue GROUP BY state").fetchall()
            from .lane_queue_collection import queue_collection_submission_counters
            metrics = queue_collection_submission_counters(c)
            parked = c.execute("SELECT COUNT(*) FROM lane_queue WHERE state='pending' AND defer_until IS NOT NULL "
                               "AND defer_until>?", (now,)).fetchone()
        out = {"pending": 0, "leased": 0, "admitted": 0, "queued_batch": 0, "done": 0, "failed": 0, "retired": 0}
        for st, n in rows:
            out[st] = n
        out.update({"total_enqueues": metrics[0] + metrics[1] + metrics[2],
                    "coalesced_enqueues": metrics[1] + metrics[2],
                    "claim_inflight_joins": metrics[1], "claim_finished_joins": metrics[2],
                    "resubmitted_enqueues": metrics[3]})
        out["parked"] = int(parked[0]) if parked else 0
        return out
    except Exception as error:
        from ... import provider_tokens as _pt
        if _RECEIPT_QUEUE_READ_STRICT.get() or _pt._stop_or_locked(error):
            raise
        if not pathlib.Path(config.lane_queue_db_path()).exists():
            return dict.fromkeys(("pending", "leased", "admitted", "queued_batch", "done", "failed", "retired", "parked",
                                  "total_enqueues", "coalesced_enqueues", "claim_inflight_joins",
                                  "claim_finished_joins", "resubmitted_enqueues"), 0)
        return {}


def _queue_archive_segment_paths(path):
    """Yield retained numbered segments in creation order, followed by the live archive."""
    import glob
    segments = []
    for candidate in glob.glob(glob.escape(path) + ".*"):
        suffix = candidate[len(path) + 1:]
        number = suffix.removesuffix(".gz")
        if number.isascii() and number.isdigit() and int(number) > 0 and suffix in (number, number + ".gz"):
            segments.append((int(number), candidate))
    return [candidate for _, candidate in sorted(segments)]


def _queue_archive_segments(path):
    """Read the retained segments and the current archive in creation order."""
    import gzip
    for candidate in _queue_archive_segment_paths(path):
        opener = gzip.open if candidate.endswith(".gz") else open
        with opener(candidate, "rt", encoding="utf-8") as stream:
            yield from stream
    try:
        with open(path, encoding="utf-8") as stream:
            yield from stream
    except FileNotFoundError:
        pass


def _queue_archive_index_path(path):
    """Keep the lookup index under the configured home, even for a custom archive."""
    import hashlib
    digest = hashlib.sha256(os.path.abspath(path).encode()).hexdigest()
    return pathlib.Path(config.HOME) / (QUEUE_ARCHIVE_INDEX_PREFIX + digest + ".sqlite3")


def _queue_archive_index_insert(connection, segment):
    """Add every key in a published segment to the index transaction."""
    import gzip
    if "full_copy" not in {row[1] for row in connection.execute("PRAGMA table_info(records)")}:
        connection.execute("ALTER TABLE records ADD COLUMN full_copy TEXT")
    if connection.execute("SELECT 1 FROM indexed_segments WHERE segment=?", (segment,)).fetchone():
        return
    opener = gzip.open if segment.endswith(".gz") else open
    with opener(segment, "rt", encoding="utf-8") as stream:
        for line in stream:
            try:
                record = json.loads(line)
                row_id = record.get("id")
            except (ValueError, TypeError, AttributeError):
                connection.execute("UPDATE metadata SET undecodable=undecodable+1")
                continue
            if isinstance(row_id, int):
                connection.execute("INSERT OR REPLACE INTO records (id, segment, full_copy) VALUES (?, ?, ?)",
                                   (row_id, segment, record.get("full_copy")))
    connection.execute("INSERT INTO indexed_segments VALUES (?)", (segment,))


def _queue_archive_index_schema(connection):
    """Create the compact queue key-to-segment index schema."""
    connection.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, segment TEXT NOT NULL, full_copy TEXT)")
    connection.execute("CREATE TABLE indexed_segments (segment TEXT PRIMARY KEY)")
    connection.execute("CREATE TABLE metadata (undecodable INTEGER NOT NULL)")
    connection.execute("INSERT INTO metadata VALUES (0)")


def _queue_archive_index_sync_directory(index_path):
    """Make a published index filename durable before its source can be removed."""
    directory_fd = os.open(index_path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _queue_archive_index_build(path, index_path):
    """Rebuild a missing index from all complete segments and publish it atomically."""
    import tempfile
    index_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=index_path.parent, prefix=index_path.name + ".")
    os.close(fd)
    try:
        with sqlite3.connect(temporary) as connection:
            _queue_archive_index_schema(connection)
            for segment in _queue_archive_segment_paths(path):
                _queue_archive_index_insert(connection, segment)
        os.replace(temporary, index_path)
        _queue_archive_index_sync_directory(index_path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _queue_archive_index_lookup(path, row_id):
    """Return indexed evidence or report that background repair is required."""
    import fcntl
    index_path = _queue_archive_index_path(path)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(index_path) + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if not index_path.exists():
                raise sqlite3.DatabaseError("missing queue archive index")
            with sqlite3.connect(index_path) as connection:
                row = connection.execute("SELECT segment FROM records WHERE id=?", (row_id,)).fetchone()
                undecodable = connection.execute("SELECT undecodable FROM metadata").fetchone()[0]
            if row and not os.path.isfile(row[0]):
                raise OSError("indexed queue segment is missing: " + row[0])
            return (row[0] if row else None), undecodable
        except (sqlite3.DatabaseError, IndexError, TypeError) as error:
            raise sqlite3.DatabaseError("queue archive index incomplete; background rebuild required") from error


def _queue_archive_index_rotation(path, segment, first_segment):
    """Index a published segment before its source is unlinked."""
    import fcntl
    index_path = _queue_archive_index_path(path)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(index_path) + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not index_path.exists():
            if first_segment:
                with sqlite3.connect(index_path) as connection:
                    _queue_archive_index_schema(connection)
                    _queue_archive_index_insert(connection, segment)
            return
        try:
            with sqlite3.connect(index_path) as connection:
                _queue_archive_index_insert(connection, segment)
        except sqlite3.DatabaseError:
            logging.getLogger(__name__).exception("Queue archive index is corrupt; background rebuild required")


def _queue_legacy_split_number(archive):
    """Choose the next numeric segment without retaining the directory listing."""
    directory, basename = os.path.split(os.path.abspath(archive))
    highest = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            prefix = basename + "."
            if entry.name.startswith(prefix):
                suffix = entry.name[len(prefix):].removesuffix(".gz")
                if suffix.isascii() and suffix.isdigit():
                    highest = max(highest, int(suffix))
    return highest + 1


def _queue_archive_bounded_row(payload, bound, *, preserve=True):
    """Preserve an oversized row durably and return its bounded, identifiable projection."""
    import gzip
    import hashlib
    if len(payload) <= bound:
        return payload
    digest = hashlib.sha256(payload).hexdigest()
    directory = pathlib.Path(config.HOME) / "queue-archive-oversized"
    destination = directory / (digest + ".json.gz")
    record = json.loads(payload)
    projection = {"id": record.get("id"), "truncated": True, "original_byte_length": len(payload),
                  "sha256": digest, "full_copy": str(destination)}
    encoded = (json.dumps(projection, separators=(",", ":")) + "\n").encode()
    if len(encoded) > bound:
        raise OSError("queue archive row exceeds segment bound including oversized row metadata")
    for key in ("state", "retired_state", "terminal_reason", "retired_reason", "created_ts", "updated_ts",
                "lease_until", "deadline_ts"):
        if key in record:
            candidate = {**projection, key: record[key]}
            candidate_encoded = (json.dumps(candidate, separators=(",", ":")) + "\n").encode()
            if len(candidate_encoded) <= bound:
                projection, encoded = candidate, candidate_encoded
    directory.mkdir(parents=True, exist_ok=True)
    if preserve:
        from ...store.configuration import publish_verified_gzip_segment
        publish_verified_gzip_segment(destination, payload)
    with gzip.open(destination, "rb") as saved:
        if hashlib.file_digest(saved, "sha256").hexdigest() != digest:
            raise OSError("oversized queue archive copy verification failed")
    return encoded


def _queue_read_oversized_copy(copy_path):
    """Read a retained oversized row only after verifying its content hash."""
    import gzip
    import hashlib
    with gzip.open(copy_path, "rb") as saved:
        payload = saved.read()
    if hashlib.sha256(payload).hexdigest() != pathlib.Path(copy_path).name.removesuffix(".json.gz"):
        raise OSError("oversized queue archive copy verification failed")
    return json.loads(payload)


def queue_archive_full_row(archive, row_id):
    """Return the verified full original of an indexed oversized row on request."""
    with sqlite3.connect(_queue_archive_index_path(archive)) as connection:
        row = connection.execute("SELECT full_copy FROM records WHERE id=?", (row_id,)).fetchone()
    if not row or not row[0]:
        return None
    return _queue_read_oversized_copy(row[0])


def _queue_legacy_split_write(archive, number, offset, bound):
    """Publish and read back one record-aligned bounded compressed segment."""
    with open(archive, "rb") as source:
        source.seek(offset)
        payload = source.read(bound + 1)
        if len(payload) > bound:
            end = payload.rfind(b"\n", 0, bound)
            if end < 0:
                # A row is indivisible: give an oversized row its own segment.
                source.seek(offset)
                payload = source.readline()
            else:
                payload = payload[:end + 1]
    source_length = len(payload)
    payload = _queue_archive_bounded_row(payload, bound)
    segment = f"{archive}.{number}.gz"
    from ...store.configuration import publish_verified_gzip_segment
    publish_verified_gzip_segment(segment, payload)
    return segment, source_length


def _queue_legacy_split_verify(archive, segment, offset, length):
    """Compare a retained segment with its unchanged source range before deletion."""
    import gzip
    with open(archive, "rb") as source, gzip.open(segment, "rb") as compressed:
        source.seek(offset)
        if _queue_archive_bounded_row(source.read(length), QUEUE_ACTIVE_ARCHIVE_MAX_BYTES,
                                      preserve=False) != compressed.read():
            raise OSError("legacy queue archive segment verification failed")


def _queue_legacy_split_unit(archive, index_path, building):
    """Split or verify one bounded legacy unit, persisting byte progress transactionally."""
    with sqlite3.connect(building) as connection:
        new_state = not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='progress'").fetchone()
        if new_state:
            connection.execute("BEGIN IMMEDIATE")
            stat = os.stat(archive)
            times = sqlite_file_times(stat)
            if times is None:
                raise OSError(f"legacy queue archive times outside SQLite range: {archive}")
            connection.execute("CREATE TABLE progress (device INTEGER, inode INTEGER, size INTEGER, mtime INTEGER, "
                               "offset INTEGER, next_number INTEGER)")
            connection.execute("CREATE TABLE pieces (segment TEXT PRIMARY KEY, offset INTEGER, length INTEGER, "
                               "verified INTEGER NOT NULL)")
            connection.execute("INSERT INTO progress VALUES (?, ?, ?, ?, ?, ?)",
                               (sqlite_file_identity_or_oserror(stat.st_dev), sqlite_file_identity_or_oserror(stat.st_ino), stat.st_size, times[0], 0,
                                _queue_legacy_split_number(archive)))
            connection.commit()
        device, inode, size, mtime, offset, number = connection.execute("SELECT * FROM progress").fetchone()
        if not os.path.exists(archive):
            if offset != size or connection.execute("SELECT 1 FROM pieces WHERE NOT verified").fetchone():
                raise OSError("legacy queue archive disappeared before verification")
        else:
            stat = os.stat(archive)
            if sqlite_file_times(stat) is None:
                raise OSError(f"legacy queue archive times outside SQLite range: {archive}")
            if (sqlite_file_identity_or_oserror(stat.st_dev), sqlite_file_identity_or_oserror(stat.st_ino),
                stat.st_size, stat.st_mtime_ns) != (device, inode, size, mtime):
                raise OSError("legacy queue archive changed during split")
            if offset < size:
                segment, length = _queue_legacy_split_write(archive, number, offset, QUEUE_ACTIVE_ARCHIVE_MAX_BYTES)
                _queue_archive_index_insert(connection, segment)
                connection.execute("INSERT INTO pieces VALUES (?, ?, ?, 0)", (segment, offset, length))
                connection.execute("UPDATE progress SET offset=?, next_number=?", (offset + length, number + 1))
                connection.execute("UPDATE rebuild_cursor SET number=?, suffix=?", (number, f"{number}.gz"))
                return {"state": "legacy_split", "complete": False, "indexed": 1, "cursor": offset + length}
            piece = connection.execute("SELECT segment, offset, length FROM pieces WHERE NOT verified "
                                       "ORDER BY offset LIMIT 1").fetchone()
            if piece:
                _queue_legacy_split_verify(archive, *piece)
                connection.execute("UPDATE pieces SET verified=1 WHERE segment=?", (piece[0],))
                return {"state": "legacy_split", "complete": False, "indexed": 1, "cursor": offset}
            os.unlink(archive)
            _queue_archive_index_sync_directory(pathlib.Path(archive))
        connection.execute("DROP TABLE pieces")
        connection.execute("DROP TABLE progress")
    return {"state": "legacy_split", "complete": False, "indexed": 0, "cursor": size}


def _queue_legacy_split_in_progress(building):
    """Detect a persisted split without opening an absent build database."""
    if not building.exists():
        return False
    with sqlite3.connect(building) as connection:
        return bool(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='progress'").fetchone())


def _queue_archive_index_saved_cursor(connection, archive):
    """Return the last completed segment name, including for older indexes."""
    present = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='rebuild_cursor'"
    ).fetchone()
    if not present:
        return None
    row = connection.execute("SELECT suffix FROM rebuild_cursor").fetchone()
    return os.path.basename(archive) + "." + row[0] if row and row[0] else None


def maintain_queue_archive_index_batch(archive_path=None):
    """Backfill at most one legacy segment per queue-owner maintenance pass."""
    import fcntl
    archive = str(archive_path or config.HOME / QUEUE_ARCHIVE_FILENAME)
    index_path = _queue_archive_index_path(archive)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    building = pathlib.Path(str(index_path) + ".building")
    with open(str(index_path) + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        resumed_build = building.exists()
        try:
            splitting = _queue_legacy_split_in_progress(building)
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_ERROR:
                raise
            logging.getLogger(__name__).warning("Resetting interrupted queue archive index backfill: %s", error)
            building.unlink(missing_ok=True)
            return {"state": "reset", "segments_indexed": 0, "complete": False, "indexed": 0,
                    "error": str(error)}
        except sqlite3.DatabaseError as error:
            logging.getLogger(__name__).warning("Resetting damaged queue archive build: %s", error)
            building.unlink(missing_ok=True)
            return {"state": "reset", "complete": False, "indexed": 0, "cursor": None, "error": str(error)}
        oversized = os.path.exists(archive) and os.path.getsize(archive) > QUEUE_ACTIVE_ARCHIVE_MAX_BYTES
        if splitting:
            return {**_queue_legacy_split_unit(archive, index_path, building), "resumed_build": resumed_build}
        if oversized and index_path.exists():
            index_path.unlink()
        if index_path.exists():
            try:
                with sqlite3.connect(index_path) as connection:
                    connection.execute("SELECT undecodable FROM metadata").fetchone()[0]
                    connection.execute("SELECT id, segment FROM records LIMIT 1").fetchone()
                    cursor = _queue_archive_index_saved_cursor(connection, archive)
            except (sqlite3.DatabaseError, IndexError, TypeError):
                index_path.unlink()
            else:
                if building.exists():
                    building.unlink()
                return {"state": "complete", "segments_indexed": 0, "indexed": 0,
                        "cursor": cursor, "complete": True, "resumed_build": resumed_build}
        try:
            remaining = _queue_archive_index_backfill_one(building, archive)
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_ERROR:
                raise
            logging.getLogger(__name__).warning("Resetting interrupted queue archive index backfill: %s", error)
            building.unlink(missing_ok=True)
            return {"state": "reset", "segments_indexed": 0, "complete": False, "indexed": 0,
                    "error": str(error)}
        except sqlite3.DatabaseError as error:
            logging.getLogger(__name__).warning("Resetting interrupted queue archive index backfill: %s", error)
            building.unlink(missing_ok=True)
            return {"state": "reset", "segments_indexed": 0, "complete": False, "indexed": 0,
                    "cursor": None, "error": str(error)}
        if remaining:
            return {"state": "backfill", "segments_indexed": 1, "indexed": 1,
                    "cursor": os.path.basename(remaining[0]), "complete": False, "resumed_build": resumed_build}
        if oversized:
            return {**_queue_legacy_split_unit(archive, index_path, building), "resumed_build": resumed_build}
        with sqlite3.connect(building) as connection:
            cursor = _queue_archive_index_saved_cursor(connection, archive)
        os.replace(building, index_path)
        _queue_archive_index_sync_directory(index_path)
        return {"state": "complete", "segments_indexed": 0, "indexed": 0, "cursor": cursor,
                "complete": True, "resumed_build": resumed_build}


def _queue_archive_index_backfill_one(building, archive):
    """Commit one segment and its numeric cursor in the same transaction."""
    new_index = not building.exists()
    with sqlite3.connect(building) as connection:
        if new_index:
            connection.execute("BEGIN IMMEDIATE")
            _queue_archive_index_schema(connection)
            connection.execute("CREATE TABLE rebuild_cursor (number INTEGER NOT NULL, suffix TEXT NOT NULL)")
            connection.execute("INSERT INTO rebuild_cursor VALUES (0, '')")
        cursor = connection.execute("SELECT number, suffix FROM rebuild_cursor").fetchone()
        directory, basename = os.path.split(os.path.abspath(archive))
        candidate = None
        prefix = basename + "."
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.startswith(prefix):
                    continue
                suffix = entry.name[len(prefix):]
                number = suffix.removesuffix(".gz")
                if not (number.isascii() and number.isdigit() and int(number) > 0 and
                        suffix in (number, number + ".gz")):
                    continue
                item = (int(number), suffix)
                if item > tuple(cursor) and (candidate is None or item < candidate):
                    candidate = item
        if candidate:
            segment = os.path.join(directory, prefix + candidate[1])
            _queue_archive_index_insert(connection, segment)
            connection.execute("UPDATE rebuild_cursor SET number=?, suffix=?", candidate)
    return [segment] if candidate else []


def _queue_archive_candidate_lines(candidate, active_archive):
    """Read the complete active file only if it fits the archive bound."""
    if candidate == active_archive:
        with open(candidate, "rb") as stream:
            payload = stream.read(QUEUE_ACTIVE_ARCHIVE_MAX_BYTES + 1)
        if len(payload) > QUEUE_ACTIVE_ARCHIVE_MAX_BYTES:
            raise OSError("active queue archive exceeds its bound; owner rotation required")
        yield from iter_jsonl_records(payload.decode("utf-8"))
    else:
        import gzip
        opener = gzip.open if candidate.endswith(".gz") else open
        with opener(candidate, "rt", encoding="utf-8") as stream:
            yield from stream


def queue_row_status(row_id, archive_path=None, *, include_full=False):
    """Disposition for one enqueue handle, including all retained archive segments."""
    try:
        row_id = int(row_id)
    except (TypeError, ValueError):
        return {"id": row_id, "disposition": "not_found"}
    columns = ("id", "state", "terminal_reason", "created_ts", "updated_ts", "lease_until", "deadline_ts")
    outcome = None
    try:
        import contextlib
        with contextlib.closing(_queue_readonly_preview_connection()) as queue_connection:
            row = queue_connection.execute(
                f"SELECT {','.join(columns)} FROM lane_queue WHERE id=?", (row_id,)).fetchone()
            if not row:
                from .lane_queue_collection import queue_collection_outcome_status
                outcome = queue_collection_outcome_status(queue_connection, row_id)
                if outcome and archive_path is None:
                    return outcome
        if row:
            record = dict(zip(columns, row))
            disposition = "queued" if record["state"] in ("pending", "queued_batch") else record["state"]
            reason = QUEUE_PROMPT_EXPIRED_MESSAGE if disposition == "prompt_expired" else record["terminal_reason"]
            return {"id": row_id, "disposition": disposition, "reason": reason,
                    "created_ts": record["created_ts"], "updated_ts": record["updated_ts"],
                    "lease_until": record["lease_until"], "deadline_ts": record["deadline_ts"], "source": "live"}
    except Exception as error:
        return {"id": row_id, "disposition": "indeterminate", "reason": "queue_read_unavailable",
                "detail": str(error)}
    archive = archive_path or str(config.HOME / QUEUE_ARCHIVE_FILENAME)
    archived_record = None
    archive_undecodable_lines = 0
    try:
        segment, archive_undecodable_lines = _queue_archive_index_lookup(archive, row_id)
        paths = ([segment] if segment else []) + [archive]
        for candidate in paths:
            try:
                for line in _queue_archive_candidate_lines(candidate, archive):
                    try:
                        record = json.loads(line)
                    except (ValueError, TypeError):
                        if candidate == archive:
                            archive_undecodable_lines += 1
                        continue
                    if record.get("id") == row_id:
                        archived_record = record
            except FileNotFoundError:
                if candidate != archive:
                    raise
    except (OSError, EOFError, UnicodeError, sqlite3.DatabaseError) as error:
        return {"id": row_id, "disposition": "indeterminate", "reason": "archive_unreadable", "detail": str(error)}
    if archived_record is None:
        if outcome:
            return outcome
        if archive_undecodable_lines:
            import sys as _sysqrs                 # NAMED trace: unreadable archive evidence makes absence unknowable
            print("[spendguard] lane_queue.queue_row_status: %d undecodable archive line(s) while looking for row "
                  "%s in %s; disposition is indeterminate"
                  % (archive_undecodable_lines, row_id, archive), file=_sysqrs.stderr, flush=True)
            return {"id": row_id, "disposition": "indeterminate", "reason": "archive_unreadable",
                    "undecodable": archive_undecodable_lines, "archive": archive}
        return {"id": row_id, "disposition": "not_found"}
    if include_full and archived_record.get("truncated"):
        try:
            archived_record = _queue_read_oversized_copy(archived_record["full_copy"])
        except (OSError, EOFError, UnicodeError, ValueError, KeyError) as error:
            return {"id": row_id, "disposition": "indeterminate", "reason": "archive_unreadable", "detail": str(error)}
    state = archived_record.get("retired_state") or archived_record.get("state")
    disposition = "queued" if state in ("pending", "queued_batch") else state
    result = {"id": row_id, "disposition": disposition,
            "reason": archived_record.get("retired_reason") or archived_record.get("terminal_reason"),
            "created_ts": archived_record.get("created_ts"), "updated_ts": archived_record.get("updated_ts"),
            "lease_until": archived_record.get("lease_until"), "deadline_ts": archived_record.get("deadline_ts"),
            "source": "archive"}
    if include_full:
        result["record"] = archived_record
    return result


def pending_counts(realtime_only=True):
    """{intent: pending_count} — the per-INTENT durable backlog the queue planner offloads/paces (queue_planner.tick).
    queue_depth() answers 'how much is queued'; this answers 'of WHAT', keyed by intent (the queue's routing unit), so
    a per-vendor 429 forecast can reach intent-keyed rows. `realtime_only` skips rows already on the async batch path
    (sla_class='batch'), since those are what an offload would MOVE work onto, not from. A spend refusal / ledger LOCK
    propagates; any other hiccup returns {} (a status read never crashes a caller)."""
    try:
        with _queue_op() as c:
            if realtime_only:
                rows = c.execute("SELECT intent, COUNT(*) FROM lane_queue INDEXED BY "
                                 + QUEUE_TERMINAL_RETENTION_INDEX_NAME + " WHERE state='pending' AND "
                                 "COALESCE(sla_class,'realtime')!='batch' GROUP BY intent").fetchall()
            else:
                rows = c.execute("SELECT intent, COUNT(*) FROM lane_queue INDEXED BY "
                                 + QUEUE_TERMINAL_RETENTION_INDEX_NAME + " WHERE state='pending' "
                                 "GROUP BY intent").fetchall()
        return {r[0]: int(r[1]) for r in rows if r[0]}
    except Exception as _e:
        from ... import provider_tokens as _pt
        if _pt._stop_or_locked(_e):
            raise
        return {}


def _bound_archive(path, max_mb=None, force=False):
    """Publish a verified compressed segment before removing the live archive.

    Call under the queue write transaction, which serializes archive writers and rotation.
    A crash after publishing can duplicate records but cannot discard them.
    """
    import gzip
    import hashlib
    import shutil
    import tempfile
    configured_mb = float(max_mb if max_mb is not None else _qcfg("queue_archive_max_mb", ARCHIVE_MAX_MB_DEFAULT))
    cap_bytes = min(QUEUE_ACTIVE_ARCHIVE_MAX_BYTES, configured_mb * 1024 * 1024) if configured_mb > 0 else QUEUE_ACTIVE_ARCHIVE_MAX_BYTES
    if not os.path.exists(path) or (not force and os.path.getsize(path) < cap_bytes):
        return
    directory = os.path.dirname(os.path.abspath(path))
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=os.path.basename(path) + ".segment-")
    try:
        with os.fdopen(fd, "wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb") as compressed, open(path, "rb") as source:
                shutil.copyfileobj(source, compressed)
            raw.flush()
            os.fsync(raw.fileno())
        with open(path, "rb") as source, gzip.open(temporary, "rb") as compressed:
            if hashlib.file_digest(source, "sha256").digest() != hashlib.file_digest(compressed, "sha256").digest():
                raise OSError("queue archive segment verification failed")
        number = 1
        while os.path.exists(f"{path}.{number}") or os.path.exists(f"{path}.{number}.gz"):
            number += 1
        segment = f"{path}.{number}.gz"
        os.link(temporary, segment)
        _queue_archive_index_rotation(path, segment, number == 1)
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
            os.unlink(path)
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        os.unlink(temporary)


def _queue_meta_get(key, default=None):
    """Read durable queue metadata; a store hiccup returns the caller's safe default."""
    try:
        with _queue_op() as c:
            row = c.execute("SELECT value FROM lane_queue_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default
    except Exception:
        return default


def _queue_meta_set(key, value):
    """Persist queue metadata, reporting failure without raising into a caller."""
    try:
        with _queue_op() as c:
            c.execute("INSERT OR REPLACE INTO lane_queue_meta(key,value) VALUES(?,?)", (key, str(value)))
        return True
    except Exception:
        return False


def _append_durable_queue_archive(archive_path, records):
    """Copy and verify a chunk on stable storage before its live rows may be deleted.

    Errors deliberately propagate to purge's rollback. Directory fsync also makes a newly
    created archive's name durable. A retry may append duplicates, but never loses live data.
    """
    if os.path.exists(archive_path) and os.path.getsize(archive_path) > QUEUE_ACTIVE_ARCHIVE_MAX_BYTES:
        raise OSError("active queue archive exceeds its bound; bounded owner migration required")
    lines = [_queue_archive_bounded_row((json.dumps(record) + "\n").encode(),
                                        QUEUE_ACTIVE_ARCHIVE_MAX_BYTES).decode() for record in records]
    _bound_archive(archive_path)
    pending = []
    pending_bytes = os.path.getsize(archive_path) if os.path.exists(archive_path) else 0
    for line in lines:
        line_bytes = len(line.encode("utf-8"))
        if pending_bytes and pending_bytes + line_bytes >= QUEUE_ACTIVE_ARCHIVE_MAX_BYTES:
            if pending:
                _write_durable_queue_archive_payload(archive_path, "".join(pending))
            _bound_archive(archive_path, force=True)
            pending, pending_bytes = [], 0
        pending.append(line)
        pending_bytes += line_bytes
        if pending_bytes >= QUEUE_ACTIVE_ARCHIVE_MAX_BYTES:
            _write_durable_queue_archive_payload(archive_path, "".join(pending))
            _bound_archive(archive_path, max_mb=0)
            pending, pending_bytes = [], 0
    if pending:
        _write_durable_queue_archive_payload(archive_path, "".join(pending))
        _bound_archive(archive_path)


def _write_durable_queue_archive_payload(archive_path, payload):
    """Persist and verify one bounded group of archive rows."""
    with open(archive_path, "a+", encoding="utf-8") as archive:
        archive.seek(0, os.SEEK_END)
        start = archive.tell()
        archive.write(payload)
        archive.flush()
        os.fsync(archive.fileno())
        archive.seek(start)
        if archive.read() != payload:
            raise OSError("queue archive readback verification failed")
        directory_fd = os.open(os.path.dirname(os.path.abspath(archive_path)), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def purge_due(min_interval_s=None):
    """True if purge should run now — decouples the O(terminal-rows) purge from the O(batch) drain cycle. purge used to
    run EVERY drain (every 300s), scanning the whole terminal set under the ledger write lock; it only needs to run
    periodically. Tracks the last run in durable queue metadata across processes and restarts. Config
    advisor.queue_purge_min_interval_s; default 1h."""
    iv = float(min_interval_s if min_interval_s is not None else _qcfg("queue_purge_min_interval_s", PURGE_MIN_INTERVAL_S_DEFAULT))
    try:
        stamp = float(_queue_meta_get(QUEUE_PURGE_STAMP_KEY, 0.0))
        # This measures the age of the purge stamp persisted across processes.
        return not (time.time() - stamp < max(0.0, iv))
    except (TypeError, ValueError, OverflowError):
        return True


def _archive_then_delete_queue_pass(where_sql, where_parameters, archive_path, chunk):
    """Run one fixed structural retirement pass in bounded archive-before-delete transactions."""
    cols = QUEUE_ARCHIVE_COLUMNS
    archived = deleted = 0
    while True:
        with _queue_op() as queue_connection:
            queue_connection.execute("BEGIN IMMEDIATE")
            try:
                rows = queue_connection.execute(
                    f"SELECT {','.join(cols)} FROM lane_queue WHERE {where_sql} ORDER BY updated_ts,id LIMIT ?",
                    (*where_parameters, chunk)).fetchall()
                if not rows:
                    queue_connection.execute("COMMIT")
                    break
                _append_durable_queue_archive(archive_path, [dict(zip(cols, row)) for row in rows])
                _bound_archive(archive_path)
                from .lane_queue_collection import retain_expired_queue_outcomes
                retain_expired_queue_outcomes(queue_connection, [row[0] for row in rows], _iso(_utcnow()))
                queue_connection.executemany("DELETE FROM lane_queue WHERE id=?", [(row[0],) for row in rows])
                queue_connection.execute("COMMIT")
            except Exception:
                _roll_back_open_queue_transaction(queue_connection)
                raise
        archived += len(rows)
        deleted += len(rows)
        if len(rows) < chunk:
            break
    return {"archived": archived, "deleted": deleted}


def _expire_blocked_queue_prompts(chunk):
    """Clear expired blocked prompts in bounded transactions, preserving their refusal."""
    retention = float(_qcfg("queue_blocked_retention_days", QUEUE_BLOCKED_RETENTION_DAYS_DEFAULT))
    cutoff = int((_utcnow() - datetime.timedelta(days=retention)).timestamp() * QUEUE_MILLISECONDS_PER_SECOND)
    expired = 0
    while True:
        with _queue_op() as connection:
            cursor = connection.execute(
                "UPDATE lane_queue SET state='prompt_expired',task=NULL,system=NULL,"
                "terminal_ts=COALESCE(terminal_ts,updated_ts) WHERE id IN "
                "(SELECT id FROM lane_queue WHERE state='gate_blocked' AND updated_utc_ms<? "
                "ORDER BY updated_utc_ms,id LIMIT ?)", (cutoff, chunk))
            count = cursor.rowcount
        expired += count
        if count < chunk:
            return expired


def _reclaim_queue_freelist(vacuum_pages=None):
    """Reclaim free queue pages under the queue writer lease; never opens the spend ledger."""
    pages = max(1, int(vacuum_pages if vacuum_pages is not None else
                       _qcfg("queue_vacuum_pages", QUEUE_VACUUM_PAGES_DEFAULT)))
    database_path = config.lane_queue_db_path()
    bytes_before = os.path.getsize(database_path) if os.path.exists(database_path) else 0
    with _queue_op() as queue_connection:
        page_size = int(queue_connection.execute("PRAGMA page_size").fetchone()[0])
        freelist_before = int(queue_connection.execute("PRAGMA freelist_count").fetchone()[0])
        previous_timeout = int(queue_connection.execute("PRAGMA busy_timeout").fetchone()[0])
        queue_connection.execute(f"PRAGMA busy_timeout={QUEUE_RECLAIM_BUSY_TIMEOUT_MS}")
        reclaim_deadline = time.monotonic() + float(_qcfg("queue_reclaim_timeout_s", QUEUE_RECLAIM_TIMEOUT_S_DEFAULT))
        queue_connection.set_progress_handler(lambda: time.monotonic() >= reclaim_deadline,
                                              QUEUE_RECLAIM_PROGRESS_OPS)
        try:
            page_count = int(queue_connection.execute("PRAGMA page_count").fetchone()[0])
            minimum = max(0, int(_qcfg("queue_reclaim_min_free_pages", QUEUE_RECLAIM_MIN_FREE_PAGES_DEFAULT)))
            mode = "skipped"
            if freelist_before > minimum and queue_connection.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
                queue_connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
                queue_connection.execute("VACUUM")
                mode = "vacuum"
            elif freelist_before > minimum:
                mode = "incremental"
            pages_to_reclaim = min(pages, freelist_before) if mode == "incremental" else 0
            for _ in range(pages_to_reclaim):
                before_step = int(queue_connection.execute("PRAGMA freelist_count").fetchone()[0])
                queue_connection.execute("PRAGMA incremental_vacuum(1)")
                after_step = int(queue_connection.execute("PRAGMA freelist_count").fetchone()[0])
                if after_step >= before_step:
                    break
            queue_connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            freelist_after = int(queue_connection.execute("PRAGMA freelist_count").fetchone()[0])
            pages_after = int(queue_connection.execute("PRAGMA page_count").fetchone()[0])
        finally:
            queue_connection.set_progress_handler(None, 0)
            queue_connection.execute(f"PRAGMA busy_timeout={previous_timeout}")
    bytes_after = os.path.getsize(database_path) if os.path.exists(database_path) else 0
    physical_bytes_reclaimed = max(0, bytes_before - bytes_after)
    logical_bytes_reclaimed = max(0, freelist_before - freelist_after) * page_size
    return {"freelist_before": freelist_before, "freelist_after": freelist_after,
            "mode": mode, "pages_freed": max(0, page_count - pages_after),
            "bytes_before": bytes_before, "bytes_after": bytes_after,
            "physical_bytes_reclaimed": physical_bytes_reclaimed,
            "bytes_reclaimed": max(physical_bytes_reclaimed, logical_bytes_reclaimed)}


def _archive_then_retire_stale_queue_pass(where_sql, where_parameters, archive_path, chunk, now):
    """Archive stale live rows in their original form, then retain them as queryable terminal rows."""
    columns = QUEUE_ARCHIVE_COLUMNS
    archived = retired = 0
    while True:
        with _queue_op() as queue_connection:
            queue_connection.execute("BEGIN IMMEDIATE")
            try:
                rows = queue_connection.execute(
                    f"SELECT {','.join(columns)} FROM lane_queue WHERE {where_sql} ORDER BY updated_ts,id LIMIT ?",
                    (*where_parameters, chunk)).fetchall()
                if not rows:
                    queue_connection.execute("COMMIT")
                    break
                records = []
                updates = []
                for row in rows:
                    record = dict(zip(columns, row))
                    reason = "stale_deadline" if record["deadline_ts"] and record["deadline_ts"] < now else "stale_age"
                    records.append({**record, "retired_state": "retired", "retired_reason": reason})
                    updates.append((reason, now, now, row[0]))
                _append_durable_queue_archive(archive_path, records)
                _bound_archive(archive_path)
                queue_connection.executemany(
                    "UPDATE lane_queue SET state='retired',terminal_reason=?,terminal_ts=?,updated_ts=?,"
                    "lease_until=NULL,worker=NULL,task=NULL,result=NULL,result_payload=NULL "
                    "WHERE id=?", updates)
                queue_connection.execute("COMMIT")
            except Exception:
                _roll_back_open_queue_transaction(queue_connection)
                raise
        archived += len(rows)
        retired += len(rows)
        if len(rows) < chunk:
            break
    return {"archived": archived, "retired": retired, "deleted": 0}


def purge(retain_days=None, archive_path=None, chunk=None, stale_days=None):
    """Archive then delete two distinct structural classes: stale live work, then retained terminal history.

    Stale work is pending, or leased only when its lease is expired, and is retired when its declared deadline has
    passed or its creation age exceeds ``stale_days``.  Terminal rows retain the established ``retain_days`` policy.
    Both passes use separate bounded ``BEGIN IMMEDIATE`` chunks and the same durable archive. Returns per-class and
    aggregate counts (or a named error); never raises.

    Each chunk is a SHORT `BEGIN IMMEDIATE` txn (archive-before-delete preserved per chunk) that releases the write
    lock between chunks, so purging a large backlog never holds the ledger-grade lock for minutes nor fetches the
    whole match-set into memory — the (state, updated_ts) index makes the per-chunk SELECT a bounded range scan. At
    worst a crash between a chunk's archive-append and its delete-commit re-logs that chunk next run (a harmless dup in
    an append-only audit); it can never DELETE before its archive copy is fsynced and verified."""
    retain_days = float(retain_days if retain_days is not None else _qcfg("queue_retain_days", RETAIN_DAYS_DEFAULT))
    stale_days = float(stale_days if stale_days is not None else _qcfg("queue_stale_days", QUEUE_STALE_DAYS_DEFAULT))
    now = _iso(_utcnow())
    terminal_cutoff = _iso(_utcnow() - datetime.timedelta(days=retain_days))
    stale_cutoff = _iso(_utcnow() - datetime.timedelta(days=stale_days))
    archive_path = archive_path or str(config.HOME / QUEUE_ARCHIVE_FILENAME)
    chunk = max(1, int(chunk if chunk is not None else _qcfg("queue_purge_chunk", PURGE_CHUNK_DEFAULT)))
    stale_result = {"archived": 0, "retired": 0, "deleted": 0}
    terminal_result = {"archived": 0, "deleted": 0}
    try:
        _expire_blocked_queue_prompts(chunk)
        stale_result = _archive_then_retire_stale_queue_pass(
            "state IN ('pending','leased') AND (state='pending' OR lease_until<?) "
            "AND ((deadline_ts IS NOT NULL AND deadline_ts<?) OR created_ts<?)",
            (now, now, stale_cutoff), archive_path, chunk, now)
        terminal_result = _archive_then_delete_queue_pass(
            "state IN ('done','failed','retired') AND COALESCE(terminal_ts,created_ts)<?",
            (terminal_cutoff,), archive_path, chunk)
        from .lane_queue_collection import purge_queue_collection_outcomes
        purge_queue_collection_outcomes(sys.modules[__name__], terminal_cutoff, chunk)
        reclaim_result = _reclaim_queue_freelist()
        # This queue metadata instant is persisted.
        if not _queue_meta_set(QUEUE_PURGE_STAMP_KEY, time.time()):
            return {"stale": stale_result, "terminal": terminal_result,
                    "archived": stale_result["archived"] + terminal_result["archived"],
                    "deleted": stale_result["deleted"] + terminal_result["deleted"],
                    "reclaim": reclaim_result, "error": "purge throttle stamp could not be persisted"}
        return {"stale": stale_result, "terminal": terminal_result,
                "archived": stale_result["archived"] + terminal_result["archived"],
                "deleted": stale_result["deleted"] + terminal_result["deleted"], "archive": archive_path,
                "reclaim": reclaim_result}
    except Exception as e:
        return {"stale": stale_result, "terminal": terminal_result,
                "archived": stale_result["archived"] + terminal_result["archived"],
                "deleted": stale_result["deleted"] + terminal_result["deleted"], "error": str(e)[:120]}


def queue_management_plan(stale_days=None, retain_days=None):
    """Read-only, grouped preview for one manager tick; rows are summarized, never dumped."""
    stale_days = float(stale_days if stale_days is not None else _qcfg("queue_stale_days", QUEUE_STALE_DAYS_DEFAULT))
    retain_days = float(retain_days if retain_days is not None else _qcfg("queue_retain_days", RETAIN_DAYS_DEFAULT))
    now_dt = _utcnow()
    now = _iso(now_dt)
    stale_cutoff = _iso(now_dt - datetime.timedelta(days=stale_days))
    terminal_cutoff = _iso(now_dt - datetime.timedelta(days=retain_days))
    try:
        import contextlib
        with contextlib.closing(_queue_readonly_preview_connection()) as queue_connection:
            expired = queue_connection.execute(
                "SELECT state,intent,COUNT(*),MIN(created_ts),MAX(created_ts) FROM lane_queue "
                "WHERE state='leased' AND lease_until<? GROUP BY state,intent ORDER BY state,intent", (now,)).fetchall()
            stale = queue_connection.execute(
                "SELECT state,intent,COUNT(*),MIN(created_ts),MAX(created_ts) FROM lane_queue INDEXED BY "
                + QUEUE_BLOCKED_EXPIRY_INDEX_NAME + " "
                "WHERE state IN ('pending','leased') AND (state='pending' OR lease_until<?) "
                "AND ((deadline_ts IS NOT NULL AND deadline_ts<?) OR created_ts<?) "
                "GROUP BY state,intent ORDER BY state,intent", (now, now, stale_cutoff)).fetchall()
            terminal = queue_connection.execute(
                "SELECT state,intent,COUNT(*),MIN(COALESCE(terminal_ts,created_ts)),MAX(COALESCE(terminal_ts,created_ts)) FROM lane_queue INDEXED BY "
                + QUEUE_BLOCKED_EXPIRY_INDEX_NAME + " "
                "WHERE state IN ('done','failed','retired') AND COALESCE(terminal_ts,created_ts)<? GROUP BY state,intent ORDER BY state,intent",
                (terminal_cutoff,)).fetchall()
            ready = queue_connection.execute(
                "SELECT COUNT(*) FROM lane_queue INDEXED BY " + QUEUE_TERMINAL_RETENTION_INDEX_NAME + " WHERE state='pending' "
                "AND (defer_until IS NULL OR defer_until<=?)", (now,)).fetchone()[0]
        grouped = lambda rows: [{"state": row[0], "intent": row[1], "count": row[2],
                                 "oldest_ts": row[3], "newest_ts": row[4]} for row in rows]
        return {"expired_leases": grouped(expired), "stale_live": grouped(stale),
                "terminal_retention": grouped(terminal), "ready_pending": int(ready),
                "stale_days": stale_days, "retain_days": retain_days}
    except Exception as error:
        return {"error": str(error)[:120], "stale_days": stale_days, "retain_days": retain_days}


def read_background_maintenance_status():
    """Read compact background maintenance outcomes without opening the ledger."""
    from ...store.configuration import home_dir
    from ...platform import read_snapshot_maintenance_status
    path = pathlib.Path(home_dir()) / MAINTENANCE_STATUS_FILENAME
    try:
        status = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        status = {"latest": {}, "history": []}
    status.setdefault("latest", {}).update(read_snapshot_maintenance_status(path)["latest"])
    status.setdefault("history", [])
    return status


def record_background_maintenance_outcome(name, result, duration, error=None, *, deadline_at=None):
    """Atomically retain the latest outcome and a bounded history under the home."""
    from ...store.configuration import home_dir
    path = pathlib.Path(home_dir()) / MAINTENANCE_STATUS_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    from ...platform import BackgroundOwnerLockError
    try:
        import fcntl
    except ImportError as lock_error:
        raise BackgroundOwnerLockError(f"maintenance status lock: unavailable: {lock_error}") from lock_error
    if deadline_at is None:
        deadline_at = _MAINTENANCE_STATUS_DEADLINE.get()
    if deadline_at is None:
        deadline_at = time.monotonic() + QUEUE_MAINTENANCE_TICK_BUDGET_SECONDS_DEFAULT
    try:
        status_lock = path.with_suffix(path.suffix + ".lock").open("a")
    except OSError as lock_error:
        raise BackgroundOwnerLockError(f"maintenance status lock: open: {lock_error}") from lock_error
    try:
        while True:
            try:
                fcntl.flock(status_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as lock_error:
                if lock_error.errno not in (errno.EAGAIN, errno.EACCES):
                    raise BackgroundOwnerLockError(f"maintenance status lock: acquire: {lock_error}") from lock_error
                remaining = deadline_at - time.monotonic()
                if remaining <= 0:
                    return
                time.sleep(min(remaining, MAINTENANCE_LOCK_RETRY_SECONDS))
                if time.monotonic() >= deadline_at:
                    return
        status = read_background_maintenance_status()
        timestamp = _iso(_utcnow())
        if name == "full_snapshot_retention" and isinstance(result, dict):
            previous = (status["latest"].get(name) or {}).get("result") or {}
            result = dict(result)
            if result.get("status") == "deferred":
                result["deferral_count"] = previous.get("deferral_count", 0) + 1
                result["deferral_started_at"] = previous.get("deferral_started_at") or timestamp
                if "prunable_backlog" not in result:
                    result["prunable_backlog"] = previous.get("prunable_backlog", 0)
                    result["prunable_backlog_growing"] = previous.get("prunable_backlog_growing", False)
                else:
                    result["prunable_backlog_growing"] = result["prunable_backlog"] > previous.get(
                        "prunable_backlog", result["prunable_backlog"])
            else:
                backlog = result.get("prunable_backlog", 0)
                result["prunable_backlog"] = backlog
                result["prunable_backlog_growing"] = backlog > previous.get("prunable_backlog", backlog)
        outcome = {"name": name, "timestamp": timestamp, "duration_seconds": duration,
                   "result": result, "error": error if isinstance(error, dict) or error is None else
                   {"class": type(error).__name__, "message": str(error)}}
        if name == "full_snapshot_retention":
            _publish_snapshot_maintenance_outcome(path, outcome)
            return
        status["latest"][name] = outcome
        if name == "ledger_space" and isinstance(result, dict) and result.get("status") == "complete":
            status["ledger_space_last_complete"] = outcome
        status["history"] = (status["history"] + [outcome])[-MAINTENANCE_HISTORY_LIMIT:]
        temporary = path.with_suffix(path.suffix + ".new")
        temporary.write_text(json.dumps(status, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, path)

    finally:
        try:
            status_lock.close()
        except OSError as lock_error:
            raise BackgroundOwnerLockError(f"maintenance status lock: close: {lock_error}") from lock_error


def _publish_snapshot_maintenance_outcome(path, outcome):
    """Publish while the snapshot owner lock is held."""
    from ...platform import publish_snapshot_maintenance_outcome
    return publish_snapshot_maintenance_outcome(path, outcome)


def run_recorded_background_maintenance(name, operation):
    """Run one background operation and persist success or its exception."""
    started = time.monotonic()
    try:
        result = operation()
    except Exception as error:
        from ...platform import BackgroundOwnerLockError
        if isinstance(error, BackgroundOwnerLockError):
            raise
        record_background_maintenance_outcome(
            name, getattr(error, "archive_maintenance_progress", None), time.monotonic() - started, error)
        raise
    record_background_maintenance_outcome(name, result, time.monotonic() - started)
    return result


def read_ledger_space_report() -> dict:
    """Read the latest background ledger space report without opening the ledger."""
    status = read_background_maintenance_status()
    attempt = status["latest"].get("ledger_space")
    if not attempt:
        return {"status": "not yet measured"}
    result = dict(attempt.get("result") or {"status": "unavailable"})
    result["measured_at" if result["status"] == "complete" else "attempted_at"] = attempt["timestamp"]
    complete = status.get("ledger_space_last_complete")
    if result["status"] != "complete" and complete:
        result["last_complete"] = {**complete["result"], "measured_at": complete["timestamp"]}
    return result


def maintain_ledger_space_report(budget_seconds=MAINTENANCE_MIGRATION_BUDGET_SECONDS, *, full_tick_available=True):
    """Advance a bounded measurement; schedule new cycles from the last completion."""
    from ...store.spend_search import LedgerReadTimeout, measure_ledger_space
    status = read_background_maintenance_status()
    latest = status["latest"].get("ledger_space")
    previous = (latest or {}).get("result") or {}
    cycle = previous.get("cycle")
    complete = status.get("ledger_space_last_complete")
    interval = float(_qcfg("ledger_space_interval_seconds", config.LEDGER_SPACE_INTERVAL_SECONDS_DEFAULT))
    if not cycle and complete and (_utcnow() - datetime.datetime.fromisoformat(complete["timestamp"])).total_seconds() < interval:
        return {"status": "not due"}
    started = time.monotonic()
    try:
        if budget_seconds <= 0:
            result = previous if cycle else {"status": "deferred"}
        elif not pathlib.Path(config.db_path()).exists():
            result = {"status": "UNAVAILABLE", "reason": "ledger absent"}
        else:
            result = measure_ledger_space(config.db_path(), budget_seconds, cycle=cycle,
                                          full_tick_available=full_tick_available)
    except LedgerReadTimeout:
        result = previous if cycle else {"status": "deferred"}
    except Exception as error:
        record_background_maintenance_outcome("ledger_space", None, time.monotonic() - started, error)
        raise
    record_background_maintenance_outcome("ledger_space", result, time.monotonic() - started)
    return result


def run_maintenance_batches(operation, budget_seconds, *, connection=None):
    """Run short, independently committed batches until exhausted or time expires."""
    started = time.monotonic()
    moved = 0
    exhausted = False
    while time.monotonic() - started < budget_seconds:
        if connection is not None:
            remaining = max(0.0, budget_seconds - (time.monotonic() - started))
            connection.execute(f"PRAGMA busy_timeout={int(remaining * QUEUE_MILLISECONDS_PER_SECOND)}")
        try:
            count = operation()
        except sqlite3.OperationalError as error:
            code = getattr(error, "sqlite_errorcode", None)
            if connection is None or code is None or code & 0xff not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            if connection.in_transaction:
                connection.rollback()
            remaining = budget_seconds - (time.monotonic() - started)
            if remaining > 0:
                time.sleep(min(remaining, MAINTENANCE_LOCK_RETRY_SECONDS))
                if time.monotonic() - started < budget_seconds:
                    continue
            duration = time.monotonic() - started
            return {"moved": moved, "remaining": None, "status": "lock_contention",
                    "rows_per_second": moved / duration if duration else 0.0}
        moved += count
        if not count:
            exhausted = True
            break
    duration = time.monotonic() - started
    return {"moved": moved, "remaining": 0 if exhausted else None,
            "rows_per_second": moved / duration if duration else 0.0}


def run_archive_index_maintenance_batches(operation, budget_seconds=MAINTENANCE_MIGRATION_BUDGET_SECONDS, *, status_name=None, pass_deadline=False, deadline_at=None):
    """Run whole index units under the existing maintenance deadline."""
    prior = read_background_maintenance_status()["latest"].get(status_name, {}).get("result") or {}
    latest = {**prior, "complete": False}
    started = time.monotonic()
    deadline = min(started + budget_seconds, deadline_at) if deadline_at is not None else started + budget_seconds
    budget_seconds = max(0.0, deadline - started)
    units_done = 0

    def advance_archive_unit():
        nonlocal units_done
        update = operation(deadline) if pass_deadline else operation()
        old_cursor = latest.get("cursor")
        new_cursor = update.get("cursor")
        if new_cursor is None and old_cursor is not None:
            update["cursor"] = old_cursor
        elif (isinstance(old_cursor, int) and isinstance(new_cursor, int)
              and latest.get("state") == update.get("state") and new_cursor < old_cursor):
            update["cursor"] = old_cursor
        latest.pop("deferred", None)
        latest.update(update)
        if latest.get("error"):
            raise RuntimeError(latest["error"])
        count = int(not latest["complete"] and not latest.get("deferred"))
        units_done += count
        return count

    try:
        progress = run_maintenance_batches(advance_archive_unit, budget_seconds)
    except Exception as error:
        duration = time.monotonic() - started
        error.archive_maintenance_progress = {
            "units_done": units_done, "cursor": latest.get("cursor"),
            "units_per_second": units_done / duration if duration else 0.0,
            "complete": False, "last_error": {"class": type(error).__name__, "message": str(error)},
        }
        raise
    return {**latest, "units_done": progress["moved"], "cursor": latest.get("cursor"),
            "units_per_second": progress["rows_per_second"], "complete": latest["complete"],
            "last_error": None}


def maintain_retired_ledger_storage(*, deadline_at=None):
    """Perform one bounded background ledger-maintenance pass, when a ledger exists."""
    path = pathlib.Path(config.db_path())
    if not path.exists():
        return None
    from ...store.money_ledger import drain_retired_rollup_journal_batch
    from ...store.call_corpus import migrate_retained_content_batch
    from ...store.call_corpus import backfill_call_io_metadata_batch
    from ...store.call_corpus import maintain_reasoning_identity_index_batch
    started = time.monotonic()
    if deadline_at is None:
        deadline_at = started + MAINTENANCE_MIGRATION_BUDGET_SECONDS
    try:
        connection = config.open_ledger_maintenance_connection(
            path, read_only=False, timeout=max(0.0, deadline_at - time.monotonic()))
    except Exception as error:
        record_background_maintenance_outcome("ledger_connection", None, time.monotonic() - started, error)
        raise
    try:
        results = {}
        failures = []
        if time.monotonic() < deadline_at:
            try:
                results["call_search_index"] = run_recorded_background_maintenance(
                    "call_search_indexes", lambda: maintain_call_search_index(connection))
            except Exception as error:
                if connection.in_transaction:
                    connection.rollback()
                failures.append(error)
        for name, field, operation in (
                ("retired_rollup_journal", "retired_rollup_rows", drain_retired_rollup_journal_batch),
                ("retained_call_content", "content_rows", migrate_retained_content_batch),
                ("call_io_metadata", "call_io_metadata_rows", backfill_call_io_metadata_batch),
                ("reasoning_identity_index", "reasoning_identity_rows", maintain_reasoning_identity_index_batch)):
            try:
                remaining = max(0.0, deadline_at - time.monotonic())
                if not remaining:
                    result = {"status": "deferred", "moved": 0}
                    record_background_maintenance_outcome(name, result, 0.0)
                else:
                    result = run_recorded_background_maintenance(
                        name, lambda operation=operation, remaining=remaining: run_maintenance_batches(
                            lambda: operation(connection), remaining, connection=connection))
                results[field] = result["moved"]
            except Exception as error:
                if connection.in_transaction:
                    connection.rollback()
                from ...platform import BackgroundOwnerLockError
                if isinstance(error, BackgroundOwnerLockError):
                    raise
                failures.append(error)
        if time.monotonic() < deadline_at:
            connection.execute("PRAGMA wal_checkpoint(PASSIVE)")
        if failures:
            raise failures[0]
        return results
    finally:
        connection.close()


def run_queue_background_maintenance(*, deadline_at=None):
    """Run the serialized maintenance tick with one shared deadline."""
    if deadline_at is None:
        deadline_at = time.monotonic() + float(_qcfg(
            "maintenance_tick_budget_seconds", QUEUE_MAINTENANCE_TICK_BUDGET_SECONDS_DEFAULT))
    token = _MAINTENANCE_STATUS_DEADLINE.set(deadline_at)
    try:
        return _run_queue_background_maintenance_locked(deadline_at=deadline_at)
    finally:
        _MAINTENANCE_STATUS_DEADLINE.reset(token)


def _run_queue_background_maintenance_locked(*, deadline_at):
    """Serialize tick work with drains; verify snapshots under a separate owner lock."""
    lock_fd = _acquire_drain_lock()
    if lock_fd is None:
        return []
    if lock_fd < 0:
        from ...platform import BackgroundOwnerLockError
        raise BackgroundOwnerLockError("queue maintenance writer lock unavailable")
    try:
        errors = []
        from ...platform import (maintain_gate_audit_index_batch,
                                 maintain_legacy_submission_archive, run_scheduled_home_reclaim)
        from ...store.configuration import LOG
        from ...analyze.spend_reporting import refresh_receipt_render_snapshot
        from ...manage.admission import retain_verified_full_snapshots
        from ...manage.admission import maintain_true_down_restore_index_batch
        from ...manage.token_operations import durable_execution_store_root, maintain_delegate_archive_index_batch
        from ...store.money_ledger import maintain_closed_day_rollups
        from ...store.reference_data import maintain_requested_lane_listing
        if deadline_at is None:
            deadline_at = time.monotonic() + float(_qcfg(
                "maintenance_tick_budget_seconds", QUEUE_MAINTENANCE_TICK_BUDGET_SECONDS_DEFAULT))
        latest = read_background_maintenance_status().get("latest", {}).get("receipt_render_snapshot", {})
        last_refresh = latest.get("timestamp")
        interval = float(_qcfg("receipt_refresh_interval_seconds", RECEIPT_REFRESH_INTERVAL_SECONDS_DEFAULT))
        receipt_deferred = (latest.get("result") or {}).get("status") == "deferred"
        receipt_due = (receipt_deferred or not last_refresh
                       or (_utcnow() - datetime.datetime.fromisoformat(last_refresh)).total_seconds() >= interval)
        backfill_result = {"status": "deferred"}
        for name, operation in (("queue_search_indexes", lambda: maintain_queue_search_index_from_owner(deadline_at)),
                                ("lane_listing_refresh", lambda: maintain_requested_lane_listing(deadline_at=deadline_at)),
                                ("ledger_space", lambda: maintain_ledger_space_report(
                                    budget_seconds=max(0.0, deadline_at - time.monotonic()),
                                    full_tick_available=True)),
                                ("ledger", lambda: maintain_retired_ledger_storage(deadline_at=deadline_at)),
                                ("closed_day_rollup_backfill", lambda: maintain_closed_day_rollups(
                                    config.db_path(), deadline_at=deadline_at)),
                                ("receipt_render_snapshot", lambda: refresh_receipt_render_snapshot(
                                    deadline_s=max(0.0, deadline_at - time.monotonic()) * RECEIPT_MAINTENANCE_SHARE,
                                    maintenance_interval_s=interval)),
                                ("home_reclaim", lambda: run_scheduled_home_reclaim(deadline_at=deadline_at)),
                                ("delegate_archive_index_backfill", lambda: run_archive_index_maintenance_batches(
                                    lambda: maintain_delegate_archive_index_batch(durable_execution_store_root()),
                                    status_name="delegate_archive_index_backfill", deadline_at=deadline_at)),
                                ("true_down_restore_index_backfill", lambda: run_archive_index_maintenance_batches(
                                    maintain_true_down_restore_index_batch, status_name="true_down_restore_index_backfill", deadline_at=deadline_at)),
                                ("gate_audit_index_backfill", lambda: run_archive_index_maintenance_batches(
                                    lambda: maintain_gate_audit_index_batch(LOG), status_name="gate_audit_index_backfill", deadline_at=deadline_at)),
                                ("legacy_submission_archive_index", lambda: run_archive_index_maintenance_batches(
                                    lambda deadline: maintain_legacy_submission_archive(config.HOME, deadline=deadline),
                                    status_name="legacy_submission_archive_index", pass_deadline=True, deadline_at=deadline_at)),
                                ("queue_archive_index_backfill", lambda: run_archive_index_maintenance_batches(
                                    maintain_queue_archive_index_batch, status_name="queue_archive_index_backfill", deadline_at=deadline_at))):
            if name == "receipt_render_snapshot" and not receipt_due:
                continue
            try:
                if (name == "receipt_render_snapshot" and isinstance(backfill_result, dict)
                        and backfill_result.get("status") != "complete"
                        and not backfill_result.get("receipt_backfill_complete")):
                    record_background_maintenance_outcome(name, {
                        "status": "deferred", "reason": "rollup_backfill_incomplete",
                        "frontier": backfill_result.get("frontier"), "cell_seconds": {}}, 0.0)
                    continue
                if time.monotonic() >= deadline_at:
                    deferred = {"status": "deferred", "reason": "tick deadline"}
                    if name == "receipt_render_snapshot":
                        deferred["cell_seconds"] = {}
                    record_background_maintenance_outcome(name, deferred, 0.0)
                elif name == "ledger_space":
                    operation()
                else:
                    result = run_recorded_background_maintenance(name, operation)
                    if name == "closed_day_rollup_backfill":
                        backfill_result = result
            except Exception as error:
                from ...platform import BackgroundOwnerLockError
                if isinstance(error, BackgroundOwnerLockError):
                    raise
                if (isinstance(error, sqlite3.OperationalError)
                        and getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT
                        and getattr(error, "maintenance_deadline_interrupted", False)
                        and getattr(error, "maintenance_deadline_at", None) == deadline_at):
                    record_background_maintenance_outcome(name, {"status": "deferred", "reason": "tick deadline"}, 0.0)
                    continue
                diagnostic = {"step": name, "class": type(error).__name__, "message": str(error),
                              "traceback": traceback.format_exc()[-MAINTENANCE_TRACEBACK_CHARACTER_LIMIT:]}
                errors.append(diagnostic)
                record_background_maintenance_outcome(name, None, 0.0, diagnostic)
                logging.getLogger(__name__).exception("Background maintenance failed: %s", name)
    finally:
        _release_drain_lock(lock_fd)
    if time.monotonic() >= deadline_at:
        return errors
    from ...store.configuration import home_dir
    snapshot_home = pathlib.Path(home_dir())
    from ...platform import BackgroundOwnerLockError
    try:
        snapshot_home.mkdir(parents=True, exist_ok=True)
        snapshot_lock = _acquire_queue_file_lock(snapshot_home / "lane_queue.snapshot_retention.lock")
    except (OSError, ValueError) as error:
        raise BackgroundOwnerLockError(f"snapshot retention writer lock: {error}") from error
    if snapshot_lock is not None and snapshot_lock < 0:
        raise BackgroundOwnerLockError("snapshot retention writer lock unavailable")
    if snapshot_lock is None:
        return errors
    try:
        run_recorded_background_maintenance("full_snapshot_retention", lambda: retain_verified_full_snapshots(
            budget_seconds=float(_qcfg("full_snapshot_verification_budget_seconds",
                                       QUEUE_SNAPSHOT_VERIFICATION_BUDGET_SECONDS_DEFAULT)),
            deadline_at=deadline_at))
    except Exception as error:
        from ...platform import BackgroundOwnerLockError
        if isinstance(error, BackgroundOwnerLockError):
            raise
        diagnostic = {"step": "full_snapshot_retention", "class": type(error).__name__, "message": str(error),
                      "traceback": traceback.format_exc()[-MAINTENANCE_TRACEBACK_CHARACTER_LIMIT:]}
        errors.append(diagnostic)
        record_background_maintenance_outcome("full_snapshot_retention", None, 0.0, diagnostic)
        logging.getLogger(__name__).exception("Background maintenance failed: full_snapshot_retention")
    finally:
        _release_queue_file_lock(snapshot_lock)
    return errors


def manage_queue_tick(execute=False, process=True, stale_days=None, *, background_maintenance=False):
    """Clean every tick, then conditionally run one bounded, load-gated foreground drain."""
    plan = queue_management_plan(stale_days=stale_days)
    report = {"mode": "execute" if execute else "dry-run", "plan": plan, "reclaim": None, "purge": None,
              "process": {"requested": bool(process), "invoked": False}}
    if plan.get("error"):
        report["error"] = plan["error"]
        return report
    ceiling = float(_qcfg("queue_load_ceiling", QUEUE_LOAD_CEILING_DEFAULT))
    report["process"]["overloaded"] = _overloaded(ceiling)
    if not execute:
        report["process"]["would_invoke"] = bool(process and plan["ready_pending"] > 0
                                                    and not report["process"]["overloaded"])
        return report
    if background_maintenance:
        maintenance_started = time.monotonic()
        try:
            maintenance_deadline = maintenance_started + float(_qcfg(
                "maintenance_tick_budget_seconds", QUEUE_MAINTENANCE_TICK_BUDGET_SECONDS_DEFAULT))
            maintenance_errors = run_queue_background_maintenance(deadline_at=maintenance_deadline)
        except Exception as error:
            from ...platform import BackgroundOwnerLockError
            if isinstance(error, BackgroundOwnerLockError):
                raise
            maintenance_errors = [{"step": "queue_maintenance", "class": type(error).__name__, "message": str(error),
                                   "traceback": traceback.format_exc()[-MAINTENANCE_TRACEBACK_CHARACTER_LIMIT:]}]
        report["maintenance_errors"] = maintenance_errors
        record_background_maintenance_outcome(
            "queue_maintenance", maintenance_errors, time.monotonic() - maintenance_started,
            maintenance_errors[0] if maintenance_errors else None, deadline_at=maintenance_deadline)
    report["reclaim"] = reclaim_expired_leases()
    if report["reclaim"].get("error"):
        report["error"] = report["reclaim"]["error"]
        return report
    report["purge"] = purge(stale_days=stale_days)
    if report["purge"].get("error"):
        report["error"] = report["purge"]["error"]
        return report
    depth_after_cleanup = queue_depth()
    ready_after_cleanup = max(0, int(depth_after_cleanup.get("pending", 0))
                              - int(depth_after_cleanup.get("parked", 0)))
    report["process"]["ready_pending_after_cleanup"] = ready_after_cleanup
    report["process"]["overloaded"] = _overloaded(ceiling)
    if process and ready_after_cleanup > 0 and report["process"]["overloaded"]:
        record_overload_skip(ceiling)
        report["process"]["skipped"] = "overloaded"
    if process and ready_after_cleanup > 0 and not report["process"]["overloaded"]:
        report["process"]["invoked"] = True
        report["process"]["drain"] = drain(
            forever=False,
            idle_rounds=int(_qcfg("queue_manager_idle_rounds", QUEUE_MANAGER_IDLE_ROUNDS_DEFAULT)),
            load_ceiling=ceiling,
            max_iters=int(_qcfg("queue_manager_max_iters", QUEUE_MANAGER_MAX_ITERS_DEFAULT)))
    return report


QUEUE_LOAD_CEILING_DEFAULT = 0.0
OVERLOAD_HISTORY_KEY = "overload_skip_history"


def record_overload_skip(ceiling):
    """Persist the number and dates of local-load processing skips."""
    import json
    now = _iso(_utcnow())
    with _queue_op() as connection:
        row = connection.execute("SELECT value FROM lane_queue_meta WHERE key=?", (OVERLOAD_HISTORY_KEY,)).fetchone()
        history = json.loads(row[0]) if row else {"count": 0, "first_ts": now}
        history.update(count=history["count"] + 1, last_ts=now, ceiling=float(ceiling))
        connection.execute("INSERT OR REPLACE INTO lane_queue_meta(key,value) VALUES(?,?)",
                           (OVERLOAD_HISTORY_KEY, json.dumps(history)))
    return history


def read_overload_skip():
    """Read persistent skip evidence; storage or corruption errors remain visible."""
    import json
    with contextlib.closing(_queue_readonly_preview_connection()) as connection:
        row = connection.execute("SELECT value FROM lane_queue_meta WHERE key=?", (OVERLOAD_HISTORY_KEY,)).fetchone()
    return json.loads(row[0]) if row else None


def _overloaded(ceiling):
    """True if the local machine's 1-min load exceeds `ceiling` (>0). The 'local CPU saturation' guard — a drainer
    should not pile subprocess lanes onto a box that is already thrashing. False when ceiling is off (≤0) or load
    is unavailable (e.g. some platforms lack getloadavg)."""
    if not ceiling or ceiling <= 0:
        return False
    try:
        return os.getloadavg()[0] > float(ceiling)
    except (OSError, AttributeError):
        return False


def _acquire_drain_lock():
    """Return the drain lock, or None when another owner holds it."""
    return _acquire_queue_file_lock(config.HOME / "lane_queue.drain.lock")


def _acquire_queue_file_lock(path):
    """Acquire a nonblocking queue owner lock; return the existing drain sentinels on failure."""
    from spendguard.platform import acquire_background_owner_file_lock

    return acquire_background_owner_file_lock(path)


def _release_drain_lock(fd):
    """Release the drain owner lock."""
    _release_queue_file_lock(fd)


def _release_queue_file_lock(fd):
    """Close a queue owner lock, ignoring unavailable-lock sentinels."""
    if fd is None or fd < 0:
        return
    try:
        import os as _os
        _os.close(fd)
    except OSError as error:
        from ...platform import BackgroundOwnerLockError
        raise BackgroundOwnerLockError(f"queue owner lock release: {error}") from error


def drain(worker=None, batch=None, lease_s=None, idle_rounds=None, idle_sleep=None,
          load_ceiling=None, forever=False, max_iters=None):
    """Lease → run via lane_balance.bulk_delegate → settle, repeatedly. FOREGROUND (forever=False): stop after
    `idle_rounds` consecutive empty leases (the queue is drained). DAEMON (forever=True): keep waiting for new work.
    Respects a local load ceiling (pauses leasing while the machine is overloaded). `max_iters` hard-caps total loop
    passes (a safety stop for bounded drains / tests / a persistently-overloaded box that would otherwise spin).
    Returns a summary {ran, done, failed, billed, by_lane, rounds} (rounds = passes that actually ran work).
    A capped stop with unfinished or unknown work also returns capped=True and remaining_at_cap counts
    (None means the status read was unavailable). Never
    raises out.

    Reuses the whole existing execution path — governor admission, bandit routing, $0 plan-served, API fallback —
    so the queue adds admission, durability, priority and crash-recovery on top."""
    from spendguard.platform import platform_accessors as _platform_accessors
    from ...launchd_labels import LANE_DRAIN_LAUNCHD_LABEL
    _platform_accessors.resolve_register_consumer(role=_platform_accessors.CONSUMER_ROLE_DAEMON,
                            supervision_mode=_platform_accessors.SUPERVISION_LAUNCHD,
                            supervision_ref=LANE_DRAIN_LAUNCHD_LABEL)
    _lock_fd = _acquire_drain_lock()
    if _lock_fd is None:                                     # another drain already running → don't start a second one
        return {"ran": 0, "done": 0, "failed": 0, "billed": 0, "by_lane": {}, "rounds": 0,
                "skipped": "another drain is already running (single-instance lock held)"}
    try:
        return _drain_locked(worker, batch, lease_s, idle_rounds, idle_sleep, load_ceiling, forever, max_iters)
    finally:
        _release_drain_lock(_lock_fd)                        # F6: ALWAYS release, even on a propagated deliberate-stop


def _drain_locked(worker, batch, lease_s, idle_rounds, idle_sleep, load_ceiling, forever, max_iters):
    """The drain loop, run by drain() while it holds the single-instance lock. Separated so drain() can release that
    lock in a `finally` no matter how this exits — a normal return OR a propagated deliberate-stop raise (without this,
    an exception leaked the lock FD and, in a long-lived daemon, permanently wedged the queue — F6)."""
    from ... import dispatch
    saved_queue_batch = _qcfg("queue_batch", 0)
    saved_global_batch = dispatch._limit("global_concurrency", None)
    configured_batch = batch if batch is not None else saved_queue_batch or saved_global_batch
    configured_source = ("caller batch" if batch is not None else
                         "saved queue.queue_batch" if saved_queue_batch else
                         "saved dispatch.global_concurrency" if saved_global_batch else None)
    lease_s = float(lease_s if lease_s is not None else _qcfg("queue_lease_s", LEASE_S_DEFAULT))
    idle_rounds = int(idle_rounds if idle_rounds is not None else _qcfg("queue_idle_rounds", IDLE_ROUNDS_DEFAULT))
    idle_sleep = float(idle_sleep if idle_sleep is not None else _qcfg("queue_idle_sleep", IDLE_SLEEP_DEFAULT))
    ceiling = load_ceiling if load_ceiling is not None else _qcfg("queue_load_ceiling", QUEUE_LOAD_CEILING_DEFAULT)
    worker = worker or f"drain-{os.getpid()}"
    s = {"ran": 0, "done": 0, "failed": 0, "billed": 0, "by_lane": {}, "rounds": 0}
    idle = iters = 0
    _last_poll = LANE_DRAIN_NEVER_RAN                                    # throttle for the batch_tracker poll (below)
    _last_dedup = LANE_DRAIN_NEVER_RAN                                   # throttle for the consumer-side dedup (below)
    unknown_probes = {}

    def selected_queue_batch_width(intent, ready_count):
        current_width = routing_accessors.resolve_queue_plan_drain_width(
            {intent: ready_count}, dispatch, unknown_probes)
        s["batch_width"] = current_width
        s["batch_width_source"] = "selected intent live plan admission and free-memory/open-file thread bound"
        return current_width

    while True:
        if forever:
            from spendguard.platform import platform_accessors as _platform_accessors
            _platform_accessors.resolve_exit_if_stale()
        iters += 1
        if max_iters is not None and iters > int(max_iters):
            # NAMED, not a silent ceiling (F2): if work REMAINS when the cap ends the drain, say so — the durable rows
            # persist for the next drain / lease-recovery (never lost), but a caller must not read a capped stop as "all
            # done". Quiet when nothing remains (a bounded drain that finished cleanly).
            _qd = queue_depth()
            remaining = {state: _qd.get(state) for state in ("pending", "leased", "admitted", "queued_batch")}
            if any(value is None or value > 0 for value in remaining.values()):
                s["capped"] = True
                s["remaining_at_cap"] = remaining
                import sys as _sysd
                print("[spendguard] drain: max_iters=%d ceiling reached with work REMAINING "
                      "(pending=%s, leased=%s, admitted=%s, queued_batch=%s; None=unknown) — stopping this drain; "
                      "the durable rows persist for the next drain."
                      % (int(max_iters), remaining["pending"], remaining["leased"], remaining["admitted"], remaining["queued_batch"]),
                      file=_sysd.stderr, flush=True)
            break                                                       # hard stop (bounded drains / tests / wedged pause)
        if _overloaded(ceiling):
            if not forever:
                record_overload_skip(ceiling)
                s["skipped"] = "overloaded"
                break
            if idle_sleep > 0:
                time.sleep(idle_sleep)                                  # machine thrashing → hold off leasing, re-check
            continue
        # CONSUMER-SIDE DEDUP (before leasing): fingerprint NULL-fp rows (old-enqueuer inserts) and settle
        # dups-of-done from cache ($0), so the drain NEVER re-buys finished work regardless of the enqueuer's version.
        # THROTTLED (queue.dedup_interval_s, default 60s) — cheap when idle (empty backfill + no-match UPDATE), runs on
        # iteration 1 (covers a bounded foreground drain) and periodically (covers a long daemon's arriving rows). A
        # deliberate spend/lock stop propagates; any other hiccup never blocks draining.
        if time.monotonic() - _last_dedup >= float(_qcfg("queue_dedup_interval_s", 60.0)):
            _last_dedup = time.monotonic()
            try:
                _dd = dedup_pending_against_done()
                if _dd.get("settled") or _dd.get("fingerprinted"):
                    import sys as _sysdd
                    print("[spendguard] drain: content-addressed dedup — fingerprinted %d, settled-from-cache %d "
                          "(no re-buy)" % (_dd.get("fingerprinted", 0), _dd.get("settled", 0)),
                          file=_sysdd.stderr, flush=True)
            except Exception as _dde:
                import spendguard.manage.admission.admission_accessors as _gdd
                if _gdd.resolve_is_deliberate_stop(_dde):
                    raise
        if configured_batch is not None:
            current_batch = int(configured_batch)
            s["batch_width"] = current_batch
            s["batch_width_source"] = configured_source
            rows = lease(current_batch, worker=worker, lease_s=lease_s)
        else:
            rows = lease(selected_queue_batch_width, worker=worker, lease_s=lease_s)
        if not rows:
            idle += 1
            if not forever and idle >= idle_rounds:
                break                                                   # foreground: backlog drained, done
            if idle_sleep > 0:
                time.sleep(idle_sleep)
            continue
        idle = 0
        s["rounds"] += 1
        # PLANNER CONSULT (C, $0, NO execution): a cheap governor read each round so a PREDICTED 429 is visible DURING
        # the drain, pointing at `spendguard plan-queue` for the full offload plan. forecast() only reads live state; it
        # never spends and never mutates the queue. Config-gated (queue.planner_tick, default on); a hiccup never breaks
        # the drain. The ACTING half (auto-submit the offload) is the separate, config-gated, estimate-first C3 executor.
        if _qcfg("queue_planner_tick", 1):
            try:
                from . import queue_planner
                _fc = queue_planner.forecast()
                if _fc.get("at_risk"):
                    import sys as _sysqp
                    print("[spendguard] queue planner: %d vendor(s) at 429-risk (%s) — see `spendguard plan-queue`"
                          % (len(_fc["at_risk"]), ", ".join(_fc["at_risk"][:5])), file=_sysqp.stderr, flush=True)
            except Exception as _ce:
                import spendguard.manage.admission.admission_accessors as _gce
                if _gce.resolve_is_deliberate_stop(_ce):
                    raise                                               # a refusal/deadline/containment HALTS, not pass
        # BATCH-TRACKER POLL (C3b) — settle ready batch offloads (out-of-order) + fail over expired ones. THROTTLED
        # (queue.planner_poll_s, default 30s) because batches take minutes→24h, so a per-round status poll would over-hit
        # the provider. $0 + NO submit (poll never spends); a deliberate stop propagates. Default on (queue.planner_poll).
        if _qcfg("queue_planner_poll", 1) and (time.monotonic() - _last_poll) >= float(_qcfg("queue_planner_poll_s", 30)):
            _last_poll = time.monotonic()
            try:
                _execution_accessors.resolve_poll()
            except Exception as _pe:
                import spendguard.manage.admission.admission_accessors as _gpe
                if _gpe.resolve_is_deliberate_stop(_pe):
                    raise
        intent = rows[0]["intent"]
        # a leased batch is intent-uniform but may mix system/reasoning/sla_class — GROUP so bulk_delegate gets a
        # faithful (system, reasoning) per sub-batch AND a uniform sla_class, rather than silently applying the first
        # row's to all (no shortcut). sla_class flows to the governor so a 'batch' drain yields the realtime reserve.
        groups = {}
        for r in rows:
            groups.setdefault((r.get("system"), r.get("reasoning"), r.get("sla_class"), r.get("gate_sig")), []).append(r)
        unsettled = list(rows)                       # groups run one after another, so a later group's rows wait leased
        for (sys_, rea, sla_, gate_sig), grp in groups.items():
            live_claims = list(unsettled)
            unsettled = [row for row in unsettled if row not in grp]
            try:
                _require_queue_gate(intent, gate_sig, len(grp))
            except _queue_gate_exception():
                blocked = _record_blocked_queue_rows(grp)
                s["gate_blocked"] = s.get("gate_blocked", 0) + blocked
                s["lost_lease"] = s.get("lost_lease", 0) + len(grp) - blocked
                continue
            with keep_queue_claims_owned(live_claims, lease_s):
                results = routing_accessors.resolve_bulk_delegate([g["task"] for g in grp], intent, system=sys_, reasoning=rea,
                                                                  deadline_s=lease_s, sla_class=sla_, record_route=False,
                                                                  gate_sig=gate_sig, refuse_billed=True, on_miss="error",
                                                                  admission_callback=lambda index, owned=grp: admit_queue_owned_row(owned[index]))  # these ARE
            #                                       the queue rows — don't let each per-task _execution_accessors.resolve_call open a 2nd row
            for g, res in zip(grp, results):
                res = res if isinstance(res, dict) else {"error": "no result"}
                if not settle(g["id"], res, worker=g["worker"], lease_until=g["lease_until"]):
                    s["lost_lease"] = s.get("lost_lease", 0) + 1
                    continue
                s["ran"] += 1
                if res.get("text") and not res.get("error"):
                    s["done"] += 1
                    ln = res.get("lane")
                    if ln:
                        s["by_lane"][ln] = s["by_lane"].get(ln, 0) + 1
                else:
                    s["failed"] += 1
                if res.get("billed"):
                    s["billed"] += 1
            if configured_batch is None and results and all(
                    isinstance(res, dict) and res.get("text") for res in results):
                unknown_probes[intent] = unknown_probes.get(intent, 1) + len(results)
    optimize_queue_db()          # refresh planner stats ONCE at drain completion (periodic, never per-op) — now on the
    #                              small lane_queue.db, not the 4.4GB ledger, so ANALYZE is cheap
    return s                     # the single-instance lock is released in drain()'s finally (F6)


from . import token_operations_accessors

token_operations_accessors.set_queue_depth_resolver(queue_depth)
token_operations_accessors.set_pending_counts_resolver(pending_counts)


def queue_receipt_segment() -> str:
    """Durable lane-queue backlog for the receipt: 'N pending · M leased' when work is waiting to drain onto idle
    lanes, else '' (nothing queued). Guarded — a queue read never breaks the receipt."""
    try:
        token = _RECEIPT_QUEUE_READ_STRICT.set(True)
        try:
            d = queue_depth()
        finally:
            _RECEIPT_QUEUE_READ_STRICT.reset(token)
        bits = [f"{d[k]} {k}" for k in ("pending", "leased", "failed") if d.get(k)]
        return " · ".join(bits)
    except Exception as error:
        from ...egress import ReceiptSectionUnavailable
        unavailable = ReceiptSectionUnavailable(error)
        return f"lane queue unavailable: {unavailable.reason} (count unknown)"


def queue_gate_warning_lines() -> list:
    """Report blocked queue cohorts and the available producer-side gate workflow."""
    try:
        groups = queue_gate_blocked_summary()
    except Exception as error:
        from ...egress import ReceiptSectionUnavailable
        unavailable = ReceiptSectionUnavailable(error)
        return [f"🔴 lane queue gate diagnostics unavailable: {unavailable.reason} (count unknown)"]
    return _queue_gate_warning_lines_for_groups(groups)


def _queue_gate_warning_lines_for_groups(groups) -> list:
    """Format already-read gate cohorts without another queue read."""
    import shlex
    import sys
    from datetime import datetime, timezone

    lines = []
    for group in groups:
        oldest = group.get("oldest_ts")
        try:
            created = datetime.fromisoformat(oldest.replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            age = str(datetime.now(timezone.utc) - created).split(".")[0]
        except (AttributeError, TypeError, ValueError):
            age = "unknown"
        lines.append(f"🔴 lane queue ungated: {group['intent']} · {group['count']} rows · "
                     f"oldest age {age} (since {oldest}); {group.get('reason', 'gate unavailable')}")
        if not group.get("reauthorizable", True):
            lines.append("  Nothing to recover: these record calls their own process made, no caller is waiting, and "
                         "nothing will run them. Blocked prompts are cleared by the queue's retention rule.")
            continue
        lines.append("  Establish this producer's signature with bulkgate.gated_batch: estimate → test → eval; "
                     "no CLI command is available to establish it.")
        recovery = ("import sys; "
                    "from spendguard.manage.token_operations import lane_queue; "
                    "lane_queue.bind_queue_intent_gate(sys.argv[1], sys.argv[2]); "
                    "lane_queue.reauthorize_queue_intent(sys.argv[1], sys.argv[2])")
        lines.append("  After evaluation, bind and recover with: "
                     f"{shlex.quote(sys.executable)} -c {shlex.quote(recovery)} "
                     f"{shlex.quote(group['intent'])} '<FRESH_GATE_SIGNATURE>'")
    return lines



def _queue_receipt_visibility_lines(failures=None):
    """Show queue depth and state-specific advice from the existing diagnostics."""
    out = []
    try:
        token = _RECEIPT_QUEUE_READ_STRICT.set(True)
        try:
            depth = queue_depth()
        finally:
            _RECEIPT_QUEUE_READ_STRICT.reset(token)
    except Exception as error:
        depth = None
        from ...egress import ReceiptSectionUnavailable
        unavailable = ReceiptSectionUnavailable(error)
        out.append(f"lane queue unavailable: {unavailable.reason} (count unknown)")
        if failures is not None:
            failures.append(unavailable)
    if depth == {}:
        from ...egress import receipt_error_display as _receipt_error_display
        out.append(f"lane queue unavailable: {_receipt_error_display(ValueError('empty depth result'))} (count unknown)")
        if failures is not None:
            failures.append("lane queue unavailable")
    if depth:
        bits = [f"{depth[k]} {k}" for k in ("pending", "leased", "failed") if depth.get(k)]
        if bits:
            out.append("lane queue: " + " · ".join(bits)
                       + "  (drain onto idle lanes: spendguard lanes --drain)")
    try:
        blocked = queue_gate_blocked_summary()
        out += _queue_gate_warning_lines_for_groups(blocked)
    except Exception as error:
        from ...egress import ReceiptSectionUnavailable
        unavailable = ReceiptSectionUnavailable(error)
        out.append(f"lane queue gate diagnostics unavailable: {unavailable.reason} (count unknown)")
        if failures is not None:
            failures.append(unavailable)
    return out

def queue_overload_warning_lines() -> list:
    """Surface persistent load-gated skips so unattended workers cannot stall unnoticed."""
    try:
        history = read_overload_skip()
    except Exception as error:
        from ...egress import ReceiptSectionUnavailable
        return ReceiptSectionUnavailable(error)
    if not history:
        return []
    return [f"🔴 lane queue overload skips: {history['count']} · first {history['first_ts']} · "
            f"last {history['last_ts']} · load ceiling {history['ceiling']}"]


def acknowledge_collected_results(row_ids, claim_token=None, *, include_results=False):
    """Record a hand-off using a claim handle, or a row id and its token."""
    from .lane_queue_collection import acknowledge_queue_result_claims
    if claim_token is not None:
        row_ids = [{"id": row_ids, "claim_token": claim_token}]
    elif isinstance(row_ids, (dict, int)):
        row_ids = [row_ids]
    return acknowledge_queue_result_claims(sys.modules[__name__], row_ids, include_results=include_results)

def collected_queue_outcome_ids(expected, recorded):
    from .lane_queue_collection import find_collected_queue_outcome_ids
    return find_collected_queue_outcome_ids(expected, recorded, queue_row_status)
