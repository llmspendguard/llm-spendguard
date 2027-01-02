"""SpendLedger — the SINGLE gateway to spend data (an in-process context/data provider; MCP-style, not a server).

Every read/write of spend goes through this class. No consumer writes raw SQL — the class owns the schema and ALL
queries/joins, returns typed dicts, and routes the agentic ATTRIBUTION through one path. Deterministic SQL for
queries; the LLM is used ONLY for attribution (meaning), recorded so re-runs read it (repeatable).

Financial-systems design (Xero / QuickBooks-style — flexibility with controls):
- **Money preserves raw decimal TEXT**, with additive integer nano-USD mirrors; readers still use TEXT.
- **Time** is UTC-canonical (`ts_utc`) + source-local (`tz`/`local_datetime`); accounting `day`/`period` are derived in
  the reporting tz (`SPENDGUARD_REPORTING_TZ`); transaction date (`occurred_at`) ≠ posting date (`recorded_at`).
- **Multi-pass enrichment with controls** — a spend event is MUTABLE across passes (ingest → attribute → reconcile)
  until its period is LOCKED (per-period `lock_date` / `status=locked`); then it's immutable and corrections are
  reverse/adjust entries. Lifecycle `status`: draft → posted → reconciled → locked.
- **Integrity lives in `spend_audit`** — every change appends to that append-only, **hash-chained** log
  (who/when/field/old→new/pass); `verify_audit_chain()` proves it wasn't altered. The live row carries no hash.
- **Self-contained record + link-ids** — snapshots cost/attribution/rates + `seg_id`/`call_id`/`conv_id`/`batch_id`/`model`.
"""
import os
import json
import sqlite3
import hashlib
import datetime
import contextlib
import itertools
import math
import time
import logging
import copy
import functools
import inspect
from pathlib import Path
from types import MappingProxyType, MethodType
from .schema_indexes import ensure_ordered_indexes_coverage
from decimal import Decimal, InvalidOperation, getcontext
from ... import config
from .ledger_schema_migrations import (own_spend_ledger_schema_reads, nano_schema_migration_completed,
                                      record_nano_schema_migration_completion, SPEND_NANO_SCHEMA_MIGRATION,
                                      ensure_ledger_utc_ms_column, LEDGER_OCCURRED_AT_UTC_MS_COLUMN,
                                      SPEND_EVENTS_OCCURRED_AT_UTC_MS_INDEX)
from ...money_scale import NANO_USD_PER_USD, usd_to_nano_usd, nano_usd_to_usd, assert_nano_total_matches, real_usd_to_nano_usd

getcontext().prec = 34   # ample for exact money arithmetic (28 is the default; money never needs more than this)

SCHEMA_VERSION = 6
LEDGER_RATE_PROVENANCE_GAP = "ledger_rate_provenance_gap"
_ledger_schema_test_hook = None


class LedgerDateBoundaryError(ValueError):
    """A date-granular spend window received an invalid calendar-date boundary."""


def validate_ledger_date_bounds(since=None, until=None):
    """Reject timestamp windows without changing dates or legacy empty bounds."""
    for boundary_name, boundary_value in (("since", since), ("until", until)):
        if boundary_value is None or boundary_value == "":
            continue
        try:
            if not isinstance(boundary_value, str):
                raise ValueError("a calendar-date string is required")
            if datetime.date.fromisoformat(boundary_value).isoformat() == boundary_value:
                continue
        except ValueError:
            pass
        raise LedgerDateBoundaryError(
            f"{boundary_name} must be a YYYY-MM-DD date — the ledger 'day' column is date-granular; "
            f"got {boundary_value!r}. Pass a date (truncate the timestamp), "
            "or read the timestamp-granular calls table directly.")


@own_spend_ledger_schema_reads
def _initialize_spend_event_nano_schema(connection):
    """Repair an existing spend_events table under the caller's migration savepoint.

    Calls-only databases need no spend table. Preserve populated nano mirrors,
    including intentional differences from their legacy representation.
    """
    if nano_schema_migration_completed(connection, SPEND_NANO_SCHEMA_MIGRATION):
        return
    available = {row[1] for row in connection.execute("PRAGMA table_info(spend_events)")}
    if not available:
        return
    missing = set(SPEND_EVENT_NANO_COLUMNS.values()) - available
    if not missing:
        pending_predicate = ' OR '.join(
            f'({nano_column} IS NULL AND {legacy_column} IS NOT NULL)'
            for legacy_column, nano_column in SPEND_EVENT_NANO_COLUMNS.items())
        # Pre-gate databases may already be complete. Probe for one pending row
        # once, rather than redoing each column's backfill and verification.
        pending = connection.execute(
            f'SELECT 1 FROM spend_events WHERE {pending_predicate} LIMIT 1').fetchone()
        if pending is None:
            record_nano_schema_migration_completion(connection, SPEND_NANO_SCHEMA_MIGRATION)
            return
    for nano_column in sorted(missing):
        connection.execute(f"ALTER TABLE spend_events ADD COLUMN {nano_column} INTEGER")
    for legacy_column, nano_column in SPEND_EVENT_NANO_COLUMNS.items():
        for storage_row_id, raw_amount in connection.execute(
                f"SELECT rowid,{legacy_column} FROM spend_events "
                f"WHERE {nano_column} IS NULL AND {legacy_column} IS NOT NULL"):
            nano_amount = (real_usd_to_nano_usd(raw_amount) if isinstance(raw_amount, float)
                           else usd_to_nano_usd(str(raw_amount)))
            connection.execute(f"UPDATE spend_events SET {nano_column}=? WHERE rowid=?",
                               (nano_amount, storage_row_id))
            stored_nano = connection.execute(
                f"SELECT {nano_column} FROM spend_events WHERE rowid=?", (storage_row_id,)).fetchone()[0]
            assert_nano_total_matches(stored_nano, nano_usd_to_usd(nano_amount),
                                      tolerance_usd='0', label=f"spend_events.{legacy_column}")
    record_nano_schema_migration_completion(connection, SPEND_NANO_SCHEMA_MIGRATION)


def ledger_posting_metadata():
    """Return immutable UTC/local recording metadata for one posting operation.

    Occurrence dates remain event-specific and audit timestamps remain per write.
    This snapshot is owned by its caller; concurrent operations never share state.
    """
    posting_instant = datetime.datetime.now(datetime.timezone.utc)
    posting_local = posting_instant.astimezone()
    return MappingProxyType({
        "recorded_at": posting_instant.isoformat(timespec="seconds"),
        "tz": getattr(posting_local.tzinfo, "key", None) or posting_local.tzname() or "",
        "local_datetime": posting_local.isoformat(timespec="seconds"),
    })


class LockedError(Exception):
    """Raised when a write would modify a locked row or post into a locked period (use reverse/adjust)."""


_DDL_EVENTS = """
CREATE TABLE IF NOT EXISTS spend_events (
  -- identity / dedup
  id            TEXT PRIMARY KEY,
  dedup_key     TEXT,
  source        TEXT,
  content_hash  TEXT,
  schema_version INTEGER DEFAULT 6,
  -- time
  ts_utc        TEXT,
  occurred_at   TEXT,                      -- transaction date (UTC)
  recorded_at   TEXT,                      -- posting date (UTC)
  tz            TEXT,
  local_datetime TEXT,
  day           TEXT,                      -- accounting day (reporting tz)
  period        TEXT,                      -- accounting period (reporting tz)
  eligibility_window TEXT,
  window_start  TEXT,
  window_end    TEXT,
  -- money: EXACT DECIMAL USD, stored as TEXT (canonical decimal string), summed with the dec_sum aggregate.
  -- NOT integer micros (truncated sub-micro real costs to $0) and NOT binary float (0.1+0.2!=0.3 over
  -- millions of sums). One category column per spend class keeps the five categories apart structurally.
  currency      TEXT DEFAULT 'USD',
  -- Each money TEXT column has an additive <text_column>_nano INTEGER mirror (including base_usd).
  -- Mirrors assume currency='USD'; other denominations remain NULL with a named migration gap.
  batch_usd             TEXT,
  realtime_usd          TEXT,
  est_chat_usd          TEXT,
  remote_compute_usd    TEXT,
  subscription_usd      TEXT,
  external_usd          TEXT,                  -- non-token external cost: MCP/tool calls + external paid APIs (real $)
  cost_type     TEXT,
  billed        INTEGER DEFAULT 1,
  is_meta       INTEGER DEFAULT 0,
  cost_basis    TEXT,
  amount_confidence REAL,
  rate_in       REAL,
  rate_out      REAL,
  cache_read_rate REAL,
  cache_write_rate REAL,
  fx_rate       REAL,
  base_usd      TEXT,
  -- provider / model
  provider      TEXT,
  model         TEXT,
  model_kind    TEXT,
  finish        TEXT,
  -- metering
  in_tok        INTEGER DEFAULT 0,
  out_tok       INTEGER DEFAULT 0,
  cache_read_tok  INTEGER DEFAULT 0,
  cache_write_tok INTEGER DEFAULT 0,
  reasoning_tok INTEGER DEFAULT 0,
  num_calls     INTEGER DEFAULT 1,
  num_items     INTEGER DEFAULT 0,
  latency       REAL,
  -- attribution result
  org           TEXT,
  team          TEXT,
  projects      TEXT,
  project_primary TEXT,
  member_ref    TEXT,
  -- billing / multi-entity
  key_fp        TEXT,                      -- which API key served the call (per-key spend; carried from charges)
  account_id    TEXT,
  customer_id   TEXT,
  cost_center   TEXT,
  engagement    TEXT,
  billable      INTEGER DEFAULT 0,
  invoice_id    TEXT,
  -- lineage / evidence / links
  conv_id       TEXT,
  seg_id        TEXT,
  call_id       TEXT,
  cwd           TEXT,
  venv          TEXT,
  batch_id      TEXT,
  from_message_ids  TEXT,
  prior_message_ids TEXT,
  post_message_ids  TEXT,
  script        TEXT,
  repo          TEXT,
  host          TEXT,
  prompt_hash   TEXT,
  prompt_snip   TEXT,
  output_snip   TEXT,
  evidence_uri  TEXT,
  -- forensic pair (carried from charges): WHAT the money bought · WHAT RAN IT
  intent        TEXT,                      -- 'review:config.py', 'spendguard:cache-test'
  actor         TEXT,                      -- 'repo_review_panel.py:fan_out:238' (entrypoint:function:line)
  chain         TEXT,                      -- the caller's JOB/RUN tag (spendguard.context(chain=…)); slice "my spend"
                                           --   by JOB, not just intent — two concurrent runs of ONE intent get
                                           --   distinct chains, so a since-window read no longer sweeps them together
  -- attribution audit (snapshot of the determination)
  attr_what     TEXT,
  attr_why      TEXT,
  attr_how      TEXT,
  attr_reason   TEXT,
  attr_confidence REAL,
  attr_source   TEXT,
  attr_model    TEXT,
  attr_ts       TEXT,
  attr_version  TEXT,
  -- record provenance
  recorded_by   TEXT,
  ingest_version TEXT,
  -- lifecycle (mutable until locked; correct-by-reversal after lock)
  status        TEXT DEFAULT 'draft',      -- draft | posted | reconciled | locked | reversed | void
  revision      INTEGER DEFAULT 1,
  locked        INTEGER DEFAULT 0,
  locked_at     TEXT,
  lock_reason   TEXT,
  reverses_id   TEXT,                      -- this entry reverses that one
  adjusts_id    TEXT,                      -- this entry adjusts that one
  superseded_by TEXT,
  -- reconciliation / close
  reconciled    INTEGER DEFAULT 0,
  reconciled_vs TEXT,
  reconciled_at TEXT,
  reconciliation_id TEXT,
  gap_flag      TEXT,
  period_closed INTEGER DEFAULT 0,
  recon_marker  TEXT,
  -- quality / governance
  quality       TEXT,
  quality_src   TEXT,
  quality_conf  REAL,
  cache_hit     INTEGER DEFAULT 0,
  savings_cv    REAL,
  api_estimate_usd TEXT,
  price_basis   TEXT,
  -- free
  tags          TEXT
)
"""

_DDL_AUDIT = """
CREATE TABLE IF NOT EXISTS spend_audit (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id  TEXT,
  ts        TEXT,
  actor     TEXT,
  pass      TEXT,                          -- ingest | attribute | reconcile | update | lock | reverse | adjust
  field     TEXT,
  old_value TEXT,
  new_value TEXT,
  reason    TEXT,
  prev_hash TEXT,
  row_hash  TEXT                           -- = sha256(content + prev_hash); the append-only chain
)
"""

_DDL_LOCKS = """
CREATE TABLE IF NOT EXISTS ledger_locks (
  period    TEXT PRIMARY KEY,              -- YYYY-MM closed; everything <= MAX(period) is locked (the lock date)
  locked_at TEXT,
  reason    TEXT,
  actor     TEXT
)
"""

USD_COLS = ("batch_usd", "realtime_usd", "est_chat_usd", "remote_compute_usd", "subscription_usd", "external_usd")
API_PRICE_ESTIMATE_COLUMN = "api_estimate_usd"
SPEND_EVENT_NANO_COLUMNS = {column: f"{column}_nano" for column in (*USD_COLS, API_PRICE_ESTIMATE_COLUMN, "base_usd")}
BILLED_USD_COLS = ("batch_usd", "realtime_usd", "remote_compute_usd", "subscription_usd", "external_usd")
# THE SIX CATEGORIES STAY APART — a hard rule (never sum est-value into real $). Each cap and report reads
# the columns for ITS category, never the whole row:
#   LLM      batch + realtime      — real, calculated LLM spend; the LLM cap governs THIS
#   remote   remote_compute        — real GPU/box compute; its OWN cap (resources.compute_exceeded)
#   sub      subscription          — the flat plan fee (real, but not per-call)
#   external external              — non-token external cost: MCP/tool calls + external paid APIs (real $ out the door)
#   est      est_chat              — est-VALUE of subscription-covered usage; NOT billed, NEVER in a real total
def __getattr__(name):
    """Resolve shared aggregation exports only when a caller needs them."""
    if name in ("LLM_USD_COLS", "_DecSum"):
        from . import ledger_money_aggregation
        return getattr(ledger_money_aggregation, name)
    raise AttributeError(name)
# Integer TOKEN columns sum_by may total alongside money (an allowlist — never an arbitrary caller string in the SQL).
# These feed the SaaS roll-up so the server's unit-economics view ($/token, cache-hit rate) has the tokens it stores.
SUMMABLE_INT_COLS = ("in_tok", "out_tok", "cache_read_tok", "cache_write_tok", "reasoning_tok")
# Forward-only additive columns: one added after the v5 schema shipped is ALTER-ADDed to an existing table
# (CREATE TABLE IF NOT EXISTS never adds a column to a table that already exists). Append new columns here.
# intent/actor are the FORENSIC pair carried from charges: WHAT the money bought · WHAT RAN IT.
_ADDITIVE_COLUMNS = (("intent", "TEXT"), ("actor", "TEXT"), ("external_usd", "TEXT"), ("chain", "TEXT"),
                     (API_PRICE_ESTIMATE_COLUMN, "TEXT"), ("price_basis", "TEXT"),
                     ("venv", "TEXT"), ("cache_read_rate", "REAL"),
                     ("cache_write_rate", "REAL")) + tuple(
                         (column, "INTEGER") for column in SPEND_EVENT_NANO_COLUMNS.values())
