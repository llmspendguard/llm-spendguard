"""Snapshot-owned, disposable closed-day aggregate memoization.

The heap remains authoritative. Transactional day markers invalidate closed-day
memos precisely; periodic snapshot audits retain defense against silent drift.
"""
import datetime
import hashlib
import json
import logging
import sqlite3

import threading
import time
from contextlib import closing
from types import SimpleNamespace
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from spendguard.store.spend_search import (LedgerReadTimeout, bind_ledger_time_bound, ledger_serialized_write_scope,
                                          normalize_ledger_time_bound)
from .ledger_rollup_capture import ROLLUP_STATE_TABLE, advance_closed_day_change_counter

SPEND_DAILY_ROLLUP_TABLE = "spend_daily_rollup"
ROLLUP_DAY_FINGERPRINT_TABLE = "rollup_day_fingerprint"
ROLLUP_DIRTY_DAY_TABLE = "rollup_dirty_day"
ROLLUP_TRIGGER_SCHEMA_TABLE = "rollup_trigger_schema"
ROLLUP_TRIGGER_SCHEMA_REVISION = 4
_ROLLUP_AUDIT_ATTEMPTS = {}
_ROLLUP_AUDIT_THREADS = set()
_ROLLUP_AUDIT_CONTEXTS = {}
_ROLLUP_AUDIT_UNTRUSTED = set()
DAILY_ROLLUP_DIMENSIONS = ("is_meta", "reconciled", "status", "cost_basis", "currency")
_DAILY_ROLLUP_LOCK = threading.RLock()
_DAILY_ROLLUP_LOG = logging.getLogger(__name__)


def initialize_spend_daily_rollup(connection, nano_columns):
    """Add disposable aggregate tables without changing event schema or rows."""
    required_tables = (SPEND_DAILY_ROLLUP_TABLE, ROLLUP_DAY_FINGERPRINT_TABLE,
                       ROLLUP_DIRTY_DAY_TABLE, ROLLUP_STATE_TABLE)
    missing_memo = any(connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is None
        for table in required_tables)
    measures = ",".join(f"{column} TEXT" for column in nano_columns.values())
    dimensions = ",".join(f"{column}" for column in DAILY_ROLLUP_DIMENSIONS)
    connection.execute(f"CREATE TABLE IF NOT EXISTS {SPEND_DAILY_ROLLUP_TABLE} ("
                       f"day TEXT NOT NULL, grain_key TEXT NOT NULL, {dimensions}, {measures}, "
                       "event_count INTEGER NOT NULL, max_event_rowid INTEGER NOT NULL, "
                       "PRIMARY KEY(day,grain_key))")
    missing_memo = _extend_daily_rollup_measures(connection, nano_columns) or missing_memo
    connection.execute(f"CREATE TABLE IF NOT EXISTS {ROLLUP_DAY_FINGERPRINT_TABLE} ("
                       "day TEXT PRIMARY KEY, fingerprint TEXT NOT NULL)")

    connection.execute(f"CREATE TABLE IF NOT EXISTS {ROLLUP_DIRTY_DAY_TABLE} ("
                       "day TEXT PRIMARY KEY, revision INTEGER NOT NULL)")
    connection.execute(f"CREATE TABLE IF NOT EXISTS {ROLLUP_STATE_TABLE} ("
                       "singleton INTEGER PRIMARY KEY, open_day TEXT, timezone TEXT, publishing INTEGER NOT NULL)")
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({ROLLUP_STATE_TABLE})")}
    if "closed_day_change_counter" not in columns:
        connection.execute(f"ALTER TABLE {ROLLUP_STATE_TABLE} ADD COLUMN "
                           "closed_day_change_counter INTEGER NOT NULL DEFAULT 0")
    connection.execute(f"INSERT OR IGNORE INTO {ROLLUP_STATE_TABLE} "
                       "(singleton,open_day,timezone,publishing) VALUES (1,NULL,NULL,0)")
    if missing_memo:
        connection.execute(f"UPDATE {ROLLUP_STATE_TABLE} SET open_day=NULL,timezone=NULL WHERE singleton=1")


def _extend_daily_rollup_measures(connection, nano_columns):
    """Invalidate the disposable projection when an additive money axis arrives."""
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({SPEND_DAILY_ROLLUP_TABLE})")}
    missing = set(nano_columns.values()) - columns
    for column in missing:
        connection.execute(f"ALTER TABLE {SPEND_DAILY_ROLLUP_TABLE} ADD COLUMN {column} TEXT")
    return bool(missing)


def read_closed_day_change_counter(connection):
    """Read the generation, distinguishing a calls-only database from an unready ledger."""
    state_exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                      (ROLLUP_STATE_TABLE,)).fetchone()
    if not state_exists and not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='spend_events'").fetchone():
        return 0  # Same initial generation assigned when the empty ledger is initialized.
    row = connection.execute(f"SELECT closed_day_change_counter FROM {ROLLUP_STATE_TABLE} WHERE singleton=1").fetchone()
    if row is None:
        raise sqlite3.DatabaseError("closed-day rollup state is not initialized")
    return row[0]


def _declared_rollup_dirty_trigger_statements():
    """Return the complete current trigger set, keyed by its schema name."""
    statements = {}
    managed_tables = ("spend_events", SPEND_DAILY_ROLLUP_TABLE, ROLLUP_DAY_FINGERPRINT_TABLE,
                      ROLLUP_DIRTY_DAY_TABLE)
    for action in ("INSERT", "UPDATE"):
        trigger = f"rollup_dirty_counter_{action.lower()}"
        statements[trigger] = (f"CREATE TRIGGER {trigger} AFTER {action} ON {ROLLUP_DIRTY_DAY_TABLE} "
                               "WHEN NEW.day < date('now') BEGIN "
                               f"UPDATE {ROLLUP_STATE_TABLE} SET closed_day_change_counter="
                               "closed_day_change_counter+1 WHERE singleton=1; END")
    for action, references in (("INSERT", ("NEW",)), ("UPDATE", ("OLD", "NEW")), ("DELETE", ("OLD",))):
        trigger = f"rollup_dirty_event_{action.lower()}"
        body = " ".join(
            f"INSERT INTO {ROLLUP_DIRTY_DAY_TABLE}(day,revision) "
            f"SELECT {reference}.day,1 WHERE {reference}.day < "
            f"(SELECT open_day FROM {ROLLUP_STATE_TABLE} WHERE singleton=1) "
            "ON CONFLICT(day) DO UPDATE SET revision=revision+1; "
            f"UPDATE {ROLLUP_STATE_TABLE} SET closed_day_change_counter=closed_day_change_counter+1 "
            f"WHERE singleton=1 AND {reference}.day < date('now');" for reference in references)
        statements[trigger] = f"CREATE TRIGGER {trigger} AFTER {action} ON {managed_tables[0]} BEGIN {body} END"
    for table, label in ((managed_tables[1], "cache"), (managed_tables[2], "fingerprint")):
        for action, references in (("UPDATE", ("OLD", "NEW")), ("DELETE", ("OLD",)), ("INSERT", ("NEW",))):
            trigger = f"rollup_dirty_{label}_{action.lower()}"
            body = " ".join(
                f"INSERT INTO {ROLLUP_DIRTY_DAY_TABLE}(day,revision) VALUES ({reference}.day,1) "
                "ON CONFLICT(day) DO UPDATE SET revision=revision+1;" for reference in references)
            statements[trigger] = (f"CREATE TRIGGER {trigger} AFTER {action} ON {table} "
                                   f"WHEN (SELECT publishing FROM {ROLLUP_STATE_TABLE} WHERE singleton=1)=0 "
                                   f"BEGIN {body} END")
    return managed_tables, statements


def converge_rollup_dirty_trigger_schema(connection):
    """Replace stale managed-table triggers once per declared schema revision."""
    connection.execute(f"CREATE TABLE IF NOT EXISTS {ROLLUP_TRIGGER_SCHEMA_TABLE} ("
                       "singleton INTEGER PRIMARY KEY, revision INTEGER NOT NULL)")
    current = connection.execute(
        f"SELECT revision FROM {ROLLUP_TRIGGER_SCHEMA_TABLE} WHERE singleton=1").fetchone()
    if current is not None and current[0] == ROLLUP_TRIGGER_SCHEMA_REVISION:
        return False
    managed_tables, statements = _declared_rollup_dirty_trigger_statements()
    placeholders = ",".join("?" for _ in managed_tables)
    stale_names = tuple(row[0] for row in connection.execute(
        f"SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name IN ({placeholders}) "
        "AND name NOT LIKE 'push_rollup_event_%' AND name NOT LIKE 'receipt_est_rollup_event_%' "
        "AND name NOT LIKE 'project_spend_rollup_event_%' AND name NOT LIKE 'project_est_rollup_event_%' "
        "AND name NOT LIKE 'receipt_settlement_event_%'",
        managed_tables))
    for trigger in stale_names:
        connection.execute(f'DROP TRIGGER IF EXISTS "{trigger.replace(chr(34), chr(34) * 2)}"')
    for statement in statements.values():
        connection.execute(statement)
    connection.execute(
        f"INSERT INTO {ROLLUP_TRIGGER_SCHEMA_TABLE}(singleton,revision) VALUES (1,?) "
        "ON CONFLICT(singleton) DO UPDATE SET revision=excluded.revision",
        (ROLLUP_TRIGGER_SCHEMA_REVISION,))
    return True


def initialize_rollup_dirty_triggers(connection):
    """Dirty only memoized closed days for every writer, including raw SQL.

    The persisted open-day frontier is sufficient even after midnight: days on
    or beyond it were never trusted and rollover recomputes them from the heap.
    """
    converge_rollup_dirty_trigger_schema(connection)


def mark_rollup_day_dirty(connection, day, open_day):
    """Bounded marker primitive for ingestion owners outside SQL triggers."""
    if day is not None and day < open_day:
        connection.execute(f"INSERT INTO {ROLLUP_DIRTY_DAY_TABLE}(day,revision) VALUES (?,1) "
                           "ON CONFLICT(day) DO UPDATE SET revision=revision+1", (day,))


def spend_daily_rollup_digest(rows):
    """Fingerprint complete grouped dimensions, count, max rowid and exact measures."""
    return hashlib.sha256(json.dumps(sorted(rows, key=repr), separators=(",", ":"),
                                    ensure_ascii=True).encode()).hexdigest()


def reporting_rollup_open_day(timezone_name):
    """Use the same reporting-zone setting as ledger accounting-day derivation."""
    return datetime.datetime.now(datetime.timezone.utc).astimezone(ZoneInfo(timezone_name)).date().isoformat()



def recompute_rollup_day(ledger, day):
    """Compute one complete exact closed-day fingerprint unit on its snapshot."""
    money = ledger._daily_rollup_money_columns
    projections = ",".join(f"dec_sum({ledger._daily_rollup_nano_expression(column)})" for column in money)
    dimensions = ",".join(DAILY_ROLLUP_DIMENSIONS)
    return [tuple(row) for row in ledger._conn.execute(
        f"SELECT day,{dimensions},{projections},COUNT(*),MAX(rowid) FROM spend_events "
        f"WHERE day=? GROUP BY day,{dimensions}",
        (bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "=", precision="day_label")),))]


def _publish_spend_daily_memo(ledger, generation, grouped_rows, *, dirty_revisions=None,
                              completed_boundary=None):
    """Publish the snapshot through the admitted writer before returning."""
    observer = ledger._budget_projection_generation_observer
    if observer() != generation:
        return
    settings = ledger._daily_rollup_settings
    watch = settings.open_ledger_connection(
        Path(ledger.db_path).resolve().as_uri() + "?mode=ro", uri=True, tune=False,
        timeout=settings.SPEND_DAILY_ROLLUP_WRITE_TIMEOUT_S)
    try:
        version = watch.execute("PRAGMA data_version").fetchone()[0]
        if observer() != generation:
            watch.close()
            return
    except BaseException:
        watch.close()
        raise
    _apply_spend_daily_memo(ledger, grouped_rows, dirty_revisions or {}, completed_boundary, watch, version)