_KIND_TO_USD = {"batch": "batch_usd", "realtime": "realtime_usd",
                "est_chat": "est_chat_usd", "est-chat": "est_chat_usd", "estchat": "est_chat_usd",
                "remote": "remote_compute_usd", "remote_compute": "remote_compute_usd", "gpu": "remote_compute_usd",
                "subscription": "subscription_usd", "sub": "subscription_usd",
                "external": "external_usd", "tool": "external_usd", "mcp": "external_usd"}
NON_BILLED_FAILURE_KIND = "non_billed_failure"
_USD_TO_KIND = {"batch_usd": "batch", "realtime_usd": "realtime", "est_chat_usd": "est_chat",
                "remote_compute_usd": "remote_compute", "subscription_usd": "subscription",
                "external_usd": "external"}
_JSON_COLS = ("projects", "from_message_ids", "prior_message_ids", "post_message_ids", "tags")
_EVIDENCE = ("source", "conv_id", "batch_id", "script", "model", "prompt_hash", "in_tok", "out_tok", "attr_what")
_AUDIT_FIELDS = ("event_id", "ts", "actor", "pass", "field", "old_value", "new_value", "reason")
_INDEXES = ("org", "day", "period", "conv_id", "source", "batch_id", "dedup_key", "reconciled", "model_kind", "status", "cost_basis",
            "adjusts_id", "reverses_id")
_PROTECTED = {"id", "ts_utc", "occurred_at", "day", "period", "currency", "source", "dedup_key"}   # not changed by update()


def _now_utc():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _reporting_tz():
    return config.spend_daily_rollup_reporting_timezone()


def _day_period(ts_iso, tzname):
    try:
        dt = datetime.datetime.fromisoformat(ts_iso)
        # A TIMESTAMP WITH NO OFFSET IS UTC HERE, AND PYTHON DOES NOT KNOW THAT. fromisoformat returns a
        # NAIVE datetime for '2026-08-09T14:00:00', and .astimezone() on a naive value assumes LOCAL time —
        # so a UTC-canonical stamp was shifted by the host's offset and the charge landed on the wrong DAY,
        # and at a month boundary in the wrong PERIOD. Every row in this ledger is written UTC-canonical
        # (see _now_utc), so the missing offset is a formatting detail, not an unknown.
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        if tzname and tzname != "UTC":
            from zoneinfo import ZoneInfo
            dt = dt.astimezone(ZoneInfo(tzname))
        return dt.date().isoformat(), dt.strftime("%Y-%m")
    except Exception:
        return (ts_iso or "")[:10], (ts_iso or "")[:7]


def dec(usd):
    """A money value → its canonical decimal string for storage, or None for absent. EXACT: Decimal(str(x))
    never introduces the binary-float error that `float(x)` would, so $0.00000026 round-trips unchanged."""
    if usd is None or usd == "":
        return None
    try:
        return str(Decimal(str(usd)))
    except (InvalidOperation, ValueError):
        return None


def to_dec(s):
    """A stored money string → Decimal (0 for absent/blank). The exact primitive every sum must go through."""
    if s in (None, ""):
        return Decimal(0)
    try:
        return Decimal(str(s))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def to_usd(s):
    """A stored money value → float, for DISPLAY and legacy callers that expect a number. Exactness lives in
    the Decimal path (to_dec / dec_sum); this is the lossy edge where money meets a human-readable number."""
    return float(to_dec(s))



def spend_event_nano_expression(column):
    """The heap category reader's established rounded mirror fallback, shared verbatim."""
    return (f"COALESCE({SPEND_EVENT_NANO_COLUMNS[column]}, "
            f"CASE WHEN currency='USD' THEN "
            f"CAST(ROUND({column} * {NANO_USD_PER_USD}) AS INTEGER) END)")


def spend_event_nano_sum_to_decimal(total):
    """Convert a native category SUM at the USD boundary; an empty SUM is zero.

    NULL mirrors (including non-USD amounts) are excluded by SUM. Unlike the
    former TEXT aggregate, foreign denominations are never treated as USD.
    Sub-nano raw precision remains preserved in TEXT; readers use nano precision.
    INTEGER overflow raises in SQLite rather than losing precision through REAL.
    """
    return Decimal(format(nano_usd_to_usd(0 if total is None else total).normalize(), 'f'))


_LIVE_SEQ = itertools.count()


def serialize_spend_ledger_mutation(method):
    """Execute a mutation on an isolated facade borrowing the writer's handle."""
    @functools.wraps(method)
    def invoke_spend_ledger_mutation(self, *args, **kwargs):
        from .ledger_writer import (run_ledger_write, current_ledger_writer_connection,
                                    isolate_nested_ledger_write, ledger_connection_commit_deferred)
        if self._explicit_owned_connection:
            if ledger_connection_commit_deferred(self._conn):
                with isolate_nested_ledger_write(self._conn):
                    return method(self, *args, **kwargs)
            return method(self, *args, **kwargs)
        def apply_spend_ledger_mutation():
            from .ledger_money_aggregation import _DecSum
            facade = copy.copy(self)
            for attribute, value in self.__dict__.items():
                if getattr(value, "__self__", None) is self:
                    setattr(facade, attribute, MethodType(value.__func__, facade))
            facade._conn = current_ledger_writer_connection(self.db_path)
            from .ledger_writer import ledger_connection_commit_deferred
            facade._defer = self._defer or ledger_connection_commit_deferred(facade._conn)
            facade._conn.row_factory = sqlite3.Row
            if not getattr(facade._conn, "_spend_decimal_aggregate_registered", False):
                facade._conn.create_aggregate("dec_sum", 1, _DecSum)
                facade._conn._spend_decimal_aggregate_registered = True
            return method(facade, *args, **kwargs)
        return run_ledger_write(apply_spend_ledger_mutation, self.db_path)
    return invoke_spend_ledger_mutation


def own_spend_ledger_read_scope(method):
    """Retain owned/bulk reads; isolate ordinary readers on committed WAL state.

    Deferred bulk scopes see their pending writes on the reserved owner. Plain
    writers instead lend no state or progress handler to the disposable reader.
    """
    from spendguard.store.spend_search.ledger_read_accessors import resolve_bind_ledger_query_deadline as bind_ledger_query_deadline
    deadline_parameter = inspect.signature(method).parameters.get("deadline_s")

    @bind_ledger_query_deadline
    @functools.wraps(method)
    def invoke_scoped_spend_ledger_read(self, *args, **kwargs):
        from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline, LedgerReadTimeout, LedgerReadOpenError, LedgerRequestAbandoned
        from spendguard.store.spend_search.ledger_read_accessors import resolve_default_ledger_read_time_budget_s
        from spendguard.store.spend_search.ledger_read_accessors import resolve__ledger_read_connection as _ledger_read_connection
        deadline_s = (kwargs.get("deadline_s", deadline_parameter.default)
                      if deadline_parameter is not None else resolve_default_ledger_read_time_budget_s())
        if self._conn is not None and getattr(self._conn, "_ledger_owned_read_deadline", False):
            return method(self, *args, **kwargs)
        from .ledger_writer import (ledger_connection_commit_deferred,
                                    ledger_bulk_scope_matches, reserved_ledger_bulk_read_connection)
        if self._conn is not None and ledger_connection_commit_deferred(self._conn):
            return method(self, *args, **kwargs)
        if ledger_bulk_scope_matches(self.db_path):
            facade = copy.copy(self)
            facade._conn = reserved_ledger_bulk_read_connection(self.db_path)
            try:
                return method(facade, *args, **kwargs)
            finally:
                self._total_memo = facade._total_memo
        time_budget = resolve_default_ledger_read_time_budget_s() if deadline_s is None else deadline_s
        try:
            with _ledger_read_connection(self.db_path, time_budget=time_budget) as connection:
                facade = copy.copy(self)
                facade._conn = connection
                facade._explicit_owned_connection = True
                # SQLite data_version is connection-relative. A memo from a
                # different lease cannot establish this committed generation.
                facade._total_memo = None
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only=ON")
                return method(facade, *args, **kwargs)
        except (LedgerReadOpenError, LedgerRequestAbandoned):
            raise
        except LedgerReadTimeout as query_timeout:
            raise LedgerQueryDeadline(time_budget) from query_timeout
    return invoke_scoped_spend_ledger_read


def live_dedup_key(ts_iso):
    """A per-call UNIQUE dedup key for a live charge. `charges` had no dedup — every call was its own row —
    but `spend_events` dedups on id, so two identical calls (same provider/model/cost/second) would MERGE
    into one and money would be lost. Uniqueness = microsecond timestamp + process id + a monotonic counter,
    which no two calls in any process can collide on."""
    return f"live:{ts_iso}:{os.getpid()}:{next(_LIVE_SEQ)}"


def _stamp_spend_event_catalog_rates(ev):
    """Fill absent token-rate provenance from the catalog without budget refusal."""
    rate_columns = ("rate_in", "rate_out", "cache_read_rate", "cache_write_rate")
    if not ev.get("model") or all(ev.get(column) is not None for column in rate_columns):
        return
    from ... import pricing
    catalog_price = pricing._catalog_price(ev["model"]) or pricing.PRICING.get(ev["model"])
    if catalog_price is None:
        logging.getLogger(__name__).warning("%s model=%s", LEDGER_RATE_PROVENANCE_GAP, ev["model"])
        return
    is_batch = ev.get("cost_type") == "batch"
    input_rate = catalog_price.get("batch_in" if is_batch else "in_")
    ev.setdefault("rate_in", input_rate)
    ev.setdefault("rate_out", catalog_price.get("batch_out" if is_batch else "out"))
    ev.setdefault("cache_read_rate", catalog_price.get("batch_cached_in" if is_batch else "cached_in"))
    ev.setdefault("cache_write_rate", input_rate * pricing.CACHE_WRITE_5M_MULTIPLIER
                  if input_rate is not None and catalog_price.get("provider") == "anthropic" else None)


def maintain_closed_day_rollups(path, *, deadline_at):
    """Advance closed-day projections using the ledger's declared dependencies."""
    from .ledger_money_aggregation import _DecSum
    from .ledger_daily_rollup import advance_closed_day_rollup_maintenance
    return advance_closed_day_rollup_maintenance(path, SpendLedger, _DecSum, deadline_at=deadline_at)