def _apply_spend_daily_memo(ledger, grouped_rows, revisions, completed_boundary, watch, version,
                                       *, deadline=None, retry=True):
    """Publish only while the dedicated observer still sees the original snapshot."""
    from .ledger_writer_accessors import resolve_active_ledger_writer_connection, run_wired_ledger_write
    money = ledger._daily_rollup_money_columns
    path = ledger.db_path
    watch_lock = threading.Lock()
    watch_closed = False

    def apply_daily_memo_on_writer():
        connection = resolve_active_ledger_writer_connection(path)
        connection.execute("BEGIN IMMEDIATE")
        with watch_lock:
            if watch_closed or watch.execute("PRAGMA data_version").fetchone()[0] != version:
                return False
        initialize_spend_daily_rollup(connection, money)
        connection.execute(f"UPDATE {ROLLUP_STATE_TABLE} SET publishing=1 WHERE singleton=1")
        columns = ("day", "grain_key", *DAILY_ROLLUP_DIMENSIONS,
                   *money.values(), "event_count", "max_event_rowid")
        days = {row[0] for row in grouped_rows} | set(revisions)
        for day in days:
            day_bound = bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "=", precision="day_label"))
            revision = revisions.get(day)
            if revision is not None:
                current = connection.execute(f"SELECT revision FROM {ROLLUP_DIRTY_DAY_TABLE} WHERE day=?",
                                             (day_bound,)).fetchone()
                if current is None or current[0] != revision:
                    continue
            day_rows = [row for row in grouped_rows if row[0] == day]
            connection.execute(f"DELETE FROM {SPEND_DAILY_ROLLUP_TABLE} WHERE day=?", (day_bound,))
            for row in day_rows:
                grain_key = json.dumps(row[1:1 + len(DAILY_ROLLUP_DIMENSIONS)], separators=(",", ":"))
                connection.execute(f"INSERT INTO {SPEND_DAILY_ROLLUP_TABLE} ({','.join(columns)}) "
                                   f"VALUES ({','.join('?' for _ in columns)})", (day, grain_key, *row[1:]))
            connection.execute(f"INSERT OR REPLACE INTO {ROLLUP_DAY_FINGERPRINT_TABLE} VALUES (?,?)",
                               (day, spend_daily_rollup_digest(day_rows)))
            advance_closed_day_change_counter(connection)
            if revision is not None:
                connection.execute(f"DELETE FROM {ROLLUP_DIRTY_DAY_TABLE} WHERE day=? AND revision=?",
                                   (day_bound, revision))
        if completed_boundary is not None:
            connection.execute(f"UPDATE {ROLLUP_STATE_TABLE} SET open_day=?,timezone=? WHERE singleton=1",
                               completed_boundary)
        connection.execute(f"UPDATE {ROLLUP_STATE_TABLE} SET publishing=0 WHERE singleton=1")
        return True

    with ledger_serialized_write_scope(deadline_at=deadline) as scope:
        try:
            published = run_wired_ledger_write(apply_daily_memo_on_writer, path, deadline_at=scope.deadline_at)
        finally:
            with watch_lock:
                watch_closed = True
                watch.close()
        if not published and retry and time.monotonic() < scope.deadline_at:
            _retry_stale_daily_memo(ledger, revisions, completed_boundary, scope.deadline_at)


def _retry_stale_daily_memo(ledger, revisions, completed_boundary, deadline):
    """Recompute stale work on a fresh bounded snapshot before attempting publication."""
    path = str(Path(ledger.db_path).resolve())
    context = _ROLLUP_AUDIT_CONTEXTS[path]
    settings = ledger._daily_rollup_settings
    watch = settings.open_ledger_connection(Path(path).as_uri() + "?mode=ro", uri=True, tune=False,
                                            timeout=settings.SPEND_DAILY_ROLLUP_WRITE_TIMEOUT_S)
    handed_off = False
    try:
        version = watch.execute("PRAGMA data_version").fetchone()[0]
        with context._daily_rollup_snapshot_connection(path, time_budget=deadline - time.monotonic()) as connection:
            connection.execute("BEGIN")
            boundary = reporting_rollup_open_day(settings.spend_daily_rollup_reporting_timezone())
            bound = bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "open_day", "<"))
            current = dict(connection.execute(
                f"SELECT day,revision FROM {ROLLUP_DIRTY_DAY_TABLE} WHERE day < ?", (bound,)))
            days = set(revisions) | set(current)
            if completed_boundary is not None:
                days.update(row[0] for row in connection.execute(
                    "SELECT day FROM spend_events WHERE day<? UNION "
                    f"SELECT day FROM {SPEND_DAILY_ROLLUP_TABLE} WHERE day<? UNION "
                    f"SELECT day FROM {ROLLUP_DAY_FINGERPRINT_TABLE} WHERE day<?", (bound, bound, bound)))
            snapshot = SimpleNamespace(**vars(context))
            snapshot._conn = connection
            snapshot._budget_projection_snapshot = True
            rows = [row for day in sorted(days) for row in recompute_rollup_day(snapshot, day)]
            refreshed = {day: current.get(day) for day in days}
            boundary_value = (boundary, settings.spend_daily_rollup_reporting_timezone()) if completed_boundary else None
        handed_off = True
        _apply_spend_daily_memo(ledger, rows, refreshed, boundary_value, watch, version,
                                           deadline=deadline, retry=False)
    finally:
        if not handed_off:
            watch.close()


def read_daily_rollup_category(ledger, cols, filt, since=None, until=None, where=None):
    """Trust unchanged closed days; recompute only transactionally dirty days."""
    settings = ledger._daily_rollup_settings
    from .ledger_receipt_est_rollup import receipt_rollups_are_required, ReceiptRollupNotReady
    if receipt_rollups_are_required() and (where or {}).get("project_primary") is not None:
        from .ledger_project_spend_rollup import (PROJECT_SPEND_ROLLUP_TABLE, PROJECT_SPEND_DIMENSIONS,
                                                 require_project_spend_coverage)
        if set(where or {}) - set(PROJECT_SPEND_DIMENSIONS):
            raise ReceiptRollupNotReady("project spend rollup cannot cover the requested scope")
        open_day = reporting_rollup_open_day(settings.spend_daily_rollup_reporting_timezone())
        require_project_spend_coverage(ledger._conn, open_day, since, until)
        return _read_verified_daily_category(ledger, cols, filt, since, until, where, None, open_day,
                                             rollup_table=PROJECT_SPEND_ROLLUP_TABLE, strict=True)
    if str(Path(ledger.db_path).resolve()) in _ROLLUP_AUDIT_UNTRUSTED:
        return None
    if (not getattr(ledger, "_budget_projection_snapshot", False)
            or set(where or {}) - set(DAILY_ROLLUP_DIMENSIONS)):
        return None
    open_day = reporting_rollup_open_day(settings.spend_daily_rollup_reporting_timezone())
    open_day_bound = bind_ledger_time_bound(normalize_ledger_time_bound(open_day, "open_day", "<"))
    boundary = (open_day, settings.spend_daily_rollup_reporting_timezone())
    generation = getattr(ledger, "_daily_rollup_snapshot_generation", None)
    observer = ledger._budget_projection_generation_observer
    if generation is None or observer() != generation:
        return None
    ledger._conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
    if observer() != generation:
        return None
    try:
        state = ledger._conn.execute(
            f"SELECT open_day,timezone FROM {ROLLUP_STATE_TABLE} WHERE singleton=1").fetchone()
        revisions = dict(ledger._conn.execute(
            f"SELECT day,revision FROM {ROLLUP_DIRTY_DAY_TABLE} WHERE day < ?", (open_day_bound,)))
        cold = state is None or tuple(state) != boundary
        if cold:
            # Bootstrap, a reporting-zone change, and rollover close new days.
            # No mutation generation can select this full population branch.
            if state is not None and state[0] is not None and state[1] == boundary[1]:
                new_days = [row[0] for row in ledger._conn.execute(
                    "SELECT DISTINCT day FROM spend_events WHERE day>=? AND day<?",
                    (bind_ledger_time_bound(normalize_ledger_time_bound(state[0], "frontier", ">=", precision="day_label")), open_day_bound))]
            else:
                # A partial memo loss can retain aggregate-only days whose
                # heap rows were deleted while no valid frontier existed.
                # Inventory every retained memo day so rebuilding also removes
                # orphans and restores empty-day fingerprints.
                new_days = [row[0] for row in ledger._conn.execute(
                    "SELECT day FROM spend_events WHERE day<? UNION "
                    f"SELECT day FROM {SPEND_DAILY_ROLLUP_TABLE} WHERE day<? UNION "
                    f"SELECT day FROM {ROLLUP_DAY_FINGERPRINT_TABLE} WHERE day<?",
                    (open_day_bound, open_day_bound, open_day_bound))]
            dirty_days = sorted(set(new_days) | set(revisions))
        else:
            dirty_days = sorted(revisions)
        # Missing tables always fail closed; the fingerprint table also records
        # empty/deleted days, so its existence is checked even without dirtiness.
        ledger._conn.execute(f"SELECT day FROM {ROLLUP_DAY_FINGERPRINT_TABLE} LIMIT 1").fetchone()
        if dirty_days or cold:
            if dirty_days:
                _DAILY_ROLLUP_LOG.info("daily rollup dirty or missing; refreshing %s closed days", len(dirty_days))
            rows = [row for day in dirty_days for row in recompute_rollup_day(ledger, day)]
            try:
                # A today-only ledger needs no closed-day cache publication.
                # Avoid a cache-only commit invalidating the running-total memo.
                if dirty_days:
                    _publish_spend_daily_memo(ledger, generation, rows,
                                              dirty_revisions={day: revisions.get(day) for day in dirty_days},
                                              completed_boundary=boundary if cold else None)
            except (sqlite3.Error, OSError, ValueError) as failure:
                _DAILY_ROLLUP_LOG.warning("daily rollup refresh degraded: %s", failure)
            # Overlay complete recomputed rows on this pinned snapshot: cache
            # publication is invisible here and may have lost its CAS race.
            return _read_verified_daily_category(ledger, cols, filt, since, until, where,
                                                 dirty_days, open_day, overlay_rows=rows)
        return _read_verified_daily_category(ledger, cols, filt, since, until, where, None, open_day)
    except (sqlite3.Error, ValueError, TypeError, ArithmeticError) as failure:
        _DAILY_ROLLUP_LOG.info("daily rollup missing or stale; using authoritative heap: %s", failure)
        return None

def _read_verified_daily_category(ledger, cols, filt, since, until, where, days, open_day, overlay_rows=None,
                                  *, rollup_table=SPEND_DAILY_ROLLUP_TABLE, strict=False):
    """Combine trusted closed rows, recomputed snapshot rows, and live today."""
    SPEND_EVENT_NANO_COLUMNS = ledger._daily_rollup_money_columns
    spend_event_nano_expression = ledger._daily_rollup_nano_expression
    spend_event_nano_sum_to_decimal = ledger._daily_rollup_nano_to_decimal
    try:
        predicates = ["day < ?"]
        parameters = [bind_ledger_time_bound(normalize_ledger_time_bound(open_day, "open_day", "<"))]
        if since:
            predicates.append("day >= ?")
            parameters.append(bind_ledger_time_bound(normalize_ledger_time_bound(since, "since", ">=")))
        if until:
            predicates.append("day <= ?")
            parameters.append(bind_ledger_time_bound(normalize_ledger_time_bound(until, "until", "<=")))
        if filt:
            predicates.append(filt)
        for column, value in (where or {}).items():
            predicates.append(f"{column}=?")
            parameters.append(value)
        sums = ','.join(f"dec_sum({SPEND_EVENT_NANO_COLUMNS[column]})" for column in cols)
        rollup_source = rollup_table
        prefix_sql = ""
        overlay_parameters = []
        if overlay_rows is not None:
            overlay_columns = ("day", *DAILY_ROLLUP_DIMENSIONS, *SPEND_EVENT_NANO_COLUMNS.values(),
                               "event_count", "max_event_rowid")
            source_columns = ",".join(overlay_columns)
            cache_select = f"SELECT {source_columns} FROM {SPEND_DAILY_ROLLUP_TABLE}"
            if days:
                cache_select += f" WHERE day NOT IN ({','.join('?' for _ in days)})"
                overlay_parameters.extend(
                    bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "=", precision="day_label"))
                    for day in days)
            rollup_source = "effective_daily_rollup"
            if overlay_rows:
                row_values = ",".join("(" + ",".join("?" for _ in row) + ")" for row in overlay_rows)
                # VALUES has no compound-SELECT term limit. All recomputed rows
                # are retained; no sampling or evidence truncation is involved.
                prefix_sql = (f"WITH recomputed_daily_rollup({source_columns}) AS (VALUES {row_values}), "
                              f"{rollup_source}({source_columns}) AS (" + cache_select +
                              " UNION ALL SELECT * FROM recomputed_daily_rollup) ")
                overlay_parameters = [value for row in overlay_rows for value in row] + overlay_parameters
            else:
                prefix_sql = f"WITH {rollup_source}({source_columns}) AS (" + cache_select + ") "
        if strict and since and str(since)[:10] >= open_day:
            closed = (None,) * len(cols)
        else:
            closed = ledger._conn.execute(prefix_sql + f"SELECT {sums} FROM {rollup_source} WHERE " +
                                          " AND ".join(predicates), [*overlay_parameters, *parameters]).fetchone()
        w, args = ledger._where(
            bind_ledger_time_bound(normalize_ledger_time_bound(since, "since", ">=", precision="day")),
            bind_ledger_time_bound(normalize_ledger_time_bound(until, "until", "<=", precision="day")),
            where)
        if filt:
            w += " AND " + filt
        live_sums = ','.join(f"dec_sum({spend_event_nano_expression(column)})" for column in cols)
        live = ledger._conn.execute(f"SELECT {live_sums} FROM spend_events WHERE "
                                    "(day >= ? OR day IS NULL)" + w,
                                    [bind_ledger_time_bound(normalize_ledger_time_bound(open_day, "open_day", ">=")), *args]).fetchone()
        nano_totals = [int(a or 0) + int(b or 0) for a, b in zip(closed, live)]
        result = sum((spend_event_nano_sum_to_decimal(value) for value in nano_totals), Decimal(0))
        if not result.is_finite():
            raise ValueError("non-finite daily aggregate")
        return format(result, 'f')
    except (sqlite3.Error, ValueError, TypeError, ArithmeticError) as failure:
        if strict:
            from .ledger_receipt_est_rollup import ReceiptRollupNotReady
            raise ReceiptRollupNotReady(f"project spend rollup unavailable: {failure}") from failure
        _DAILY_ROLLUP_LOG.warning("daily rollup degraded; using authoritative heap: %s", failure)
        return None