class SpendLedger:
    """The one door to spend_events: SCRUD + queries + lifecycle/audit. Mutable until locked; integrity in spend_audit."""

    # Inject the existing money contract into the dependency-free cache module.
    _daily_rollup_money_columns = SPEND_EVENT_NANO_COLUMNS
    _daily_rollup_nano_expression = staticmethod(spend_event_nano_expression)
    _daily_rollup_nano_to_decimal = staticmethod(spend_event_nano_sum_to_decimal)
    _daily_rollup_settings = config

    def __init__(self, db_path=None, *, owned_connection=None):
        from .ledger_money_aggregation import _DecSum
        self.db_path = db_path or config.db_path()
        from .ledger_daily_rollup import register_rollup_audit_context
        from spendguard.store.spend_search.ledger_read_accessors import resolve__ledger_read_connection as _ledger_read_connection
        register_rollup_audit_context(self, _ledger_read_connection)
        self._explicit_owned_connection = owned_connection is not None
        self._conn = owned_connection
        if self._conn is not None:
            self._conn.row_factory = sqlite3.Row
            self._conn.create_aggregate("dec_sum", 1, _DecSum)
        self._defer = False                              # bulk(): defer per-row commits (still audits every row)
        self._total_memo = None                          # (freshness_token, decimal-str) for running_llm_total_dec — see below
        try:
            from spendguard.store.spend_search.ledger_read_contracts import (
                LEDGER_SCHEMA_STARTUP_SCOPE, LedgerQueryDeadline, LedgerStartupDeadline)
            from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope
            parent_scope = resolve_current_ledger_request_scope()
            startup_deadline = time.monotonic() + config.LEDGER_STARTUP_BUDGET_S
            schema_token = LEDGER_SCHEMA_STARTUP_SCOPE.set(True)
            try:
                self._cols = self._ensure_schema()
            except LedgerStartupDeadline:
                raise
            except LedgerQueryDeadline as exc:
                if (exc.budget < config.LEDGER_STARTUP_BUDGET_S or
                        (parent_scope is not None and parent_scope.ledger_operation_budget and
                         parent_scope.deadline_at < startup_deadline)):
                    raise
                raise LedgerStartupDeadline(exc.budget) from exc
            finally:
                LEDGER_SCHEMA_STARTUP_SCOPE.reset(schema_token)
            if self._conn is not None:
                # Refresh SQLite's per-connection schema cache after the writer's DDL.
                self._conn.execute("SELECT name FROM sqlite_schema LIMIT 1").fetchone()
        except BaseException:
            if self._conn is not None:
                self._conn.close()
            raise

    @contextlib.contextmanager
    def bulk(self, *, commit_callback=None):
        """Defer per-row commits for a bulk load (e.g. a one-time migration), committing once on exit — every row is
        still inserted + audited, only the fsync is batched. Use ONLY for trusted bulk ingest, not concurrent writers.
        An explicitly owned maintenance handle can supply its final commit boundary as commit_callback."""
        if not self._explicit_owned_connection:
            from .ledger_writer import ledger_writer_bulk_transaction
            with ledger_writer_bulk_transaction(self.db_path):
                self._defer = True
                try:
                    yield self
                finally:
                    self._defer = False
            return
        previous_bulk_defer = self._defer
        bulk_native_connection = getattr(self._conn, "_native_reconcile_connection", self._conn)
        previous_connection_defer = getattr(bulk_native_connection, "_ledger_bulk_commit_deferred", False)
        self._defer = True
        self._conn._ledger_bulk_commit_deferred = True
        bulk_native_connection._ledger_bulk_commit_deferred = True
        try:
            from .ledger_writer import bind_reserved_ledger_bulk_reads
            with bind_reserved_ledger_bulk_reads(self.db_path, self._conn):
                yield self
            if not previous_connection_defer:
                self._conn._ledger_bulk_commit_deferred = False
                bulk_native_connection._ledger_bulk_commit_deferred = False
                (commit_callback or self._conn.commit)()
        except BaseException:
            # ROLL BACK WHAT THE FAILED LOAD WROTE. Per-row commits are deferred here, so an exception left
            # the partial rows sitting in an OPEN transaction — uncommitted, but flushed by the next commit
            # from anywhere in the process. A bulk load that raised half way through therefore landed
            # silently, later, with nothing tying the rows to the load that failed. `finally` reset the
            # flag and let that happen.
            self._conn.rollback()
            raise
        finally:
            self._defer = previous_bulk_defer
            self._conn._ledger_bulk_commit_deferred = previous_connection_defer
            bulk_native_connection._ledger_bulk_commit_deferred = previous_connection_defer

    @serialize_spend_ledger_mutation
    def flush(self):
        if not self._defer:
            self._conn.commit()

    @serialize_spend_ledger_mutation
    def _ensure_schema(self):
        if _ledger_schema_test_hook is not None:
            _ledger_schema_test_hook()
        def initialize_on_admitted_connection(connection):
            from .ledger_money_aggregation import _DecSum
            facade = copy.copy(self)
            for attribute, value in self.__dict__.items():
                if getattr(value, "__self__", None) is self:
                    setattr(facade, attribute, MethodType(value.__func__, facade))
            facade._conn = connection
            connection.create_aggregate("dec_sum", 1, _DecSum)
            previous_row_factory = connection.row_factory
            connection.row_factory = sqlite3.Row
            try:
                return facade._initialize_spend_schema()
            finally:
                connection.row_factory = previous_row_factory
        return config.ensure_ledger_schema(self._conn, initialize_on_admitted_connection,
                                           acquire_sqlite_writer=True)

    def _initialize_spend_schema(self):
        # SAVEPOINT also encloses DDL and preserves a caller's existing transaction.
        self._conn.execute("SAVEPOINT spend_event_nano_schema")
        try:
            initialized_columns = self._initialize_spend_nano_schema_transaction()
            self._conn.execute("RELEASE SAVEPOINT spend_event_nano_schema")
        except BaseException:
            self._conn.execute("ROLLBACK TO SAVEPOINT spend_event_nano_schema")
            self._conn.execute("RELEASE SAVEPOINT spend_event_nano_schema")
            raise
        return initialized_columns

    def _initialize_spend_nano_schema_transaction(self):
        from .ledger_daily_rollup import initialize_spend_daily_rollup, initialize_rollup_dirty_triggers
        initialize_spend_daily_rollup(self._conn, SPEND_EVENT_NANO_COLUMNS)
        for ddl in (_DDL_EVENTS, _DDL_AUDIT, _DDL_LOCKS):
            self._conn.execute(ddl)
        self._conn.execute("CREATE TABLE IF NOT EXISTS openai_batch_files ("
                           "file_id TEXT PRIMARY KEY, booking_id TEXT, estimate_usd REAL, created_at TEXT NOT NULL)")
        self._conn.execute("CREATE TABLE IF NOT EXISTS openai_batch_file_submissions ("
                           "file_id TEXT NOT NULL, batch_id TEXT NOT NULL, created_at TEXT NOT NULL, "
                           "PRIMARY KEY (file_id, batch_id))")
        ensure_ledger_utc_ms_column(self._conn, "spend_events", "occurred_at", LEDGER_OCCURRED_AT_UTC_MS_COLUMN,
                                    SPEND_EVENTS_OCCURRED_AT_UTC_MS_INDEX)
        # Forward-only additive migration: CREATE TABLE IF NOT EXISTS leaves an existing table's columns as
        # they were, so a column added after v5 must be ALTER-ADDed here or record_event() silently drops it (it
        # only writes columns present in self._cols). Idempotent — skips a column that already exists.
        have = {r[1] for r in self._conn.execute("PRAGMA table_info(spend_events)")}
        missing_nano_columns = set(SPEND_EVENT_NANO_COLUMNS.values()) - have
        for col, decl in _ADDITIVE_COLUMNS:
            if col not in have:
                self._conn.execute(f"ALTER TABLE spend_events ADD COLUMN {col} {decl}")
                have.add(col)
        initialize_rollup_dirty_triggers(self._conn)
        if missing_nano_columns:
            self._backfill_spend_event_nano_columns()
        # Secondary indexes on spend_events. A NAME check is not enough here: the charges→spend_events cutover
        # left a vestigial `spend_events_precutover` table whose indexes still hold the canonical `idx_se_*`
        # NAMES. `CREATE INDEX IF NOT EXISTS idx_se_day …` keys off the index name across the WHOLE schema, so
        # those squatters silently no-op it and the LIVE table ended up with ONLY its primary-key autoindex —
        # every daily-cap / per-conv / dedup read was a full SCAN of the whole table (measured: 356,839 rows,
        # spent_today scanning all of them). So decide by what is actually indexed ON spend_events (PRAGMA
        # index_list is table-scoped, immune to the name squatting) and create any missing single-column index
        # under a table-qualified name that cannot collide. Idempotent: once present each is skipped, so this is
        # a one-time build (~0.1s/index over 356k rows) then a no-op on every later open.
        ensure_ordered_indexes_coverage(
            self._conn,
            "spend_events",
            tuple(((index_column,), False) for index_column in _INDEXES) + ((
                ("source", "cost_type", "cost_basis", "provider", "model", "intent"), False
            ), (
                ("source", "occurred_at", "conv_id"), False
            ), (
                ("source", "conv_id", "occurred_at"), False
            )),
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_event ON spend_audit(event_id)")
        return tuple(have)

    def _backfill_spend_event_nano_columns(self):
        """Convert every status without altering raw TEXT; prove before releasing schema savepoint."""
        conversion_gaps = []
        denomination_gaps = []
        money_columns = tuple(SPEND_EVENT_NANO_COLUMNS)
        nano_columns = tuple(SPEND_EVENT_NANO_COLUMNS.values())
        selected_columns = ','.join(('id', 'currency', *money_columns))
        assignments = ','.join(f'{column}=?' for column in nano_columns)
        for stored_event in self._conn.execute(f"SELECT {selected_columns} FROM spend_events"):
            converted_amounts = []
            if stored_event['currency'] != 'USD':
                denomination_gaps.append(stored_event['id'])
                converted_amounts = [None] * len(money_columns)
            else:
                for money_column in money_columns:
                    raw_amount = stored_event[money_column]
                    try:
                        converted_amounts.append(None if raw_amount is None else usd_to_nano_usd(raw_amount))
                    except (ValueError, TypeError, OverflowError) as conversion_error:
                        converted_amounts.append(None)
                        conversion_gaps.append((stored_event['id'], money_column, str(conversion_error)))
            self._conn.execute(f"UPDATE spend_events SET {assignments} WHERE id=?",
                               (*converted_amounts, stored_event['id']))
        if denomination_gaps:
            logging.getLogger(__name__).warning("spend_event_nano_non_usd_gap count=%s ids=%s",
                                                len(denomination_gaps), denomination_gaps)
        if conversion_gaps:
            invalid_row_count = len({gap[0] for gap in conversion_gaps})
            raise ValueError(f"spend_event_nano_invalid_amount_gap count={invalid_row_count} "
                             f"amount_count={len(conversion_gaps)} rows={conversion_gaps!r}")
        # USD-only comparisons: named non-USD gaps cannot be interpreted as USD.
        # Check both all statuses and precisely the exact reader's countable row set.
        for verification_filter in ("currency='USD'", f"currency='USD' AND {self._COUNTABLE}"):
            category_nano_total = 0
            category_text_total = Decimal(0)
            for money_column, nano_column in SPEND_EVENT_NANO_COLUMNS.items():
                reference_total = self._conn.execute(
                    f"SELECT dec_sum({money_column}) FROM spend_events WHERE {verification_filter}").fetchone()[0]
                # Python integer SUM avoids SQLite aggregate overflow across individually valid rows.
                nano_total = sum(row[0] for row in self._conn.execute(
                    f"SELECT {nano_column} FROM spend_events WHERE {verification_filter} AND {nano_column} IS NOT NULL"))
                reference_total = Decimal(reference_total or '0')
                assert_nano_total_matches(nano_total, reference_total,
                                          label=f"spend_events.{money_column} [{verification_filter}]")
                if money_column in USD_COLS:
                    category_nano_total += nano_total
                    category_text_total += reference_total
            # Representation checksum only: this is never a reported real-dollar spend total.
            assert_nano_total_matches(category_nano_total, category_text_total,
                                      label=f"spend_events category representation checksum [{verification_filter}]")

    @staticmethod
    def _evidence_id(ev):
        key = ev.get("dedup_key") or "|".join(str(ev.get(k) or "") for k in _EVIDENCE)
        return hashlib.sha256(key.encode()).hexdigest()[:20]

    # ── lock control ──
    def _lock_date(self):
        r = self._conn.execute("SELECT MAX(period) FROM ledger_locks").fetchone()
        return r[0] if r else None

    def _is_period_locked(self, period):
        ld = self._lock_date()
        return bool(period and ld and period <= ld)

    def _is_locked(self, row):
        return bool(row["status"] == "locked" or row["locked"] or self._is_period_locked(row["period"]))

    # ── audit (append-only, hash-chained) ──
    def _audit(self, event_id, actor, pass_, field, old, new, reason):
        rec = {"event_id": event_id, "ts": _now_utc(), "actor": actor or "?", "pass": pass_,
               "field": field, "old_value": None if old is None else str(old),
               "new_value": None if new is None else str(new), "reason": reason or ""}
        prev = self._conn.execute("SELECT row_hash FROM spend_audit ORDER BY id DESC LIMIT 1").fetchone()
        # A PRIOR ROW WITH NO HASH IS A ROW SOMETHING WROTE AROUND THIS METHOD. Chaining onto None raised
        # TypeError and took the whole write down — so one out-of-band INSERT anywhere in the history
        # disabled auditing for every write after it. The chain restarts from "" instead; the break stays
        # visible to verify_audit_chain, which is where it belongs. Refusing to log is not integrity.
        prev_hash = (prev[0] if prev and prev[0] else "") or ""
        body = json.dumps({k: rec[k] for k in _AUDIT_FIELDS}, sort_keys=True, default=str)
        rec["prev_hash"] = prev_hash
        rec["row_hash"] = hashlib.sha256((body + prev_hash).encode()).hexdigest()
        cols = list(rec.keys())
        self._conn.execute(f"INSERT INTO spend_audit ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                           [rec[c] for c in cols])

    # ── C: create (a draft event; logged to the audit chain) ──
    @own_spend_ledger_read_scope
    def lookup_openai_batch_file(self, file_id):
        row = self._conn.execute("SELECT booking_id, estimate_usd FROM openai_batch_files WHERE file_id=?",
                                 (file_id,)).fetchone()
        return (row[0], row[1]) if row else None

    @serialize_spend_ledger_mutation
    def record_openai_batch_file(self, file_id, booking_id, estimate):
        self._conn.execute("INSERT OR IGNORE INTO openai_batch_files VALUES (?, ?, ?, ?)",
                           (file_id, booking_id, estimate, _now_utc()))
        if not self._defer:
            self._conn.commit()
        row = self._conn.execute("SELECT booking_id, estimate_usd FROM openai_batch_files WHERE file_id=?",
                                 (file_id,)).fetchone()
        return row[0], row[1]

    @serialize_spend_ledger_mutation
    def admit_openai_batch_file(self, file_id, estimate, book):
        row = self._conn.execute("SELECT booking_id, estimate_usd FROM openai_batch_files WHERE file_id=?",
                                 (file_id,)).fetchone()
        if row:
            return row[0], row[1]
        booking_id = book()
        self._conn.execute("INSERT INTO openai_batch_files VALUES (?, ?, ?, ?)",
                           (file_id, booking_id, estimate, _now_utc()))
        if not self._defer:
            self._conn.commit()
        return booking_id, estimate

    @serialize_spend_ledger_mutation
    def link_openai_batch_file(self, file_id, batch_id):
        self._conn.execute("INSERT OR IGNORE INTO openai_batch_file_submissions VALUES (?, ?, ?)",
                           (file_id, batch_id, _now_utc()))
        if not self._defer:
            self._conn.commit()

    @staticmethod
    def _spend_event_money_columns(ev):
        # A sub-micro real cost like $0.00000026 is now NON-zero (Decimal, not truncated micros) — the guard
        # fires only on a genuinely MISSING cost, which is the bug it was written to catch.
        nz = [c for c in USD_COLS if to_dec(ev.get(c)) != 0]
        # UNPRICED and NON_BILLED_FAILURE are the legitimate zero-money rows. An unpriced call happened but its
        # price is unknown; a non-billed failure was rejected before usage or a charge could exist. Both remain
        # explicit forensic evidence without being assigned a money category. A row with neither a cost nor one
        # of those explicit states has a genuinely missing cost, which remains a hard error.
        is_non_billed_failure = (ev.get("cost_type") == NON_BILLED_FAILURE_KIND
                                 and ev.get("billed") in (0, False))
        if not nz and ev.get("cost_basis") not in ("unpriced", "price_estimate") and not is_non_billed_failure and not ev.get("adjusts_id"):
            raise ValueError("spend event has no cost in any money column")
        return nz

    @serialize_spend_ledger_mutation
    def record_event(self, ev, venv=None):
        """Record a spend event and return its evidence ID.

        ``venv`` is gate-only interpreter provenance (the calling process's ``sys.prefix``), written directly
        to the ``venv`` column so its raw path never enters diagnostic or logging reads of the event mapping.
        """
        ev = dict(ev)
        kind = (ev.pop("kind", None) or "").lower()
        usd = ev.pop("usd", None)
        if kind and usd is not None:
            col = _KIND_TO_USD.get(kind)
            if not col:
                raise ValueError(f"unknown spend kind {kind!r}; expected batch | realtime | est_chat | remote | subscription | external")
            ev[col] = usd
        # A caller may set a category column directly (e.g. batch_usd=…). Normalise any to the canonical
        # decimal string so storage is uniform and sums are exact.
        for c in SPEND_EVENT_NANO_COLUMNS:
            if c in ev and ev[c] is not None:
                # Validate before legacy dec() can turn malformed evidence into an absent amount.
                if ev.get('currency', 'USD') == 'USD':
                    usd_to_nano_usd(str(ev[c]))
                ev[c] = dec(ev[c])
        nz = self._spend_event_money_columns(ev)
        if not ev.get("dedup_key") and not ev.get("source"):
            raise ValueError("spend event needs a dedup_key or a source")
        ev.setdefault("currency", "USD")
        ev.setdefault("cost_type", _USD_TO_KIND[nz[0]] if len(nz) == 1 else None)
        if "ts_utc" not in ev or "recorded_at" not in ev:
            now = _now_utc()
            ev.setdefault("ts_utc", now)
            ev.setdefault("recorded_at", now)
        ev.setdefault("occurred_at", ev["ts_utc"])
        if "tz" not in ev or "local_datetime" not in ev:
            loc = datetime.datetime.now(datetime.timezone.utc).astimezone()
            ev.setdefault("tz", getattr(loc.tzinfo, "key", None) or loc.tzname() or "")
            ev.setdefault("local_datetime", loc.isoformat(timespec="seconds"))
        d, p = _day_period(ev["occurred_at"], _reporting_tz())
        ev.setdefault("day", d)
        ev.setdefault("period", p)
        # Amounts are already supplied and validated. Optional rate provenance
        # uses nullable catalog facts and must never invoke budget refusal.
        _stamp_spend_event_catalog_rates(ev)
        ev.setdefault("schema_version", SCHEMA_VERSION)
        ev.setdefault("status", "draft")
        ev.setdefault("revision", 1)
        ev["id"] = ev.get("id") or self._evidence_id(ev)
        if self._conn.execute("SELECT 1 FROM spend_events WHERE id=?", (ev["id"],)).fetchone():
            return ev["id"]                                   # already booked — no double-count
        if self._is_period_locked(ev.get("period")):
            raise LockedError(f"period {ev.get('period')} is locked — post an adjustment to the open period")
        for jc in _JSON_COLS:
            if jc in ev and not isinstance(ev.get(jc), (str, type(None))):
                ev[jc] = json.dumps(ev[jc])
        for text_column, nano_column in SPEND_EVENT_NANO_COLUMNS.items():
            raw_money = ev.get(text_column)
            ev[nano_column] = (None if raw_money is None or ev['currency'] != 'USD'
                               else usd_to_nano_usd(str(raw_money)))
        cols = [c for c in self._cols if c in ev]
        vals = [ev[c] for c in cols]
        # venv arrives as an explicit argument (gate provenance), not an `ev` key, so the raw interpreter path
        # never taints the diagnostic reads of `ev` above. Honor an `ev["venv"]` too, for any legacy caller that
        # still carries it, without duplicating the column.
        if venv is not None and "venv" in self._cols and "venv" not in cols:
            cols.append("venv")
            vals.append(venv)
        self._conn.execute(f"INSERT INTO spend_events ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                           vals)
        self._audit(ev["id"], ev.get("recorded_by") or ev.get("source") or "?", "ingest", "(create)", None,
                    f"{ev.get('cost_type')} {sum((to_dec(ev.get(c)) for c in USD_COLS), Decimal(0))} USD", "ingested")
        if not self._defer:
            self._conn.commit()
        return ev["id"]

    # ── U: update an OPEN row (refuses if locked; logs every field) ──
    @staticmethod
    def _replace_price_estimate(row, changes):
        """A priced settlement supersedes the provisional API estimate."""
        from .ledger_money_aggregation import LLM_USD_COLS
        amount_changes = any(column in changes for column in (*LLM_USD_COLS, API_PRICE_ESTIMATE_COLUMN))
        authority = ("unpriced", "price_estimate", "estimate", "billed")
        prior, incoming = row["cost_basis"], changes.get("cost_basis")
        if amount_changes and prior in authority and incoming in authority and authority.index(incoming) < authority.index(prior):
            return {}  # A less authoritative amount cannot supersede a settlement.
        if any(column in changes for column in LLM_USD_COLS):
            return {**changes, API_PRICE_ESTIMATE_COLUMN: "0", "price_basis": None, "billed": 1}
        return changes

    @serialize_spend_ledger_mutation
    def update(self, eid, changes, actor="?", reason="", pass_="update"):
        row = self._conn.execute("SELECT * FROM spend_events WHERE id=?", (eid,)).fetchone()
        if not row:
            raise ValueError(f"no spend event {eid!r}")
        if self._is_locked(row):
            raise LockedError(f"event {eid} is locked (status={row['status']}, period={row['period']}) — use reverse/adjust")
        changes = self._replace_price_estimate(row, changes)
        applied = 0
        # ATOMIC: the field change and its chained audit row commit together, or neither does. If the audit
        # write fails, ROLL BACK the mutation and re-raise — a changed ledger with no record of the change is
        # the one thing this table exists to prevent, so it must never be left half-done.
        try:
            for field, new in changes.items():
                if field in SPEND_EVENT_NANO_COLUMNS.values():
                    raise ValueError(f"{field!r} is derived; update its raw TEXT money column")
                if field in _PROTECTED:
                    raise ValueError(f"{field!r} is immutable (identity/period) — reverse/adjust instead")
                if field not in self._cols:
                    raise ValueError(f"unknown column {field!r}")
                old = row[field]
                nv = json.dumps(new) if field in _JSON_COLS and not isinstance(new, (str, type(None))) else new
                if nv == old:
                    continue
                if field in SPEND_EVENT_NANO_COLUMNS:
                    # Preserve the UPDATE seam's raw value while converting its exact decimal spelling.
                    # Bind non-string caller inputs as TEXT too: SQLite's REAL->TEXT spelling can round.
                    if nv is not None and not isinstance(nv, str):
                        nv = str(nv)
                    nano_value = (None if nv is None or row['currency'] != 'USD'
                                  else usd_to_nano_usd(str(nv)))
                    self._conn.execute(
                        f"UPDATE spend_events SET {field}=?, {SPEND_EVENT_NANO_COLUMNS[field]}=? WHERE id=?",
                        (nv, nano_value, eid))
                else:
                    self._conn.execute(f"UPDATE spend_events SET {field}=? WHERE id=?", (nv, eid))
                self._audit(eid, actor, pass_, field, old, nv, reason)
                applied += 1
            if applied:
                self._conn.execute("UPDATE spend_events SET revision=revision+1 WHERE id=?", (eid,))
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return applied

    # ── the attribution PASS (draft → posted). Deterministic plumbing; the agentic determiner feeds it. ──
    def attribute(self, eid, *, org=None, team=None, projects=None, project_primary=None, member_ref=None,
                  seg_id=None, attr_what=None, attr_why=None, attr_how=None, attr_reason=None,
                  attr_confidence=None, attr_source=None, attr_model=None, actor="attribution", reason=""):
        """Apply an attribution determination to an OPEN event (org/team/projects + `attr_*`, status → posted), logged
        to `spend_audit`. The agentic determiner (cwd-anchored, seg_attribution join + LLM, convergence loop) computes
        the values and calls THIS — so every attribution is recorded identically + traceably, and a re-run reads the
        recorded determination rather than re-asking the LLM."""
        changes = {k: v for k, v in {
            "org": org, "team": team, "projects": projects, "project_primary": project_primary,
            "member_ref": member_ref, "seg_id": seg_id, "attr_what": attr_what, "attr_why": attr_why,
            "attr_how": attr_how, "attr_reason": attr_reason, "attr_confidence": attr_confidence,
            "attr_source": attr_source, "attr_model": attr_model, "attr_ts": _now_utc(), "status": "posted",
        }.items() if v is not None}
        return self.update(eid, changes, actor=actor, reason=reason, pass_="attribute")

    # ── period close (lock) ──
    @serialize_spend_ledger_mutation
    def lock_period(self, period, reason="", actor="?"):
        """Close a period: everything in/before `period` becomes immutable. Returns the count locked."""
        self._conn.execute("INSERT OR REPLACE INTO ledger_locks (period,locked_at,reason,actor) VALUES (?,?,?,?)",
                           (period, _now_utc(), reason, actor))
        rows = self._conn.execute("SELECT id FROM spend_events WHERE period<=? AND status!='locked'", (period,)).fetchall()
        for (rid,) in rows:
            self._conn.execute("UPDATE spend_events SET status='locked', locked=1, locked_at=?, lock_reason=? WHERE id=?",
                               (_now_utc(), reason, rid))
            self._audit(rid, actor, "lock", "status", None, "locked", reason or f"period {period} closed")
        self._conn.commit()
        return len(rows)

    # ── corrections after lock: reverse / adjust (new rows; never touch the locked one) ──
    def _clone_for_correction(self, eid, kind_field, actor, reason, negate=False, overrides=None,
                              delta=False):
        row = self._conn.execute("SELECT * FROM spend_events WHERE id=?", (eid,)).fetchone()
        if not row:
            raise ValueError(f"no spend event {eid!r}")
        money_columns = (*USD_COLS, API_PRICE_ESTIMATE_COLUMN)
        if delta:
            row = self.effective_spend_event(eid)
            overrides = self._replace_price_estimate(row, overrides or {})
            # "0.0000" and "0" are the same amount, and an unchanged amount needs no correction.
            if all(to_dec(row[k]) == to_dec(v) if k in money_columns else str(row[k]) == str(v)
                   for k, v in overrides.items()):
                return eid
        ev = {k: row[k] for k in self._cols}
        for jc in _JSON_COLS:                                 # deserialise so record_event() re-serialises cleanly
            if ev.get(jc):
                try:
                    ev[jc] = json.loads(ev[jc])
                except Exception:
                    pass
        for k in ("id", "row_hash", "prev_hash", "status", "locked", "locked_at", "lock_reason",
                  "revision", "ts_utc", "occurred_at", "recorded_at", "day", "period", "dedup_key"):
            ev.pop(k, None)
        if negate:
            for c in money_columns:
                ev[c] = str(-to_dec(row[c]))
        elif delta:
            # A CORRECTION POSTS THE DIFFERENCE, BECAUSE THE ORIGINAL ROW STAYS.
            #
            # This branch used to clone the original's amounts and let `overrides` replace some of them, so
            # the ledger ended up holding BOTH rows in full. MEASURED: an event of realtime=1,000,000 /
            # batch=250,000, adjusted to realtime=400,000, summed to realtime 1,400,000 and batch 500,000 —
            # the correction INFLATED the figure it was called to reduce, and doubled a column nobody
            # touched. reverse() had this right all along (it negates every column, so original + reversal
            # is exactly zero); adjust() was the same idea with the arithmetic left out.
            #
            # Every micro column gets a delta: the ones named in `changes` move to (new - old), and the ones
            # not named move by ZERO. A column omitted from a correction means "unchanged", and the only
            # posting that leaves a running total unchanged is 0 — not a second copy of it.
            for c in money_columns:
                want = (overrides or {}).get(c)
                ev[c] = str(to_dec(want) - to_dec(row[c])) if want is not None else "0"
            overrides = {k: v for k, v in (overrides or {}).items() if k not in money_columns}
        ev[kind_field] = eid
        ev["source"] = (row["source"] or "") + (":" + kind_field.split("_")[0])   # distinct id from the original
        ev.update(overrides or {})
        new_id = self.record_event(ev)                              # posts into the CURRENT open period
        self._audit(new_id, actor, "reverse" if negate else "adjust", kind_field, None, eid, reason)
        self._conn.commit()
        return new_id

    @serialize_spend_ledger_mutation
    def audit(self, event_id, actor, pass_, field, old, new, reason):
        """Append one row to the hash-chained audit log — the ONLY supported way in from outside.

        It exists because two modules had already gone around it: budget.quarantine_charge and
        budget.reattribute_providers both INSERTed straight into spend_audit, leaving 796 rows with no
        hash and, until the fix above, breaking every audit write that came after them. A private method
        with no public equivalent is an invitation to write the INSERT by hand."""
        self._audit(event_id, actor, pass_, field, old, new, reason)
        self._conn.commit()

    @serialize_spend_ledger_mutation
    def reverse(self, eid, actor="?", reason=""):
        """Post a reversing entry (negates the original) into the open period. The original stays untouched.

        REFUSES AN EVENT THAT HAS ALREADY BEEN ADJUSTED. A reversal negates the ORIGINAL amounts, so on an
        event carrying corrections it cancels the original and leaves the deltas behind: measured, an event
        of 1,000,000 adjusted down to 400,000 and then reversed summed to MINUS 600,000 — a negative figure
        for money that never existed, in the table the statement is built from.

        There is no single obviously-right answer (reverse the net? reverse and orphan the corrections?), so
        this refuses and says which entries are in the way rather than picking one and being quietly wrong
        about somebody's books. Reverse the adjustments first, or reverse the net explicitly."""
        adjs = [r[0] for r in self._conn.execute(
            "SELECT id FROM spend_events WHERE adjusts_id=?", (eid,)).fetchall()]
        if adjs:
            raise ValueError(
                f"event {eid!r} has {len(adjs)} adjustment(s) posted against it ({', '.join(map(str, adjs[:5]))}"
                f"{'...' if len(adjs) > 5 else ''}). Reversing it would negate the ORIGINAL amounts and leave "
                f"those corrections standing, producing a total for money that was never spent. Reverse the "
                f"adjustments first, or post an explicit reversal of the net.")
        return self._clone_for_correction(eid, "reverses_id", actor, reason, negate=True)

    @serialize_spend_ledger_mutation
    def adjust(self, eid, changes, actor="?", reason=""):
        """Post a DELTA so the original and this entry SUM to the corrected figure. Linked via adjusts_id.

        `changes` states the values the event SHOULD have had; the entry posted here is the difference, so
        that `SUM(column)` across the pair equals what you asked for. The original is never touched — that
        is the whole point of a locked period — which is exactly why the correction must be a difference
        and not a second full copy.

        Non-amount fields in `changes` (project, org, tags) are attributes rather than quantities and are
        carried across as given; only the micro columns are differenced."""
        return self._clone_for_correction(eid, "adjusts_id", actor, reason, negate=False,
                                          overrides=changes, delta=True)

    @own_spend_ledger_read_scope
    def effective_spend_event(self, event_id):
        """One observation's current facts and net amounts, retaining its correction records."""
        rows = self._conn.execute(
            "SELECT * FROM spend_events WHERE id=? OR adjusts_id=? OR reverses_id=? ORDER BY rowid",
            (event_id, event_id, event_id)).fetchall()
        if not rows:
            return None
        result = dict(rows[-1])
        for column in (*USD_COLS, API_PRICE_ESTIMATE_COLUMN):
            result[column] = str(sum((to_dec(row[column]) for row in rows), to_dec(0)))
        return result

    @own_spend_ledger_read_scope
    def budget_effective_event_amount(self, event_id):
        """A measured call's current budget value, including its replacing corrections."""
        from .ledger_money_aggregation import LLM_USD_COLS
        row = self.effective_spend_event(event_id) or {}
        return sum((to_dec(row.get(column)) for column in (*LLM_USD_COLS, API_PRICE_ESTIMATE_COLUMN)), to_dec(0))

    # ── R: read ──
    @own_spend_ledger_read_scope
    def get(self, eid):
        r = self._conn.execute("SELECT * FROM spend_events WHERE id=?", (eid,)).fetchone()
        return self._row(r) if r else None

    @own_spend_ledger_read_scope
    def history(self, eid):
        """The full change timeline for an event (from spend_audit)."""
        return [{k: r[k] for k in r.keys()}
                for r in self._conn.execute("SELECT * FROM spend_audit WHERE event_id=? ORDER BY id", (eid,))]

    @staticmethod
    def _row(r):
        d = {k: r[k] for k in r.keys()}
        d.pop(LEDGER_OCCURRED_AT_UTC_MS_COLUMN, None)
        for jc in _JSON_COLS:
            if d.get(jc):
                try:
                    d[jc] = json.loads(d[jc])
                except Exception:
                    pass
        return d

    def _where(self, since, until, where):
        validate_ledger_date_bounds(since, until)
        sql, args = "", []
        if since:
            sql += " AND day >= ?"; args.append(since)
        if until:
            sql += " AND day <= ?"; args.append(until)
        for k, v in (where or {}).items():
            if k not in self._cols:
                raise ValueError(f"unknown filter column {k!r}")
            sql += f" AND {k} = ?"; args.append(v)
        return sql, args

    # ── S: search / query ──
    def query(self, since=None, until=None, where=None, limit=None):
        """Compatibility dictionaries from the bounded, read-only consumer surface.

        ``limit`` is a fail-loud completeness cap, never a truncated head. Reads
        observe committed data; lifecycle/correction reads stay on the writer.
        """
        from spendguard.store.spend_search.ledger_read_accessors import resolve_read_spend_events as read_spend_events
        return [self._row(row) for row in read_spend_events(
            since=since, until=until, where=where, limit=limit, path=self.db_path)]

    def untyped_money_axis_candidates(self, model=None):
        """Return the complete, paged set of unambiguous legacy cost-kind candidates."""
        from spendguard.store.spend_search.ledger_read_accessors import resolve_read_untyped_money_axis_candidates
        return [self._row(row) for row in resolve_read_untyped_money_axis_candidates(model, self.db_path)]

    def category_col(self, kind):
        """The money column for a spend category (batch→batch_usd, …), from the canonical _KIND_TO_USD map.
        Raises on an unknown kind — so a category filter can never silently mis-map to a wrong/absent field and
        return zero rows. This is the schema's OWN definition of a category, not a guessed 'type' string."""
        col = _KIND_TO_USD.get((kind or "").lower())
        if not col:
            raise ValueError(f"unknown spend category {kind!r}; expected one of {sorted(set(_KIND_TO_USD))}")
        return col

    def in_category(self, kind, since=None, until=None, where=None):
        """Rows with spend in `kind` — identified by that category's money COLUMN being populated (the schema's
        own definition, via category_col), so there is no derived type field to mis-map. Newest day first."""
        col = self.category_col(kind)
        from spendguard.store.spend_search.ledger_read_accessors import resolve_read_spend_events as read_spend_events
        return [self._row(row) for row in read_spend_events(
            since=since, until=until, where=where, category_column=col, path=self.db_path)]

    # ── rollup: cost breakdown, billed vs est-value split (exact micros + usd; voided/reversed excluded) ──
    def rollup(self, group_by=None, since=None, until=None, where=None, include_meta=False):
        money_columns = (*USD_COLS, API_PRICE_ESTIMATE_COLUMN)
        cols = [group_by] if isinstance(group_by, str) else list(group_by or [])
        for g in cols:
            if g not in self._cols:
                raise ValueError(f"unknown group_by column {g!r}")
        w, args = self._where(since, until, where)
        if not include_meta:
            w += " AND COALESCE(is_meta,0)=0"
        w += " AND COALESCE(status,'') NOT IN ('void')"       # void excluded; a reversed pair nets to 0 via its negation
        from spendguard.store.spend_search.ledger_read_contracts import LedgerReadRequest
        from spendguard.store.spend_search.ledger_read_accessors import resolve_read_ledger_rows as read_ledger_rows
        request = LedgerReadRequest(columns=tuple(cols) + tuple(f"SUM({SPEND_EVENT_NANO_COLUMNS[c]}) AS {c}" for c in money_columns)
            + ("COUNT(*) AS n",), where_sql="1=1" + w, parameters=tuple(args), group_by=tuple(cols))

        def pack(row):
            vals = {c: spend_event_nano_sum_to_decimal(row[len(cols) + i]) for i, c in enumerate(money_columns)}
            billed = sum((vals[c] for c in BILLED_USD_COLS), Decimal(0))
            out = {c: float(vals[c]) for c in money_columns}
            out.update(billed_usd=float(billed), est_value_usd=float(vals["est_chat_usd"]), n=row[-1])
            return out
        rows = [row.values for row in read_ledger_rows(request, path=self.db_path)]
        empty = {**{c: 0.0 for c in money_columns}, "billed_usd": 0.0, "est_value_usd": 0.0, "n": 0}
        if not cols:
            return pack(rows[0]) if rows and rows[0][-1] else empty
        return {(tuple(row[i] for i in range(len(cols))) if len(cols) > 1 else row[0]): pack(row) for row in rows}

    def by_repo(self, repo, since=None, until=None):
        return self.rollup(since=since, until=until, where={"repo": repo})

    # THE COUNTABLE FILTER, in ONE place. `charges` had this as the `countable_charges` view (exclude meta,
    # reconciliation markers, quarantined-impossible, and reconstructed-already-counted rows). On spend_events
    # the same four exclusions are flags, and this is the single definition the cap and every "what did we
    # spend" reader shares — so the cap's meaning can never drift from a report's.
    _COUNTABLE = ("COALESCE(is_meta,0)=0 AND COALESCE(reconciled,0)=0 "
                  "AND COALESCE(status,'') NOT IN ('void','reversed') "
                  "AND COALESCE(cost_basis,'') != 'reconstructed'")

    # est-value and subscription are excluded from "spend" the same way void is, but they are NOT subject to
    # the reconciled/reconstructed exclusions (those are LLM-metering concepts) — so each category names its
    # own filter rather than reusing _COUNTABLE, which is what keeps the five apart in the READ path too.
    _LIVE_FILTER = "COALESCE(is_meta,0)=0 AND COALESCE(status,'') NOT IN ('void','reversed')"

    def _cat_dec(self, cols, filt, since=None, until=None, where=None, **filters):
        """EXACT Decimal Σ over ONE category's column(s) under `filt` — the single machine behind every
        category accessor, so the split ('never sum est-value into real $') is structural, not a convention
        each caller has to remember. Returns a decimal string."""
        w, args = self._where(since, until, {**(where or {}), **filters})
        if filt:
            w += " AND " + filt
        from .ledger_daily_rollup import read_daily_rollup_category
        accelerated = read_daily_rollup_category(self, cols, filt, since, until, {**(where or {}), **filters})
        if accelerated is not None:
            return accelerated
        sums = ", ".join(f"dec_sum({spend_event_nano_expression(c)})" for c in cols)
        cursor = self._conn.execute(f"SELECT {sums} FROM spend_events WHERE 1=1" + w, args)
        try:
            r = cursor.fetchone()
            return format(sum((spend_event_nano_sum_to_decimal(None if x is None else int(x))
                               for x in r), Decimal(0)), 'f')
        finally:
            cursor.close()

    def _restore_spend_aggregate_connection(self):
        """Install a fully tuned replacement; failed initialization never leaks admission."""
        from .ledger_money_aggregation import _DecSum
        replacement = config.open_ledger_connection(
            self.db_path, timeout=config.LEDGER_WRITE_TIMEOUT_S)
        try:
            replacement.row_factory = sqlite3.Row
            replacement.create_aggregate("dec_sum", 1, _DecSum)
        except BaseException:
            replacement.close()
            raise
        self._conn = replacement

    @own_spend_ledger_read_scope
    def spent_dec(self, since=None, until=None, where=None, *,
                  deadline_s=config.LEDGER_QUERY_DEADLINE_S, include_estimates=False, **filters):
        """EXACT Decimal total of COUNTABLE **LLM** spend — batch + realtime ONLY (the LLM cap's number and the
        honest 'what we spent on LLM'). NOT est-value, NOT GPU, NOT the subscription fee: those are separate
        categories with their own accessors (est_value_dec / remote_dec / subscription_dec) and must never be
        summed in here. Excludes meta, reconciliation markers, impossible-quarantined (void), and reconstructed
        rows — the same four the legacy countable_charges view excluded. Returns a decimal string.

        ``deadline_s`` is a relative monotonic wall-clock duration. None preserves
        the legacy unbounded read. Plain pending writes use a separate committed
        snapshot; expiry raises LedgerQueryDeadline, never an incomplete aggregate."""
        from .ledger_money_aggregation import LLM_USD_COLS
        cols = LLM_USD_COLS + ((API_PRICE_ESTIMATE_COLUMN,) if include_estimates else ())
        if self._conn is None:
            self._restore_spend_aggregate_connection()
        if deadline_s is None:
            return self._cat_dec(cols, self._COUNTABLE, since=since, until=until, where=where, **filters)
        from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline, ledger_sqlite_error_is_transient
        from .ledger_writer import ledger_connection_commit_deferred, require_ledger_writer_request_live
        if ledger_connection_commit_deferred(self._conn):
            # Never interrupt or dispose the reserved transaction to enforce a
            # read timeout. A late complete read fails the enclosing bulk scope.
            require_ledger_writer_request_live()
            result = self._cat_dec(cols, self._COUNTABLE, since=since, until=until, where=where, **filters)
            require_ledger_writer_request_live()
            return result
        if not math.isfinite(deadline_s) or deadline_s <= 0:
            raise LedgerQueryDeadline(deadline_s)
        expires = time.monotonic() + deadline_s
        expired = False

        def _spend_aggregate_progress_expired():
            nonlocal expired
            expired = time.monotonic() >= expires
            return expired

        connection = self._conn
        previous_progress, previous_interval = getattr(connection, "_ledger_progress", (None, 0))
        connection.set_progress_handler(_spend_aggregate_progress_expired,
                                        config.LEDGER_QUERY_PROGRESS_VM_INSTRUCTIONS)
        try:
            result = self._cat_dec(cols, self._COUNTABLE, since=since, until=until,
                                   where=where, **filters)
            if _spend_aggregate_progress_expired():
                raise LedgerQueryDeadline(deadline_s)
            return result
        except sqlite3.OperationalError as error:
            if ledger_sqlite_error_is_transient(error) and (expired or time.monotonic() >= expires):
                expired = True
                raise LedgerQueryDeadline(deadline_s) from error
            raise
        except LedgerQueryDeadline:
            # Managed cursors can enforce the shared request expiry before this
            # aggregate's progress callback runs. Its direct handle still needs
            # the same disposal and recovery as a locally observed interruption.
            expired = True
            raise
        finally:
            connection.set_progress_handler(previous_progress, previous_interval)
            if expired and not getattr(connection, "_ledger_owned_read_deadline", False):
                # This is SpendLedger's direct, counted handle, not config's keyed
                # pool. Replace it before the thread-local ledger can be reused.
                connection.close()
                self._conn = None
                self._total_memo = None
                self._restore_spend_aggregate_connection()

    def _freshness_token(self):
        """A cheap O(1) token that changes whenever spend_events could have changed — so a value memoized against
        it is never stale. TWO sources, because a single connection cannot see every writer:
          • self._conn.total_changes — rows inserted/updated/deleted by THIS connection (our own record_event /
            update / delete). PRAGMA data_version deliberately does NOT move for our own commits, so this covers them.
          • PRAGMA data_version — moves when ANOTHER connection commits (another thread here, or another PROCESS
            sharing this cross-process ledger); it does not move for our own writes.
        Their union catches every mutation from any writer, so it is safe to trust for cache invalidation. Both are
        pure reads (an attribute + a pragma) — no table scan."""
        if getattr(self, "_budget_projection_snapshot", False):
            generation_before = self._budget_projection_generation_observer()
            self._conn.execute("PRAGMA schema_version").fetchone()
            generation_after = self._budget_projection_generation_observer()
            return generation_before if generation_before == generation_after else object()
        if not self._explicit_owned_connection:
            from .ledger_writer import run_ledger_write, current_ledger_writer_connection
            def read_spend_total_generation():
                owner = current_ledger_writer_connection(self.db_path)
                return (owner, owner.total_changes,
                        owner.execute("PRAGMA data_version").fetchone()[0])
            return run_ledger_write(read_spend_total_generation, self.db_path)
        dv = self._conn.execute("PRAGMA data_version").fetchone()[0]
        return (self._conn.total_changes, dv)

    @own_spend_ledger_read_scope
    def running_llm_total_dec(self, *, deadline_s=config.LEDGER_QUERY_DEADLINE_S):
        """The whole-ledger countable LLM total (identical to spent_dec() with no window), MEMOIZED on
        _freshness_token so a REPEAT read is O(1) instead of re-summing the table. This is the flow-receipt
        baseline (calls.context enter + receipt.emit_flow exit): a chat loop opens hundreds of flow contexts and
        each enter used to SCAN all of spend_events (356k rows) through the per-row dec_sum aggregate — ~0.14s
        each, far worse walking the WAL under a concurrent writer (one honestreview run paid ~734 such scans).
        The NUMBER is byte-identical to spent_dec(); only the re-summation is removed. Caps/reports keep their own
        live (un-memoized) spent_dec path — this accessor is a display baseline, never a spend gate."""
        from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline
        from .ledger_writer import ledger_connection_commit_deferred
        expires = None
        if deadline_s is not None:
            if (not math.isfinite(deadline_s) or deadline_s <= 0
                    or (self._conn.in_transaction and not ledger_connection_commit_deferred(self._conn)
                        and not getattr(self, "_budget_projection_snapshot", False))):
                raise LedgerQueryDeadline(deadline_s)
            expires = time.monotonic() + deadline_s
        if ledger_connection_commit_deferred(self._conn) or (
                self._conn.in_transaction and not getattr(self, "_budget_projection_snapshot", False)):
            # SQLite's total_changes/data_version do not change on ROLLBACK.
            # Pending values therefore must neither use nor populate a memo
            # shared with readers after this transaction (or savepoint) exits.
            self._total_memo = None
            remaining = None if expires is None else expires - time.monotonic()
            return self.spent_dec(deadline_s=remaining)
        tok = self._freshness_token()
        remaining = None if expires is None else expires - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise LedgerQueryDeadline(deadline_s)
        memo = self._total_memo
        if memo is not None and memo[0] == tok:
            return memo[1]
        val = self.spent_dec(deadline_s=remaining)       # only recompute on mutation; the read remains bounded
        self._total_memo = (tok, val)
        return val

    def remote_dec(self, since=None, until=None, where=None, **filters):
        """EXACT Decimal total of real GPU/remote-compute spend — the number the COMPUTE cap governs, kept
        apart from the LLM cap on purpose (a box download can burn GPU-$ without any LLM call)."""
        return self._bounded_category_total(("remote_compute_usd",), self._COUNTABLE,
                                            since=since, until=until, where=where, **filters)

    def est_value_dec(self, since=None, until=None, where=None, **filters):
        """EXACT Decimal total of est-VALUE (est_chat_usd) — what subscription-covered usage WOULD have cost at
        API rates. Real money did NOT change hands for this, so it is reported on its own axis and is NEVER
        added into a real $ total or a cap."""
        return self._bounded_category_total(("est_chat_usd",), self._LIVE_FILTER,
                                            since=since, until=until, where=where, **filters)

    def subscription_dec(self, since=None, until=None, where=None, **filters):
        """EXACT Decimal total of the subscription FLAT FEE (subscription_usd) — real money, but a plan fee, not
        per-call spend, so it is its own line and not folded into the LLM cap."""
        return self._bounded_category_total(("subscription_usd",), self._LIVE_FILTER,
                                            since=since, until=until, where=where, **filters)

    def _bounded_category_total(self, cols, filt, since=None, until=None, where=None, **filters):
        """Read committed category totals through the deadline-owning, disposable reader."""
        if getattr(self, "_budget_projection_connection_owned", False):
            return self._cat_dec(cols, filt, since=since, until=until, where=where, **filters)
        from spendguard.store.spend_search.ledger_read_contracts import LedgerReadRequest
        from spendguard.store.spend_search.ledger_read_accessors import resolve_read_ledger_rows as read_ledger_rows
        w, args = self._where(since, until, {**(where or {}), **filters})
        if filt:
            w += " AND " + filt
        rows = read_ledger_rows(LedgerReadRequest(
            columns=tuple(f"SUM({SPEND_EVENT_NANO_COLUMNS[column]}) AS {column}" for column in cols),
            where_sql="1=1" + w, parameters=tuple(args)), path=self.db_path)
        return format(sum((spend_event_nano_sum_to_decimal(value) for value in rows[0].values), Decimal(0)), 'f')

    # The lifecycle-status EXCLUSION, named once (same enum the DDL defines: draft|posted|reconciled|locked|
    # reversed|void). Reused by the grouped/meta primitives so the "not a void/reversed entry" rule lives in one
    # place rather than re-inlined per method — the same reason _COUNTABLE exists.
    _NOT_VOID = "COALESCE(status,'') NOT IN ('void','reversed')"
    # The unpriced EXCLUSION, named once. Unpriced rows carry $0 (the price is unknown, not zero), so they never
    # change a money sum, but they DO change a COUNT and would show as their own basis bucket — the reader that
    # wants workload-only excludes them with this. (cost_basis is a controlled enum, set only by our writers.)
    _NOT_UNPRICED = "COALESCE(cost_basis,'') != 'unpriced'"

    def _receipt_project_detail_rows(self, project, since, *, all_projects=False, project_bounds=None,
                                     selected_project=None):
        """Read project detail from covered closed days and the bounded live day."""
        from .ledger_money_aggregation import LLM_USD_COLS
        if self._conn is None:
            import copy
            from spendguard.store.spend_search.ledger_read_accessors import resolve__ledger_read_connection
            with resolve__ledger_read_connection(path=self.db_path) as connection:
                snapshot = copy.copy(self)
                snapshot._conn = connection
                connection.execute("BEGIN")
                return snapshot._receipt_project_detail_rows(project, since, all_projects=all_projects,
                                                             project_bounds=project_bounds, selected_project=selected_project)
        from .ledger_daily_rollup import reporting_rollup_open_day
        from .ledger_project_spend_rollup import PROJECT_SPEND_ROLLUP_TABLE, require_project_spend_coverage
        open_day = reporting_rollup_open_day(self._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
        require_project_spend_coverage(self._conn, open_day, since=since)
        if selected_project is not None and not self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (PROJECT_SPEND_ROLLUP_TABLE + "_project_day",),
        ).fetchone():
            from .ledger_receipt_est_rollup import ReceiptRollupNotReady
            raise ReceiptRollupNotReady(f"project spend index pending at boundary {open_day}")
        money_columns = [SPEND_EVENT_NANO_COLUMNS[column] for column in LLM_USD_COLS]
        token_columns = ("in_tok", "cache_read_tok", "cache_write_tok")
        project_column = "project_primary," if all_projects else ""
        basis_column = ",cost_basis" if all_projects else ""
        project_predicate = "" if all_projects else " AND project_primary=?"
        parameters = (since or "", open_day) if all_projects else (since or "", open_day, project)
        if selected_project is not None:
            project_predicate += " AND project_primary=?"
            parameters += (selected_project,)
        if project_bounds is not None:
            lower, upper = project_bounds
            if lower is not None:
                project_predicate += " AND project_primary>=?"
                parameters += (lower,)
            if upper is not None:
                project_predicate += " AND project_primary<?"
                parameters += (upper,)
        dimensions = "day,is_meta,reconciled,status,recon_marker,money_sign"
        closed = self._conn.execute(
            f"SELECT {project_column}{dimensions},{','.join(money_columns)},{','.join(token_columns)},event_count{basis_column} "
            f"FROM {PROJECT_SPEND_ROLLUP_TABLE} WHERE day>=? AND day<?{project_predicate}",
            parameters).fetchall()
        money = "+".join(f"COALESCE({spend_event_nano_expression(column)},0)" for column in LLM_USD_COLS)
        sign = f"CASE WHEN ({money})>0 THEN 1 WHEN ({money})<0 THEN -1 ELSE 0 END"
        source_dimensions = "day,is_meta,reconciled,status,recon_marker," + sign
        sums = ",".join(f"dec_sum({spend_event_nano_expression(column)})" for column in LLM_USD_COLS)
        tokens = ",".join(f"CASE WHEN COUNT({column})=COUNT(*) THEN SUM({column}) END" for column in token_columns)
        live = self._conn.execute(
            f"SELECT {project_column}{source_dimensions},{sums},{tokens},COUNT(*){basis_column} FROM spend_events "
            f"WHERE day>=? AND day>=?{project_predicate} GROUP BY {project_column}{source_dimensions}{basis_column}",
            parameters).fetchall()
        return [*closed, *live]

    def receipt_project_estimate_rows(self, since, until, project=None):
        """Read project estimate cells from covered days and the current UTC day."""
        if self._conn is None:
            import copy
            from spendguard.store.spend_search.ledger_read_accessors import resolve__ledger_read_connection
            with resolve__ledger_read_connection(path=self.db_path) as connection:
                snapshot = copy.copy(self)
                snapshot._conn = connection
                connection.execute("BEGIN")
                return snapshot.receipt_project_estimate_rows(since, until, project)
        from .ledger_daily_rollup import reporting_rollup_open_day
        from .ledger_project_est_rollup import read_project_est_rollup
        boundary = reporting_rollup_open_day(self._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
        return read_project_est_rollup(self._conn, since, until, boundary, project)

    def receipt_project_estimate_sources(self, since, until):
        """Read the authoritative estimate sources represented in a time window."""
        if self._conn is None:
            import copy
            from spendguard.store.spend_search.ledger_read_accessors import resolve__ledger_read_connection
            with resolve__ledger_read_connection(path=self.db_path) as connection:
                snapshot = copy.copy(self)
                snapshot._conn = connection
                connection.execute("BEGIN")
                return snapshot.receipt_project_estimate_sources(since, until)
        from .ledger_daily_rollup import reporting_rollup_open_day
        from .ledger_project_est_rollup import read_project_estimate_sources
        boundary = reporting_rollup_open_day(self._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
        return read_project_estimate_sources(self._conn, since, until, boundary)

    def receipt_all_project_detail_rows(self, since, *, project_bounds=None, selected_project=None):
        """Read every project in one closed-day and one live-day pass, retaining cost basis."""
        groups = {}
        for project, *row in self._receipt_project_detail_rows(None, since, all_projects=True, project_bounds=project_bounds,
                                                              selected_project=selected_project):
            if project is not None:
                groups.setdefault(project, []).append(tuple(row))
        return groups

    def receipt_external_daily_groups(self, since):
        """Group external spend from covered days and the current ledger day."""
        if self._conn is None:
            import copy
            from spendguard.store.spend_search.ledger_read_accessors import resolve__ledger_read_connection
            with resolve__ledger_read_connection(path=self.db_path) as connection:
                snapshot = copy.copy(self)
                snapshot._conn = connection
                connection.execute("BEGIN")
                return snapshot.receipt_external_daily_groups(since)
        from .ledger_daily_rollup import reporting_rollup_open_day
        from .ledger_project_spend_rollup import PROJECT_SPEND_ROLLUP_TABLE, require_project_spend_coverage
        open_day = reporting_rollup_open_day(self._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
        require_project_spend_coverage(self._conn, open_day, since=since)
        money_column = SPEND_EVENT_NANO_COLUMNS["external_usd"]
        filters = f"is_meta=0 AND {self._NOT_VOID} AND {self._NOT_UNPRICED}"
        closed = self._conn.execute(
            f"SELECT day,dec_sum({money_column}),SUM(event_count) FROM {PROJECT_SPEND_ROLLUP_TABLE} "
            f"WHERE day>=? AND day<? AND {filters} GROUP BY day", (since or "", open_day)).fetchall()
        where, parameters = self._where(since, None, {"is_meta": 0})
        live = self._conn.execute(
            f"SELECT day,dec_sum({spend_event_nano_expression('external_usd')}),COUNT(*) FROM spend_events "
            f"WHERE (day>=? OR day IS NULL){where} AND {self._NOT_VOID} AND {self._NOT_UNPRICED} GROUP BY day",
            (open_day, *parameters)).fetchall()
        return {day: {"usd": format(spend_event_nano_sum_to_decimal(int(amount or 0)), 'f'), "n": count}
                for day, amount, count in (*closed, *live)}

    def receipt_project_cache_groups(self, since, project):
        """Preserve day-level missing-token semantics when combining project rows."""
        from .ledger_money_aggregation import LLM_USD_COLS
        rows = self._receipt_project_detail_rows(project, since)
        groups = {}
        for row in rows:
            day, _meta, reconciled, status = row[:4]
            if reconciled or status in ("void", "reversed"):
                continue
            token_columns = ("in_tok", "cache_read_tok", "cache_write_tok")
            group = groups.setdefault(day, {**{column: 0 for column in token_columns}, "usd": "0", "n": 0})
            amount = sum((spend_event_nano_sum_to_decimal(int(value)) if value is not None else Decimal(0)
                          for value in row[6:6 + len(LLM_USD_COLS)]), Decimal(0))
            group["usd"] = format(Decimal(group["usd"]) + amount, 'f')
            group["n"] += row[-1]
            for column, value in zip(token_columns, row[-4:-1]):
                group[column] = None if group[column] is None or value is None else group[column] + value
        return groups

    def receipt_reconciliation_totals(self, windows, gate_api, provider_marker, where=None, unattributed_project=None):
        """Aggregate signed reconciliation in one bounded read for all requested windows."""
        from .ledger_money_aggregation import LLM_USD_COLS
        from spendguard.store.spend_search.ledger_read_contracts import LedgerReadRequest
        from spendguard.store.spend_search.ledger_read_accessors import (
            resolve_read_ledger_rows, resolve_require_ledger_time_bound,
        )

        if not windows:
            return {}
        for boundary in windows.values():
            resolve_require_ledger_time_bound(boundary, "since")
            validate_ledger_date_bounds(boundary)
        from .ledger_receipt_est_rollup import receipt_rollups_are_required
        if receipt_rollups_are_required() and set(where or {}) == {"project_primary"}:
            rows = self._receipt_project_detail_rows(where["project_primary"], min(windows.values()))
            output = {}
            for window, boundary in windows.items():
                selected = [row for row in rows if row[0] >= boundary and row[4] == provider_marker
                            and row[2] == 1 and not row[1] and row[3] not in ("void", "reversed")]
                positive = sum(sum(int(value or 0) for value in row[6:6 + len(LLM_USD_COLS)])
                               for row in selected if row[5] > 0)
                negative = sum(sum(int(value or 0) for value in row[6:6 + len(LLM_USD_COLS)])
                               for row in selected if row[5] < 0)
                provider = float(spend_event_nano_sum_to_decimal(positive))
                over = float(abs(spend_event_nano_sum_to_decimal(negative)))
                gate = gate_api[window]
                output[window] = {"reconciled_provider": provider, "over_attribution": over,
                                  "reconciliation_count": sum(row[-1] for row in selected),
                                  "gate_recorded": gate,
                                  "api_total": gate + provider - over if gate is not None else None}
            return output
        money = " + ".join(f"COALESCE({SPEND_EVENT_NANO_COLUMNS[c]},0)" for c in LLM_USD_COLS)
        projections, parameters = [], []
        for boundary in windows.values():
            for condition in (f"({money}) > 0", f"({money}) < 0",
                              f"({money}) > 0 AND COALESCE(project_primary,'') IN ('', ?)",
                              f"({money}) < 0 AND COALESCE(project_primary,'') IN ('', ?)"):
                projections.append(f"SUM(CASE WHEN day >= ? AND {condition} THEN ({money}) ELSE 0 END)")
                parameters.append(boundary)
                if "?" in condition:
                    parameters.append(unattributed_project)
            projections.append("SUM(CASE WHEN day >= ? THEN 1 ELSE 0 END)")
            parameters.append(boundary)
        predicate, scope_parameters = self._where(min(windows.values()), None, where)
        predicate += " AND recon_marker=? AND COALESCE(reconciled,0)=1 AND COALESCE(is_meta,0)=0 AND " + self._NOT_VOID
        scope_parameters.append(provider_marker)
        result = resolve_read_ledger_rows(LedgerReadRequest(
            columns=tuple(projections), where_sql="1=1" + predicate,
            parameters=tuple(parameters + scope_parameters)), path=self.db_path)[0].values
        keys = ("reconciled_provider", "over_attribution", "unattributed_reconciled",
                "unattributed_over_attribution")
        output = {}
        width = len(keys) + 1
        for index, window in enumerate(windows):
            values = result[index * width:(index + 1) * width]
            output[window] = {key: float(abs(spend_event_nano_sum_to_decimal(value)))
                              for key, value in zip(keys, values)}
            split = output[window]
            split["reconciliation_count"] = values[-1] or 0
            split["gate_recorded"] = gate_api[window]
            split["api_total"] = (gate_api[window] + split["reconciled_provider"] - split["over_attribution"]
                                  if gate_api[window] is not None else None)
            if where:
                split.pop("unattributed_reconciled")
                split.pop("unattributed_over_attribution")
        return output

    # ── grouped / distinct / min primitives — the query shapes budget's per-provider/project/key/day/basis
    #    reports need, so `budget` is a thin facade over this class and no consumer writes raw spend_events SQL.
    def push_rollup_groups(self, cols, since=None):
        """Read the background-maintained push projection on one snapshot."""
        import copy
        from .ledger_daily_rollup import reporting_rollup_open_day, request_push_rollup_maintenance
        from .ledger_push_rollup import read_push_rollup
        from spendguard.store.spend_search.ledger_read_accessors import resolve__ledger_read_connection
        boundary = reporting_rollup_open_day(self._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
        with resolve__ledger_read_connection(path=self.db_path) as connection:
            snapshot = copy.copy(self)
            snapshot._conn = connection
            connection.execute("BEGIN")
            return read_push_rollup(snapshot, cols, boundary, request_push_rollup_maintenance, since)

    def receipt_rollup_groups(self, since, until, *, basis=False):
        """Read receipt measures from this ledger's pinned connection."""
        from .ledger_daily_rollup import reporting_rollup_open_day, request_push_rollup_maintenance
        from .ledger_receipt_est_rollup import read_receipt_est_rollup
        boundary = reporting_rollup_open_day(self._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
        if self._conn is not None:
            return read_receipt_est_rollup(self, since, until, boundary, request_push_rollup_maintenance, basis=basis)
        import copy
        from spendguard.store.spend_search.ledger_read_accessors import resolve__ledger_read_connection
        with resolve__ledger_read_connection(path=self.db_path) as connection:
            snapshot = copy.copy(self)
            snapshot._conn = connection
            connection.execute("BEGIN")
            return read_receipt_est_rollup(snapshot, since, until, boundary, request_push_rollup_maintenance, basis=basis)

    def receipt_activity_groups(self):
        """Read project and intent measures from the receipt daily projection."""
        from .ledger_daily_rollup import reporting_rollup_open_day, request_push_rollup_maintenance
        from .ledger_receipt_est_rollup import read_receipt_activity_rollup
        boundary = reporting_rollup_open_day(self._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
        if self._conn is not None:
            return read_receipt_activity_rollup(self, boundary, request_push_rollup_maintenance)
        import copy
        from spendguard.store.spend_search.ledger_read_accessors import resolve__ledger_read_connection
        with resolve__ledger_read_connection(path=self.db_path) as connection:
            snapshot = copy.copy(self)
            snapshot._conn = connection
            connection.execute("BEGIN")
            return read_receipt_activity_rollup(snapshot, boundary, request_push_rollup_maintenance)

    #    `filt` is a facade-authored predicate over spend_events COLUMNS (never user input); `where` is exact-eq. ──
    def sum_by(self, group_cols, cols=None, filt="", since=None, until=None, where=None, include_void=False,
               int_cols=None):
        """{group → {'usd': decimal-str, 'n': rows[, <int_col>: int …]}} — EXACT grouped money sum over `cols`
        (default all five categories), grouped by `group_cols` (a column name or list). void/reversed excluded unless
        include_void. `int_cols` (an allowlist subset of SUMMABLE_INT_COLS — token columns) are ALSO totalled and
        returned per group, so a caller (by_dims → the SaaS roll-up) can carry tokens without a second query. Group
        values are returned RAW (None/'' as stored); the caller maps them (e.g. → 'unattributed'). The one grouped-sum
        primitive behind by_day / by_dims / by_key / by_*_day / by_basis."""
        from .ledger_money_aggregation import LLM_USD_COLS
        from .ledger_receipt_est_rollup import receipt_rollups_are_required
        if (receipt_rollups_are_required() and group_cols == "day" and cols == ["external_usd"]
                and filt == self._NOT_UNPRICED and until is None and not include_void
                and where == {"is_meta": 0} and not int_cols):
            return self.receipt_external_daily_groups(since)
        if (receipt_rollups_are_required() and group_cols == "day" and cols == LLM_USD_COLS
                and filt == "COALESCE(reconciled,0)=0" and until is None and not include_void
                and set(where or {}) == {"project_primary"}
                and int_cols == ["in_tok", "cache_read_tok", "cache_write_tok"]):
            return self.receipt_project_cache_groups(since, where["project_primary"])
        gcols = [group_cols] if isinstance(group_cols, str) else list(group_cols)
        allcols = cols or USD_COLS
        icols = list(int_cols or [])
        for g in gcols:
            if g not in self._cols:
                raise ValueError(f"unknown group column {g!r}")
        for c in allcols:
            if c not in USD_COLS:
                raise ValueError(f"{c!r} is not a money column")
        for c in icols:
            if c not in SUMMABLE_INT_COLS:      # allowlist — never an arbitrary column name interpolated into SQL
                raise ValueError(f"{c!r} is not a summable integer column")
        w, args = self._where(since, until, where)
        if not include_void:
            w += " AND " + self._NOT_VOID
        if filt:
            w += " AND " + filt
        from spendguard.store.spend_search.ledger_read_contracts import LedgerReadRequest
        from spendguard.store.spend_search.ledger_read_accessors import resolve_read_ledger_rows as read_ledger_rows
        projections = tuple(gcols) + tuple(f"SUM({SPEND_EVENT_NANO_COLUMNS[c]}) AS {c}" for c in allcols)
        projections += tuple(f"CASE WHEN COUNT({c}) = COUNT(*) THEN SUM({c}) ELSE NULL END AS {c}"
                             for c in icols) + ("COUNT(*) AS n",)
        out = {}
        base = len(gcols)
        for row in read_ledger_rows(LedgerReadRequest(columns=projections, where_sql="1=1" + w,
                parameters=tuple(args), group_by=tuple(gcols)), path=self.db_path):
            key = tuple(row[i] for i in range(len(gcols))) if len(gcols) > 1 else row[0]
            total = sum((spend_event_nano_sum_to_decimal(row[base + i]) for i in range(len(allcols))), Decimal(0))
            rec = {"usd": format(total, 'f'), "n": row[-1]}
            for j, ic in enumerate(icols):
                token_total = row[base + len(allcols) + j]
                rec[ic] = None if token_total is None else int(token_total)
            out[key] = rec
        return out

    def distinct(self, col, where=None, since=None, filt=""):
        """Sorted DISTINCT non-empty values of `col` (e.g. the projects a conversation touched)."""
        if col not in self._cols:
            raise ValueError(f"unknown column {col!r}")
        w, args = self._where(since, None, where)
        if filt:
            w += " AND " + filt
        from spendguard.store.spend_search.ledger_read_contracts import LedgerReadRequest
        from spendguard.store.spend_search.ledger_read_accessors import resolve_read_ledger_rows as read_ledger_rows
        rows = read_ledger_rows(LedgerReadRequest(columns=(f"DISTINCT {col}",),
            where_sql="1=1" + w, parameters=tuple(args)), path=self.db_path)
        return sorted(r[0] for r in rows if r[0] not in (None, ""))

    def captured_spend_source_paths(self):
        """Sorted repo/cwd/venv paths represented by live, non-void ledger capture."""
        return sorted(set(self.distinct("repo", filt=self._LIVE_FILTER))
                      | set(self.distinct("cwd", filt=self._LIVE_FILTER))
                      | set(self.distinct("venv", filt=self._LIVE_FILTER)))

    def source_rows(self, source, cols=("id",), only_billed=None, intent_like=None, source_is_like=False):
        """Rows [(col, ...)] from a `source` (the money-of-record), for reconciliation/attribution that needs
        identity + a few fields — a GENERAL selector so callers never reach past the ledger with raw SQL. `cols`
        may name real columns or the virtual "month" (substr(occurred_at,1,7)). `source_is_like=True` treats
        `source` as a LIKE pattern (e.g. '%-overflow', '%-invoice') so a caller can sweep a FAMILY of lanes/
        providers in one query, not one hardcoded name. only_billed restricts to billed=1 (True) / billed=0
        (False); intent_like adds an intent LIKE filter. void/reversed rows excluded."""
        for c in cols:
            if c != "month" and c not in self._cols:
                raise ValueError(f"unknown column {c!r}")
        projections = tuple("substr(occurred_at,1,7) AS month" if c == "month" else c for c in cols)
        w, args = ("source LIKE ?" if source_is_like else "source=?"), [source]
        if intent_like is not None:
            w += " AND intent LIKE ?"; args.append(intent_like)
        if only_billed is not None:
            w += " AND COALESCE(billed,1)=?"; args.append(1 if only_billed else 0)
        from spendguard.store.spend_search.ledger_read_contracts import LedgerReadRequest
        from spendguard.store.spend_search.ledger_read_accessors import resolve_read_ledger_rows as read_ledger_rows
        return [row.values for row in read_ledger_rows(LedgerReadRequest(columns=projections,
            where_sql=f"{w} AND {self._NOT_VOID}", parameters=tuple(args)), path=self.db_path)]

    def min_day(self, where=None, filt=""):
        """Earliest accounting `day` present (the pre-ledger cutoff for the leak check)."""
        w, args = self._where(None, None, where)
        if filt:
            w += " AND " + filt
        from spendguard.store.spend_search.ledger_read_contracts import LedgerReadRequest
        from spendguard.store.spend_search.ledger_read_accessors import resolve_read_ledger_rows as read_ledger_rows
        r = read_ledger_rows(LedgerReadRequest(columns=("MIN(day) AS first_day",),
            where_sql="1=1" + w, parameters=tuple(args)), path=self.db_path)[0]
        return r[0] if r and r[0] else None

    def meta_dec(self, since=None, until=None, where=None, *, include_estimates=False):
        """EXACT total of spendguard's OWN (meta) spend — the is_meta rows, kept on their own cap line."""
        from .ledger_money_aggregation import LLM_USD_COLS
        cols = LLM_USD_COLS + ((API_PRICE_ESTIMATE_COLUMN,) if include_estimates else ())
        return self._bounded_category_total(cols, "COALESCE(is_meta,0)=1 AND " + self._NOT_VOID,
                             since=since, until=until, where=where)

    def count_events(self, where=None, filt="", since=None):
        """COUNT of spend_events rows matching `where`/`filt` (a facade-authored predicate) — e.g. the
        still-untagged rows the project-tag cascade needs to size its work. Named for the table it counts so it
        does not collide with callio.count (call_io rows) or content_tokens.count (tokens)."""
        w, args = self._where(since, None, where)
        if filt:
            w += " AND " + filt
        from spendguard.store.spend_search.ledger_read_contracts import LedgerReadRequest
        from spendguard.store.spend_search.ledger_read_accessors import resolve_read_ledger_count as read_ledger_count
        return read_ledger_count(LedgerReadRequest(where_sql="1=1" + w,
            parameters=tuple(args)), path=self.db_path)

    @serialize_spend_ledger_mutation
    def bulk_retag_project(self, new_project, filt="", args=(), where=None, actor="tag", reason=""):
        """Bulk-set project_primary → `new_project` on rows matching `where`/`filt` — the DETERMINISTIC re-tag
        pass (agentic attribution goes through attribute()). Records ONE audit summary row for the batch rather
        than one per row. Returns the number of rows changed."""
        w, wargs = self._where(None, None, where)
        if filt:
            w += " AND " + filt
        cur = self._conn.execute(f"UPDATE spend_events SET project_primary=? WHERE 1=1{w}", (new_project, *wargs, *args))
        n = cur.rowcount
        if n:
            self._audit("bulk", actor, "attribute", "project_primary", None, new_project, f"{reason} ({n} rows)")
        self._conn.commit()
        return n

    @serialize_spend_ledger_mutation
    def delete(self, where=None, filt="", actor="?", reason="", since=None):
        """HARD-DELETE matching UNLOCKED rows, auditing each — for the MIRROR/TRANSIENT rows that charges also
        DELETEd and rebuilt idempotently (reconciliation markers, true-down corrections, a remote box's backfill).
        Refuses if any match is locked (real metered spend is corrected by reversal, never deleted; the `locked`
        flag / a closed period is the canonical lock signal). Returns the count removed."""
        w, args = self._where(since, None, where)
        if filt:
            w += " AND " + filt
        rows = self._conn.execute(f"SELECT id, period, locked FROM spend_events WHERE 1=1{w}", args).fetchall()
        for rid, period, locked in rows:
            if locked or self._is_period_locked(period):
                raise LockedError(f"refusing to delete locked event {rid} (period {period}) — use reverse/adjust")
        for rid, period, locked in rows:
            self._conn.execute("DELETE FROM spend_events WHERE id=?", (rid,))
            self._audit(rid, actor, "delete", "(delete)", None, None, reason)
        if not self._defer:
            self._conn.commit()
        return len(rows)

    def sum_dec(self, since=None, until=None, where=None, include_meta=True, include_void=False, **filters):
        """EXACT Decimal grand total across ALL FIVE cost columns, as a string. This is the RECONCILIATION
        primitive — compare it against a source Σ or provider truth. `sum_usd` is the float convenience for
        DISPLAY; the float() there is precisely the precision loss reconciliation must never suffer, which
        is why the two are different methods and this one is the source of truth.

        `include_void=True` is the MIGRATION-CONSERVATION mode: it drops the void exclusion so the sum covers
        every dollar that landed in the table, including quarantined-impossible rows (mapped to status=void).
        The cutover proves 'every charge dollar arrived' with this; reporting keeps void out (the default)."""
        w, args = self._where(since, until, {**(where or {}), **filters})
        if not include_meta:
            w += " AND COALESCE(is_meta,0)=0"
        if not include_void:
            w += " AND COALESCE(status,'') NOT IN ('void')"
        from spendguard.store.spend_search.ledger_read_contracts import LedgerReadRequest
        from spendguard.store.spend_search.ledger_read_accessors import resolve_read_ledger_rows as read_ledger_rows
        r = read_ledger_rows(LedgerReadRequest(
            columns=tuple(f"SUM({SPEND_EVENT_NANO_COLUMNS[column]}) AS {column}" for column in USD_COLS),
            where_sql="1=1" + w, parameters=tuple(args)), path=self.db_path)[0]
        return format(sum((spend_event_nano_sum_to_decimal(x) for x in r.values), Decimal(0)), 'f')

    def sum_usd(self, since=None, until=None, where=None, include_meta=True, include_void=False, **filters):
        """Total USD for the filter, as a FLOAT — the display convenience. Exactness lives in `sum_dec`;
        this is the one lossy edge where money becomes a human-readable number. One implementation, wrapped."""
        return float(self.sum_dec(since=since, until=until, where=where, include_meta=include_meta,
                                  include_void=include_void, **filters))

    # ── integrity: the AUDIT LOG is hash-chained (not the live row) ──
    @own_spend_ledger_read_scope
    def verify_audit_chain(self, detail=False):
        """Recompute the spend_audit hash chain. (ok, first_bad_id|None), or the full report when detail=True.

        TWO DIFFERENT FAILURES, AND THEY MUST NOT READ THE SAME.
          unchained  a row with NO row_hash — something INSERTed straight into the table instead of going
                     through _audit. That is a bug in our own writer. Measured: 796 such rows, 697 written
                     by budget.reattribute_providers and 99 by quarantine_charge, both of which raw-INSERTed
                     an audit row while adding a forensic trail.
          tampered   a row whose hash is PRESENT and WRONG — the body was changed after it was written.
                     That is the event this table exists to catch.

        Reporting a bypassed writer as tampering cries wolf; reporting tampering as a bypassed writer is far
        worse. The hashes of unchained rows are NOT recomputed to make the chain look whole again: a
        tamper-evidence record that repairs itself is not evidence of anything."""
        prev, unchained, tampered = "", [], []
        for r in self._conn.execute("SELECT * FROM spend_audit ORDER BY id"):
            if not r["row_hash"]:
                unchained.append(r["id"])
                prev = ""                     # the next row legitimately restarts from empty
                continue
            body = json.dumps({k: r[k] for k in _AUDIT_FIELDS}, sort_keys=True, default=str)
            if hashlib.sha256((body + prev).encode()).hexdigest() != r["row_hash"]:
                tampered.append(r["id"])
            prev = r["row_hash"]
        if detail:
            return {"ok": not tampered, "tampered": tampered, "unchained": unchained,
                    "n_tampered": len(tampered), "n_unchained": len(unchained)}
        return (not tampered), (tampered[0] if tampered else None)


def orchestrate_spend_deadletter_catchup(paths, stage_replay, owner_lock_name, untouched_reason,
                                         max_step_rows):
    """Let one owner replay short steps, releasing the live spool between them."""
    import fcntl
    from .ledger_writer import spend_deadletter_side_paths, LEDGER_DEADLETTER_SIDE_COORD_SUFFIX
    from .ledger_writer import LEDGER_DEADLETTER_LOCK_SUFFIX, LEDGER_DEADLETTER_SIDE_SUFFIX
    from .ledger_writer import LEDGER_DEADLETTER_SIDE_SEQUENCE_WIDTH
    from .ledger_writer import run_ledger_write
    from spendguard.manage.admission import resolve_spend_event_retry_paths
    candidates = tuple(paths if paths is not None else resolve_spend_event_retry_paths())
    total = {"committed": 0, "retained": 0, "promoted": 0, "errors": [], "retained_reasons": {}}
    with config.single_instance_lock(owner_lock_name) as owns_replay:
        if not owns_replay:
            return {**total, "busy": True}
        final_steps = {}
        failed_lines = set()
        first_step_error = None
        for candidate in candidates:
            while not handoff_spend_deadletter_backlog(candidate, LEDGER_DEADLETTER_SIDE_COORD_SUFFIX,
                                                       LEDGER_DEADLETTER_LOCK_SUFFIX, LEDGER_DEADLETTER_SIDE_SUFFIX,
                                                       LEDGER_DEADLETTER_SIDE_SEQUENCE_WIDTH, max_step_rows):
                from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope
                if resolve_current_ledger_request_scope() is not None:
                    break
                time.sleep(float(config._cfg_get(
                    "ledger", "deadletter_live_lock_wait_s", config.LEDGER_DEADLETTER_LIVE_LOCK_WAIT_S)))
            completed_side_paths = set()
            while True:
                pending_side_paths = [path for path in spend_deadletter_side_paths(candidate)
                                      if path not in completed_side_paths]
                if not pending_side_paths and completed_side_paths:
                    break
                current = candidate if not completed_side_paths else pending_side_paths[0]
                try:
                    with contextlib.ExitStack() as spool_locks:
                        step = run_ledger_write(
                            lambda replay_path=current: stage_replay([replay_path], spool_locks, failed_lines))
                except Exception as step_error:
                    if first_step_error is None:
                        first_step_error = step_error
                    break
                total["committed"] += step["committed"]
                total["promoted"] += step["promoted"]
                total["errors"].extend(step["errors"])
                # Rows an earlier step moved to review are gone from the list, so the last
                # step cannot count them; rows still waiting are counted by the last step only.
                for reason, count in final_steps.get(current, {}).get("reviewed_reasons", {}).items():
                    total["retained"] += count
                    total["retained_reasons"][reason] = total["retained_reasons"].get(reason, 0) + count
                final_steps[current] = step
                if step.get("superseded"):
                    total["superseded"] = total.get("superseded", 0) + step["superseded"]
                if step["retained_reasons"].get(untouched_reason):
                    time.sleep(float(config._cfg_get(
                        "ledger", "deadletter_live_lock_wait_s", config.LEDGER_DEADLETTER_LIVE_LOCK_WAIT_S)))
                    continue
                if current == candidate:
                    completed_side_paths.add(candidate)
                else:
                    completed_side_paths.add(current)
                    with open(str(candidate) + LEDGER_DEADLETTER_SIDE_COORD_SUFFIX, "a") as coordinator:
                        fcntl.flock(coordinator.fileno(), fcntl.LOCK_EX)
                        try:
                            if current.exists() and not current.stat().st_size:
                                cleanup_finished_spend_deadletter_side(current)
                        finally:
                            fcntl.flock(coordinator.fileno(), fcntl.LOCK_UN)
        total["retained"] += sum(step["retained"] for step in final_steps.values())
        for step in final_steps.values():
            for reason, count in step["retained_reasons"].items():
                total["retained_reasons"][reason] = total["retained_reasons"].get(reason, 0) + count
        if first_step_error is not None:
            raise first_step_error
    return total


def cleanup_finished_spend_deadletter_side(side_path):
    """Retire a folded side and its old journal under the sole replay owner."""
    from .ledger_writer import LEDGER_DEADLETTER_LOCK_SUFFIX
    from pathlib import Path
    from spendguard.store.configuration import publish_verified_gzip_segment, sync_published_directory
    side_path = Path(side_path)
    legacy_outcome = side_path.with_name(side_path.name + LEDGER_DEADLETTER_OUTCOME_SUFFIX)
    for legacy in (legacy_outcome, legacy_outcome.with_name(
            legacy_outcome.name + LEDGER_DEADLETTER_OUTCOME_PENDING_SUFFIX)):
        if legacy.exists():
            with legacy.open("rb") as source:
                digest = hashlib.file_digest(source, "sha256").hexdigest()
            main_outcome = spend_deadletter_outcome_path(side_path)
            archive = main_outcome.with_name(main_outcome.name + "." + digest + LEDGER_DEADLETTER_OUTCOME_ARCHIVE_SUFFIX)
            publish_verified_gzip_segment(archive, source=legacy)
            legacy.unlink()
    # Only the replay owner locks a side path. The coordinator remains stable,
    # so a live writer can never enter this retired side after its lock vanishes.
    for suffix in (LEDGER_DEADLETTER_LOCK_SUFFIX, LEDGER_DEADLETTER_OUTCOME_SUFFIX + LEDGER_DEADLETTER_LOCK_SUFFIX):
        side_path.with_name(side_path.name + suffix).unlink(missing_ok=True)
    side_path.unlink()
    sync_published_directory(side_path.parent)


def handoff_spend_deadletter_backlog(candidate, coordinator_suffix, main_lock_suffix, side_suffix,
                                     sequence_width, max_step_rows):
    """Move the old main queue into the first recoverable sidecar in one short lock hold."""
    import fcntl
    import uuid
    from pathlib import Path
    from spendguard.store.configuration import sync_published_directory
    from .ledger_writer import spend_deadletter_side_paths
    source = Path(candidate)
    source.parent.mkdir(parents=True, exist_ok=True)
    with open(str(source) + coordinator_suffix, "a") as coordinator:
        fcntl.flock(coordinator.fileno(), fcntl.LOCK_EX)
        try:
            with open(str(source) + main_lock_suffix, "a") as main_lock:
                try:
                    fcntl.flock(main_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                try:
                    if not source.exists() or not source.stat().st_size:
                        return True
                    with source.open("rb") as backlog:
                        if sum(1 for _ in itertools.islice(backlog, max_step_rows + 1)) <= max_step_rows:
                            return True
                    handoff = source.with_name(source.name + side_suffix +
                                               f"{config.LEDGER_DEADLETTER_HANDOFF_SEQUENCE:0{sequence_width}d}-{uuid.uuid4().hex}")
                    existing_sides = spend_deadletter_side_paths(source)
                    if existing_sides and handoff.name >= existing_sides[0].name:
                        raise RuntimeError("catch-up handoff must precede all existing sidecars")
                    os.replace(source, handoff)
                    source.touch()
                    sync_published_directory(source.parent)
                    return True
                finally:
                    fcntl.flock(main_lock.fileno(), fcntl.LOCK_UN)
        finally:
            fcntl.flock(coordinator.fileno(), fcntl.LOCK_UN)



def scan_last_spooled_lease_intents(retry_path, spool_lines, decode_line, conversation_of, read_lines):
    """Find the final intent per conversation across this spool and later side files."""
    from .ledger_writer import spend_deadletter_side_paths, LEDGER_DEADLETTER_SIDE_SUFFIX
    last_lease_index = {}
    for index, candidate_line in enumerate(spool_lines):
        candidate_payload, decode_error = decode_line(candidate_line)
        if decode_error is None:
            conversation = conversation_of(candidate_payload)
            if conversation is not None:
                last_lease_index[conversation] = index
    source_name = retry_path.name.rsplit(LEDGER_DEADLETTER_SIDE_SUFFIX, 1)[0]
    source_path = retry_path.with_name(source_name)
    side_candidates = spend_deadletter_side_paths(source_path)
    later_paths = side_candidates if retry_path == source_path else [
        side for side in side_candidates if side.name > retry_path.name]
    later_side_conversations = set()
    for later_path in later_paths:
        for later_line in read_lines(later_path):
            later_payload, decode_error = decode_line(later_line)
            if decode_error is None:
                conversation = conversation_of(later_payload)
                if conversation is not None:
                    later_side_conversations.add(conversation)
    return last_lease_index, later_side_conversations



def apply_batched_spooled_leases(lease_rows, rollback_lines, retained, recovered_events,
                                 retention_reasons, report):
    """Apply independent lease intents in one transaction, isolating failed rows."""
    if not lease_rows:
        return
    from spendguard.manage import token_operations
    try:
        if len(lease_rows) == 1:
            token_operations.apply_codex_session_lease_event(lease_rows[0][2]["codex_session_lease"])
            failures = [None]
        else:
            failures = token_operations.apply_codex_session_lease_event(
                batch_events=[payload["codex_session_lease"] for _, _, payload in lease_rows])
    except (Exception, config.LedgerConnectionLimitError) as batch_error:
        failures = [batch_error] * len(lease_rows)
    for (number, original_line, lease_payload), lease_error in zip(lease_rows, failures):
        if lease_error is None:
            recovered_events.append(lease_payload)
            report["committed"] += 1
            continue
        report["errors"].append(repr(lease_error))
        retention_reasons.append(repr(lease_error))
        lease_payload["retry_attempts"] = int(lease_payload.get("retry_attempts", 0)) + 1
        lease_payload["retry_error"] = repr(lease_error)
        rollback_lines[number] = json.dumps(lease_payload) + "\n"
        retained.append((number, rollback_lines[number]))


LEDGER_DEADLETTER_OUTCOME_SUFFIX = ".outcomes.jsonl"

LEDGER_DEADLETTER_OUTCOME_PENDING_SUFFIX = ".pending"

LEDGER_DEADLETTER_OUTCOME_ARCHIVE_SUFFIX = ".gz"

LEDGER_DEADLETTER_REVIEW_SUFFIX = ".review.jsonl"

LEDGER_DEADLETTER_OWNER_LOCK_NAME = "spend_deadletter_replay_owner"

LEDGER_DEADLETTER_RETRY_LIMIT = config.LEDGER_DEADLETTER_RETRY_LIMIT

def spend_deadletter_retry_limit():
    """Read the validated retry budget shared by replay and review health."""
    retry_limit = int(config._cfg_get("ledger", "deadletter_retry_limit", LEDGER_DEADLETTER_RETRY_LIMIT))
    if retry_limit <= 0:
        raise ValueError("ledger.deadletter_retry_limit must be positive")
    return retry_limit

def decode_spend_deadletter_spool_line(line):
    """Decode a complete spool line or name why it needs review."""
    try:
        line.encode("utf-8")
    except UnicodeEncodeError:
        return None, "spool line is not valid UTF-8"
    try:
        return json.loads(line), None
    except json.JSONDecodeError:
        return None, "invalid JSON spool line"

def spend_deadletter_base_path(retry_path):
    """Resolve a published sidecar to its one durable list."""
    import uuid
    from .ledger_writer import LEDGER_DEADLETTER_SIDE_SUFFIX, LEDGER_DEADLETTER_SIDE_SEQUENCE_WIDTH
    retry_path = Path(retry_path)
    base, separator, side_id = retry_path.name.rpartition(LEDGER_DEADLETTER_SIDE_SUFFIX)
    sequence, hyphen, identifier = side_id.partition("-")
    if separator and hyphen and len(sequence) == LEDGER_DEADLETTER_SIDE_SEQUENCE_WIDTH and sequence.isdecimal():
        try:
            if uuid.UUID(hex=identifier).hex == identifier:
                return retry_path.with_name(base)
        except ValueError:
            pass
    return retry_path

def spend_deadletter_review_path(retry_path):
    """Name the human review file beside the durable list."""
    source = spend_deadletter_base_path(retry_path)
    return source.with_name(source.name + LEDGER_DEADLETTER_REVIEW_SUFFIX)

def spend_deadletter_review_source_id(retry_path, source_stat, number, line):
    """Identify one source occurrence across a crash before queue shrink."""
    identity = (str(retry_path), source_stat.st_dev, source_stat.st_ino,
                getattr(source_stat, "st_birthtime", None), number, line)
    return hashlib.sha256(repr(identity).encode(
        "utf-8", errors="surrogateescape")).hexdigest()

def append_reviewed_spend_deadletter_rows(retry_path, reviewed_rows):
    """Persist uniquely identified review evidence before its queue is shrunk."""
    review_path = spend_deadletter_review_path(retry_path)
    existing = set()
    if review_path.exists():
        with review_path.open("r+b") as reviewed:
            complete_end = 0
            while line := reviewed.readline():
                if not line.endswith(b"\n"):
                    break
                complete_end = reviewed.tell()
                try:
                    existing.add(json.loads(line)["source_id"])
                except (ValueError, UnicodeError, KeyError, TypeError):
                    continue
            if reviewed.tell() != complete_end:
                reviewed.truncate(complete_end)
                reviewed.flush()
                os.fsync(reviewed.fileno())
    with review_path.open("ab") as reviewed:
        for record in reviewed_rows:
            if record["source_id"] not in existing:
                reviewed.write((json.dumps(record, ensure_ascii=True) + "\n").encode("ascii"))
                existing.add(record["source_id"])
        reviewed.flush()
        os.fsync(reviewed.fileno())
    from spendguard.store.configuration import sync_published_directory
    sync_published_directory(review_path.parent)

def partition_spend_deadletter_review_rows(retry_path, retained, retry_limit):
    """Separate terminal evidence from replayable rows before queue replacement."""
    source_stat = retry_path.stat()
    reviewed = []
    replayable = []
    for number, line in retained:
        payload, reason = decode_spend_deadletter_spool_line(line)
        if reason is None:
            reason = spend_deadletter_retention_reason(payload, retry_limit)
        if reason is None:
            replayable.append((number, line))
            continue
        recorded = payload.get("spooled_at") if isinstance(payload, dict) else None
        reviewed.append({
            "source_id": spend_deadletter_review_source_id(retry_path, source_stat, number, line),
            "row": line, "reason": reason,
            "recorded_at": recorded if isinstance(recorded, (int, float)) else source_stat.st_mtime,
            "age_is_lower_bound": not isinstance(recorded, (int, float)),
        })
    return reviewed, replayable

def spend_deadletter_outcome_path(retry_path):
    """Name the live outcome journal beside its spool."""
    source = spend_deadletter_base_path(retry_path)
    return source.with_name(source.name + LEDGER_DEADLETTER_OUTCOME_SUFFIX)

def spend_deadletter_review_timestamp_from_line(line, fallback, retry_limit):
    """Describe an unappliable source row using the replay classifier."""
    payload, reason = decode_spend_deadletter_spool_line(line)
    if reason is None:
        reason = spend_deadletter_retention_reason(payload, retry_limit)
    if reason is None:
        return None
    recorded = payload.get("spooled_at") if isinstance(payload, dict) else None
    return ((recorded, False, reason) if isinstance(recorded, (int, float))
            else (fallback, True, reason))

def iter_spend_deadletter_review_timestamps(retry_path):
    """Yield age and reason for review rows in old queues and the review file."""
    retry_path = Path(retry_path)
    from .ledger_writer import spend_deadletter_side_paths
    retry_limit = spend_deadletter_retry_limit()
    for source in (retry_path, *spend_deadletter_side_paths(retry_path)):
        try:
            source_stat = source.stat()
            fallback = source_stat.st_mtime
            with source.open(encoding="utf-8", errors="surrogateescape") as spool:
                for number, line in enumerate(spool):
                    timestamp = spend_deadletter_review_timestamp_from_line(line, fallback, retry_limit)
                    if timestamp is not None:
                        yield (*timestamp, spend_deadletter_review_source_id(source, source_stat, number, line))
        except FileNotFoundError:
            continue
    review = spend_deadletter_review_path(retry_path)
    try:
        fallback = review.stat().st_mtime
        with review.open(encoding="utf-8", errors="surrogateescape") as reviewed:
            for line in reviewed:
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeError):
                    yield fallback, True, "invalid review file record", None
                    continue
                recorded = record.get("recorded_at")
                reason = record.get("reason", "review reason missing")
                yield ((recorded, bool(record.get("age_is_lower_bound")), reason, record.get("source_id"))
                       if isinstance(recorded, (int, float)) else (fallback, True, reason, record.get("source_id")))
    except FileNotFoundError:
        pass

def spend_deadletter_review_health(retry_paths):
    """Count known human-review row classes without changing retry evidence."""
    # The oldest age is computed from all diagnostic rows across all tiers.
    # A missing timestamp is reported as an estimate, not silently asserted.
    now = time.time()
    count = 0
    oldest = None
    estimated = False
    reasons = {}
    seen = set()
    for retry_path in retry_paths:
        for recorded, lower_bound, reason, source_id in iter_spend_deadletter_review_timestamps(retry_path):
            if source_id is not None and source_id in seen:
                continue
            if source_id is not None:
                seen.add(source_id)
            count += 1
            estimated |= lower_bound
            oldest = recorded if oldest is None else min(oldest, recorded)
            reasons[reason] = reasons.get(reason, 0) + 1
    return {"count": count, "oldest_age_s": max(0.0, now - oldest) if oldest is not None else 0.0,
            "age_is_lower_bound": estimated, "reasons": reasons}

def spend_deadletter_retention_reason(payload, retry_limit):
    """Name rows this reader will not replay; None means the row is replayable."""
    from .ledger_deadletter_row_shapes import spend_deadletter_row_shape_reason

    shape_reason = spend_deadletter_row_shape_reason(payload)
    if shape_reason:
        return shape_reason
    try:
        attempts = int(payload.get("retry_attempts", 0))
    except (TypeError, ValueError, OverflowError):
        return "invalid retry_attempts in spool row"
    if attempts >= retry_limit:
        return "retry limit exhausted; evidence retained"
    return None