def register_rollup_audit_context(ledger, snapshot_connection):
    """Inject money and snapshot contracts without retaining a mutable writer."""
    context = SimpleNamespace(
        db_path=str(Path(ledger.db_path).resolve()), _daily_rollup_settings=ledger._daily_rollup_settings,
        _daily_rollup_money_columns=ledger._daily_rollup_money_columns, _COUNTABLE=ledger._COUNTABLE,
        _daily_rollup_nano_expression=ledger._daily_rollup_nano_expression,
        _daily_rollup_snapshot_connection=snapshot_connection)
    with _DAILY_ROLLUP_LOCK:
        _ROLLUP_AUDIT_CONTEXTS[context.db_path] = context


# Bounded maintenance ticks preserve progress across process restarts.
ROLLUP_AUDIT_CURSOR_TABLE = "rollup_audit_cursor"
ROLLUP_AUDIT_DAYS_PER_TICK = 16
ROLLUP_AUDIT_TICK_SECONDS = 1.0
_ROLLUP_AUDIT_PENDING = set()


def _next_rollup_audit_day(context, path, cursor, boundary, time_budget):
    """Compare the next closed day against its memo on one short snapshot."""
    from .ledger_push_rollup import PUSH_ROLLUP_STATE_TABLE, PUSH_ROLLUP_TABLE, push_rollup_day_mismatch
    from .ledger_receipt_est_rollup import (RECEIPT_ACTIVITY_ROLLUP_TABLE, RECEIPT_EST_STATE_TABLE,
                                           RECEIPT_EST_ROLLUP_TABLE, receipt_est_rollup_day_mismatch)
    with context._daily_rollup_snapshot_connection(path, time_budget=time_budget) as connection:
        connection.execute("BEGIN")
        has_push = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                      (PUSH_ROLLUP_TABLE,)).fetchone() is not None
        has_receipt = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                         (RECEIPT_EST_ROLLUP_TABLE,)).fetchone() is not None
        tables = ("spend_events", ROLLUP_DAY_FINGERPRINT_TABLE, SPEND_DAILY_ROLLUP_TABLE)
        if has_push:
            tables += (PUSH_ROLLUP_TABLE,)
        if has_receipt:
            tables += (RECEIPT_EST_ROLLUP_TABLE,)
        candidates = [connection.execute(
            f"SELECT day FROM {table} WHERE day>? AND day<? ORDER BY day LIMIT 1",
            (bind_ledger_time_bound(normalize_ledger_time_bound(cursor or "", "cursor", ">", precision="day_label")),
             bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<")))).fetchone() for table in tables]
        days = [row[0] for row in candidates if row is not None]
        if not days:
            return None, False
        day = min(days)
        def covered(state_table):
            if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (state_table,)).fetchone() is None:
                return False
            state = connection.execute(f"SELECT cursor,frontier FROM {state_table} WHERE singleton=1").fetchone()
            return state and ((state[0] is not None and day <= state[0])
                              or (state[1] is not None and day < state[1]))

        daily_state = connection.execute(f"SELECT open_day FROM {ROLLUP_STATE_TABLE} WHERE singleton=1").fetchone()
        daily_covered = daily_state and daily_state[0] is not None and day < daily_state[0]
        receipt_complete = has_receipt and connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (RECEIPT_ACTIVITY_ROLLUP_TABLE,)).fetchone()
        snapshot = SimpleNamespace(**vars(context))
        snapshot._conn = connection
        snapshot._budget_projection_snapshot = True
        rows = recompute_rollup_day(snapshot, day)
        money = snapshot._daily_rollup_money_columns
        cached = [tuple(row) for row in connection.execute(
            f"SELECT day,{','.join(DAILY_ROLLUP_DIMENSIONS)},{','.join(money.values())},"
            f"event_count,max_event_rowid FROM {SPEND_DAILY_ROLLUP_TABLE} WHERE day=?",
            (bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "=", precision="day_label")),))]
        fingerprint = connection.execute(
            f"SELECT fingerprint FROM {ROLLUP_DAY_FINGERPRINT_TABLE} WHERE day=?",
            (bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "=", precision="day_label")),)).fetchone()
        digest = spend_daily_rollup_digest(rows)
        return day, ((daily_covered and (fingerprint is None or fingerprint[0] != digest
                                        or spend_daily_rollup_digest(cached) != digest))
                     or (has_push and covered(PUSH_ROLLUP_STATE_TABLE) and push_rollup_day_mismatch(connection, day, money))
                     or (receipt_complete and covered(RECEIPT_EST_STATE_TABLE)
                         and receipt_est_rollup_day_mismatch(connection, day, money, snapshot._COUNTABLE)))


def _persist_rollup_audit_progress(state, key, day, mismatch):
    """Record a discovered mismatch and advance the cursor atomically."""
    from .ledger_push_rollup import PUSH_ROLLUP_DIRTY_TABLE
    from .ledger_receipt_est_rollup import RECEIPT_EST_DIRTY_TABLE
    bound_day = bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "=", precision="day_label"))
    if mismatch:
        _ROLLUP_AUDIT_UNTRUSTED.add(key)
    if mismatch:
        _DAILY_ROLLUP_LOG.warning("daily rollup fingerprint audit mismatch; recomputing day %s", day)
        state.execute(f"INSERT INTO {ROLLUP_DIRTY_DAY_TABLE}(day,revision) VALUES (?,1) "
                      "ON CONFLICT(day) DO UPDATE SET revision=revision+1", (bound_day,))
        for dirty_table in (PUSH_ROLLUP_DIRTY_TABLE, RECEIPT_EST_DIRTY_TABLE):
            if state.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                             (dirty_table,)).fetchone():
                state.execute(f"INSERT OR IGNORE INTO {dirty_table}(day) VALUES (?)", (bound_day,))
    state.execute(f"UPDATE {ROLLUP_AUDIT_CURSOR_TABLE} SET day=?,status='deferred' WHERE singleton=1", (bound_day,))


def _run_rollup_audit_state_write(path, callback, deadline_at):
    """Admit a short audit-state mutation to the ledger's existing writer."""
    from .ledger_writer_accessors import resolve_active_ledger_writer_connection, run_wired_ledger_write
    return run_wired_ledger_write(lambda: callback(resolve_active_ledger_writer_connection(path)), path,
                                  deadline_at=deadline_at)


def _start_rollup_audit_state(state):
    state.execute(f"CREATE TABLE IF NOT EXISTS {ROLLUP_AUDIT_CURSOR_TABLE} ("
                  "singleton INTEGER PRIMARY KEY, day TEXT, status TEXT NOT NULL)")
    state.execute(f"INSERT OR IGNORE INTO {ROLLUP_AUDIT_CURSOR_TABLE} VALUES (1,NULL,'complete')")
    cursor, status = state.execute(f"SELECT day,status FROM {ROLLUP_AUDIT_CURSOR_TABLE} WHERE singleton=1").fetchone()
    state.execute(f"UPDATE {ROLLUP_AUDIT_CURSOR_TABLE} SET status='deferred' WHERE singleton=1")
    return None if status == "complete" else cursor


def _complete_rollup_audit_state(state):
    state.execute(f"UPDATE {ROLLUP_AUDIT_CURSOR_TABLE} SET day=NULL,status='complete' WHERE singleton=1")


def rollup_fingerprint_audit(ledger, force=False, deadline_at=None):
    """Audit bounded closed-day units, persisting each completed cursor."""
    settings = ledger._daily_rollup_settings
    key = str(Path(ledger.db_path).resolve())
    now = time.monotonic()
    with _DAILY_ROLLUP_LOCK:
        previous = _ROLLUP_AUDIT_ATTEMPTS.get(key)
        if (not force and key not in _ROLLUP_AUDIT_PENDING and previous is not None
                and now - previous < settings.spend_daily_rollup_audit_interval_seconds()):
            return False
        _ROLLUP_AUDIT_ATTEMPTS[key] = now
        context = _ROLLUP_AUDIT_CONTEXTS[key]
    deadline = time.monotonic() + ROLLUP_AUDIT_TICK_SECONDS
    if deadline_at is not None:
        deadline = min(deadline, deadline_at)
    cursor = _run_rollup_audit_state_write(ledger.db_path, _start_rollup_audit_state, deadline)
    _ROLLUP_AUDIT_PENDING.add(key)
    for _ in range(ROLLUP_AUDIT_DAYS_PER_TICK):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        boundary = reporting_rollup_open_day(settings.spend_daily_rollup_reporting_timezone())
        day, mismatch = _next_rollup_audit_day(context, ledger.db_path, cursor, boundary, remaining)
        if day is None:
            _run_rollup_audit_state_write(ledger.db_path, _complete_rollup_audit_state, deadline)
            _ROLLUP_AUDIT_PENDING.discard(key)
            _ROLLUP_AUDIT_UNTRUSTED.discard(key)
            return True
        _run_rollup_audit_state_write(
            ledger.db_path, lambda state, day=day, mismatch=mismatch:
            _persist_rollup_audit_progress(state, key, day, mismatch), deadline)
        _ROLLUP_AUDIT_UNTRUSTED.discard(key)
        cursor = day
        if time.monotonic() >= deadline:
            break
    return True


def request_push_rollup_maintenance(path):
    """Request a prompt background retry when push data is untrusted."""
    target = str(Path(path).resolve())
    with _DAILY_ROLLUP_LOCK:
        _ROLLUP_AUDIT_PENDING.add(target)
    schedule_rollup_fingerprint_audit(path)


def schedule_rollup_fingerprint_audit(path=None):
    """Mark maintenance as requested; the queue owner performs it in its tick."""
    if path is None:
        return
    target = str(Path(path).resolve())
    with _DAILY_ROLLUP_LOCK:
        _ROLLUP_AUDIT_PENDING.add(target)


def receipt_closed_days_ready(ledger):
    """Check receipt projection coverage without scanning the authoritative ledger."""
    from .ledger_push_rollup import daily_projection_is_ready
    from .ledger_receipt_est_rollup import (RECEIPT_EST_STATE_TABLE, RECEIPT_EST_DIRTY_TABLE,
                                           RECEIPT_EST_ROLLUP_TABLE, RECEIPT_ACTIVITY_ROLLUP_TABLE)
    boundary = reporting_rollup_open_day(ledger._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
    connection = ledger._conn
    tables_present = all(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                         for table in (RECEIPT_EST_ROLLUP_TABLE, RECEIPT_ACTIVITY_ROLLUP_TABLE))
    if tables_present and daily_projection_is_ready(connection, RECEIPT_EST_STATE_TABLE, RECEIPT_EST_DIRTY_TABLE, boundary):
        return True
    bound = bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<"))
    return connection.execute("SELECT 1 FROM spend_events WHERE day<? LIMIT 1", (bound,)).fetchone() is None


def rebuild_dirty_daily_rollup_days(context, boundary, deadline_at, decimal_sum):
    """Repair dirty daily memos in independently committed, deadline-bound days."""
    from .ledger_push_rollup import PUSH_ROLLUP_PROGRESS_STEPS, deadline_guarded_rollup_sql
    from .ledger_writer_accessors import resolve_active_ledger_writer_connection, run_wired_ledger_write
    boundary_bound = bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<"))
    def rebuild_daily_unit():
        connection = resolve_active_ledger_writer_connection(context.db_path)
        connection.create_aggregate('dec_sum', 1, decimal_sum)
        with deadline_guarded_rollup_sql(connection, deadline_at, PUSH_ROLLUP_PROGRESS_STEPS):
            snapshot = SimpleNamespace(**vars(context), _conn=connection)
            money = context._daily_rollup_money_columns
            columns = ('day', 'grain_key', *DAILY_ROLLUP_DIMENSIONS, *money.values(), 'event_count', 'max_event_rowid')
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute(f'SELECT day,revision FROM {ROLLUP_DIRTY_DAY_TABLE} WHERE day<? ORDER BY day LIMIT 1',
                                     (boundary_bound,)).fetchone()
            if row is None:
                return True
            day, revision = row
            day_bound = bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "=", precision="day_label"))
            rows = recompute_rollup_day(snapshot, day)
            connection.execute(f'UPDATE {ROLLUP_STATE_TABLE} SET publishing=1 WHERE singleton=1')
            connection.execute(f'DELETE FROM {SPEND_DAILY_ROLLUP_TABLE} WHERE day=?', (day_bound,))
            for item in rows:
                grain = json.dumps(item[1:1 + len(DAILY_ROLLUP_DIMENSIONS)], separators=(',', ':'))
                connection.execute(f"INSERT INTO {SPEND_DAILY_ROLLUP_TABLE} ({','.join(columns)}) "
                                   f"VALUES ({','.join('?' for _ in columns)})", (day, grain, *item[1:]))
            connection.execute(f'INSERT OR REPLACE INTO {ROLLUP_DAY_FINGERPRINT_TABLE} VALUES (?,?)',
                               (day, spend_daily_rollup_digest(rows)))
            advance_closed_day_change_counter(connection)
            connection.execute(f'DELETE FROM {ROLLUP_DIRTY_DAY_TABLE} WHERE day=? AND revision=?', (day_bound, revision))
            connection.execute(f'UPDATE {ROLLUP_STATE_TABLE} SET publishing=0 WHERE singleton=1')
            return False
    for _ in range(ROLLUP_AUDIT_DAYS_PER_TICK):
        if time.monotonic() >= deadline_at:
            return False
        if run_wired_ledger_write(rebuild_daily_unit, context.db_path, deadline_at=deadline_at):
            return True
    return False


def summarize_closed_day_projection_frontiers(connection, boundary, projections):
    """Count pending source and dirty days for each independently maintained projection."""
    rollups = {}
    boundary_bound = bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<"))
    for kind, state_table, dirty_table, source_table, time_column in projections:
        source_exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                           (source_table,)).fetchone()
        if not source_exists:
            rollups[kind] = {"days_remaining": 0, "day": None}
            continue
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?)",
                                                       (state_table, dirty_table))}
        state = (connection.execute(f"SELECT cursor,frontier FROM {state_table} WHERE singleton=1").fetchone()
                 if state_table in tables else None)
        cursor, frontier = state if state else (None, None)
        start = cursor or frontier or ''
        operator = '>' if cursor else '>='
        if time_column != 'day' and cursor:
            start = (datetime.date.fromisoformat(cursor) + datetime.timedelta(days=1)).isoformat()
            operator = '>='
        start_bound = bind_ledger_time_bound(normalize_ledger_time_bound(start, "start", operator, precision="day_label"))
        day_expression = time_column if time_column == 'day' else f"substr({time_column},1,10)"
        dirty = f" UNION SELECT day FROM {dirty_table} WHERE day<?" if dirty_table in tables else ''
        args = (start_bound, boundary_bound, boundary_bound) if dirty else (start_bound, boundary_bound)
        count, first = connection.execute(
            f"SELECT COUNT(*),MIN(day) FROM (SELECT DISTINCT {day_expression} AS day FROM {source_table} "
            f"WHERE {time_column}{operator}? AND {time_column}<?{dirty})", args).fetchone()
        rollups[kind] = {"days_remaining": count, "day": first}
    first = next(({"kind": kind, "day": item["day"]} for kind, item in rollups.items()
                  if item["days_remaining"]), None)
    return {"days_remaining": sum(item["days_remaining"] for item in rollups.values()),
            "frontier": first, "rollups": rollups}


CLOSED_DAY_FRONTIER_INITIAL_BUDGET_SHARE = 0.05

def first_closed_day_projection_frontier(connection, boundary, projections):
    """Find the first pending day using ordered source and dirty indexes."""
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    boundary_bound = bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<"))
    for kind, state_table, dirty_table, source_table, time_column in projections:
        if source_table not in tables:
            continue
        state = (connection.execute(f'SELECT cursor,frontier FROM {state_table} WHERE singleton=1').fetchone()
                 if state_table in tables else None)
        cursor, frontier = state if state else (None, None)
        start = cursor or frontier or ''
        operator = '>' if cursor else '>='
        if time_column != 'day' and cursor:
            start = (datetime.date.fromisoformat(cursor) + datetime.timedelta(days=1)).isoformat()
            operator = '>='
        start_bound = bind_ledger_time_bound(normalize_ledger_time_bound(start, "start", operator, precision="day_label"))
        source = connection.execute(f'SELECT {time_column} FROM {source_table} WHERE {time_column}{operator}? '
                                    f'AND {time_column}<? ORDER BY {time_column} LIMIT 1', (start_bound, boundary_bound)).fetchone()
        dirty = (connection.execute(f'SELECT day FROM {dirty_table} WHERE day<? ORDER BY day LIMIT 1',
                                    (boundary_bound,)).fetchone() if dirty_table in tables else None)
        days = [row[0][:10] for row in (source, dirty) if row and row[0]]
        if days:
            return {'kind': kind, 'day': min(days)}
    return None

def capture_closed_day_frontier(context, path, boundary, deadline_at, projections, progress, steps):
    """Keep the last known frontier and record interrupted status reads."""
    try:
        with closing(context._daily_rollup_settings.open_ledger_maintenance_connection(
                path, read_only=True, timeout=max(0.0, deadline_at - time.monotonic()))) as connection:
            from .ledger_push_rollup import deadline_guarded_rollup_sql
            with deadline_guarded_rollup_sql(connection, deadline_at, steps):
                progress['frontier'] = first_closed_day_projection_frontier(connection, boundary, projections)
                progress.update(summarize_closed_day_projection_frontiers(connection, boundary, projections))
                return True
    except BlockingIOError as failure:
        progress.update({"status": "deferred", "reason": "writer_lease_contention", "detail": str(failure)})
    except sqlite3.OperationalError as failure:
        if getattr(failure, "maintenance_deadline_interrupted", False):
            progress.update({"status": "deferred", "reason": "deadline", "detail": str(failure)})
        else:
            raise


def advance_closed_day_rollup_maintenance(path, ledger_class, decimal_sum, *, deadline_at):
    """Advance receipt, push and fingerprint projections in the queue owner's tick."""
    from .ledger_push_rollup import (maintain_push_rollup, PUSH_ROLLUP_PROGRESS_STEPS, daily_projection_is_ready,
                                    PUSH_ROLLUP_STATE_TABLE, PUSH_ROLLUP_DIRTY_TABLE)
    from .ledger_receipt_est_rollup import (maintain_receipt_est_rollup, RECEIPT_EST_STATE_TABLE,
                                           RECEIPT_EST_DIRTY_TABLE)
    from .ledger_project_spend_rollup import (maintain_project_spend_rollup, PROJECT_SPEND_STATE_TABLE,
                                               PROJECT_SPEND_DIRTY_TABLE)
    from .ledger_project_est_rollup import (maintain_project_est_rollup, PROJECT_EST_STATE_TABLE,
                                             PROJECT_EST_DIRTY_TABLE)
    from .ledger_receipt_settlement_rollup import (maintain_receipt_settlement_rollup, RECEIPT_SETTLEMENT_STATE_TABLE,
                                                    RECEIPT_SETTLEMENT_DIRTY_TABLE)
    from spendguard.store.spend_search import resolve__ledger_read_connection
    started = time.monotonic()
    if not Path(path).exists():
        return {"days_backfilled": 0, "days_remaining": 0, "status": "complete", "seconds": time.monotonic() - started}
    context = SimpleNamespace(db_path=str(Path(path).resolve()),
                              _daily_rollup_settings=ledger_class._daily_rollup_settings,
                              _daily_rollup_money_columns=ledger_class._daily_rollup_money_columns,
                              _daily_rollup_nano_expression=ledger_class._daily_rollup_nano_expression,
                              _COUNTABLE=ledger_class._COUNTABLE)
    register_rollup_audit_context(context, resolve__ledger_read_connection)
    boundary = reporting_rollup_open_day(context._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
    progress = {"days_backfilled": 0, "days_remaining": None, "status": "deferred"}
    projections = (
        ("receipt_est", RECEIPT_EST_STATE_TABLE, RECEIPT_EST_DIRTY_TABLE, "spend_events", "day"),
        ("project_spend", PROJECT_SPEND_STATE_TABLE, PROJECT_SPEND_DIRTY_TABLE, "spend_events", "day"),
        ("project_est", PROJECT_EST_STATE_TABLE, PROJECT_EST_DIRTY_TABLE, "spend_events", "day"),
        ("settlement", RECEIPT_SETTLEMENT_STATE_TABLE, RECEIPT_SETTLEMENT_DIRTY_TABLE, "calls", "ts"),
    )
    if time.monotonic() < deadline_at:
        frontier_deadline = min(deadline_at, started + (deadline_at - started) * CLOSED_DAY_FRONTIER_INITIAL_BUDGET_SHARE)
        capture_closed_day_frontier(context, path, boundary, frontier_deadline, projections, progress,
                                    PUSH_ROLLUP_PROGRESS_STEPS)
    if time.monotonic() >= deadline_at:
        progress["reason"] = "deadline"
        progress["seconds"] = time.monotonic() - started
        return progress
    try:
        receipt_complete = maintain_receipt_est_rollup(context, boundary, deadline_at, ROLLUP_AUDIT_DAYS_PER_TICK, progress)
    except LedgerReadTimeout as failure:
        progress.update({"reason": "deadline", "detail": str(failure)})
        progress['seconds'] = time.monotonic() - started
        return progress
    except BlockingIOError as failure:
        progress.update({"reason": "writer_lease_contention", "detail": str(failure)})
        progress['seconds'] = time.monotonic() - started
        return progress
    except sqlite3.OperationalError as failure:
        if getattr(failure, "maintenance_deadline_interrupted", False):
            progress.update({"status": "deferred", "reason": "deadline", "detail": str(failure)})
        else:
            raise
        progress['seconds'] = time.monotonic() - started
        return progress
    push_complete = False
    settlement_complete = False
    maintenance_operation = 'receipt_projection_backfill'
    try:
        project_complete = False
        if receipt_complete and time.monotonic() < deadline_at:
            project_complete = maintain_project_spend_rollup(context, boundary, deadline_at, ROLLUP_AUDIT_DAYS_PER_TICK, progress)
        project_est_complete = False
        if project_complete and time.monotonic() < deadline_at:
            project_est_complete = maintain_project_est_rollup(context, boundary, deadline_at, ROLLUP_AUDIT_DAYS_PER_TICK, progress)
        if project_est_complete and time.monotonic() < deadline_at:
            settlement_complete = maintain_receipt_settlement_rollup(context, boundary, deadline_at, ROLLUP_AUDIT_DAYS_PER_TICK, progress)
        if settlement_complete and time.monotonic() < deadline_at:
            maintenance_operation = 'push_rollup_backfill'
            push_complete = maintain_push_rollup(context, boundary, deadline_at, ROLLUP_AUDIT_DAYS_PER_TICK)
        if push_complete and time.monotonic() < deadline_at:
            maintenance_operation = 'rollup_fingerprint_audit'
            rollup_fingerprint_audit(context, deadline_at=deadline_at)
            maintenance_operation = 'daily_rollup_rebuild'
            daily_complete = rebuild_dirty_daily_rollup_days(context, boundary, deadline_at, decimal_sum)
            with closing(context._daily_rollup_settings.open_ledger_maintenance_connection(
                    path, read_only=True, timeout=max(0.0, deadline_at - time.monotonic()))) as connection:
                audit = connection.execute(f'SELECT status FROM {ROLLUP_AUDIT_CURSOR_TABLE} WHERE singleton=1').fetchone()
                if (daily_complete and audit and audit[0] == 'complete' and receipt_closed_days_ready(
                        SimpleNamespace(_conn=connection, _daily_rollup_settings=context._daily_rollup_settings))
                        and daily_projection_is_ready(connection, PUSH_ROLLUP_STATE_TABLE, PUSH_ROLLUP_DIRTY_TABLE, boundary)):
                    progress['status'] = 'complete'
    except LedgerReadTimeout as failure:
        progress.update({"reason": "deadline", "detail": str(failure), "operation": maintenance_operation})
    except sqlite3.OperationalError as failure:
        if getattr(failure, "maintenance_deadline_interrupted", False):
            progress.update({"status": "deferred", "reason": "deadline", "detail": str(failure)})
        else:
            raise
    except BlockingIOError as failure:
        progress.update({"reason": "writer_lease_contention", "detail": str(failure)})
    except RuntimeError as failure:
        # Snapshot readers wrap an interrupted SQLite operation in RuntimeError.
        if not (isinstance(failure.__cause__, sqlite3.OperationalError)
                and getattr(failure.__cause__, "maintenance_deadline_interrupted", False)):
            raise
    if time.monotonic() < deadline_at:
        captured = capture_closed_day_frontier(context, path, boundary, deadline_at, projections, progress,
                                               PUSH_ROLLUP_PROGRESS_STEPS)
        progress['receipt_backfill_complete'] = bool(captured and settlement_complete and progress['days_remaining'] == 0)
    progress["seconds"] = time.monotonic() - started
    return progress
