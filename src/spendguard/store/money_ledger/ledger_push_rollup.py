"""Background-maintained, push-grain extension of the daily ledger rollup."""
import contextlib
import sqlite3
import time
from datetime import date, timedelta
from collections import Counter
from decimal import Decimal

from spendguard.store.spend_search import bind_ledger_time_bound, normalize_ledger_time_bound
from .ledger_writer_accessors import resolve_ledger_rollup_lock_settings
from .ledger_rollup_capture import ROLLUP_STATE_TABLE, advance_closed_day_change_counter

RECEIPT_EST_FILTER = "est_chat_usd IS NOT NULL AND billed = 0 AND COALESCE(is_meta,0)=0 AND COALESCE(status,'') NOT IN ('void','reversed')"


class ReceiptRollupNotReady(RuntimeError):
    """Closed-day projections became incomplete during receipt materialization."""


PUSH_ROLLUP_TABLE = "spend_daily_push_rollup"
PUSH_ROLLUP_DIRTY_TABLE = "spend_daily_push_dirty"
PUSH_ROLLUP_STATE_TABLE = "spend_daily_push_state"
PUSH_ROLLUP_DIMENSIONS = ("day", "provider", "model", "cost_type", "is_meta", "project_primary")
PUSH_ROLLUP_TOKENS = ("in_tok", "out_tok", "cache_read_tok")
PUSH_ROLLUP_FILTER = "COALESCE(status,'') NOT IN ('void','reversed') AND COALESCE(cost_basis,'') != 'unpriced' AND COALESCE(billed,1)=1"
PUSH_ROLLUP_PROGRESS_STEPS = 1000


@contextlib.contextmanager
def deadline_guarded_rollup_sql(connection, deadline, steps):
    """Restore the caller's handler and tag only this deadline's interrupts."""
    expired = False
    previous_progress = getattr(connection, "_ledger_progress", (None, 0))  # Managed connections track this callback.

    def poll_rollup_deadline():
        nonlocal expired
        expired = time.monotonic() >= deadline
        return int(expired)

    try:
        connection.set_progress_handler(poll_rollup_deadline, steps)
        yield
    except sqlite3.OperationalError as error:
        if expired and getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
            error.maintenance_deadline_interrupted = True
            error.maintenance_deadline_at = deadline
        raise
    finally:
        connection.set_progress_handler(*previous_progress)


def _initialize_push_rollup(connection, money):
    """Install a separate invalidation stream before starting the initial sweep."""
    dimensions = ','.join(PUSH_ROLLUP_DIMENSIONS)
    measures = ','.join(money.values())
    tokens = ','.join(PUSH_ROLLUP_TOKENS)
    connection.execute(f"CREATE TABLE IF NOT EXISTS {PUSH_ROLLUP_TABLE} ({dimensions},{measures},{tokens},n INTEGER)")
    connection.execute(f"CREATE INDEX IF NOT EXISTS {PUSH_ROLLUP_TABLE}_day ON {PUSH_ROLLUP_TABLE}(day)")
    initialize_daily_projection_state(connection, PUSH_ROLLUP_DIRTY_TABLE, PUSH_ROLLUP_STATE_TABLE, "push_rollup_event")


def initialize_daily_projection_state(connection, dirty_table, state_table, trigger_prefix,
                                      source_table="spend_events", source_time_column="day"):
    """Install a projection's cursor and transactional day invalidation stream."""
    connection.execute(f"CREATE TABLE IF NOT EXISTS {dirty_table} (day TEXT PRIMARY KEY)")
    connection.execute(f"CREATE TRIGGER IF NOT EXISTS {trigger_prefix}_closed_day_counter "
                       f"AFTER INSERT ON {dirty_table} WHEN NEW.day < date('now') BEGIN "
                       f"UPDATE {ROLLUP_STATE_TABLE} SET closed_day_change_counter=closed_day_change_counter+1 "
                       "WHERE singleton=1; END")
    connection.execute(f"CREATE TABLE IF NOT EXISTS {state_table} (singleton INTEGER PRIMARY KEY, cursor TEXT, frontier TEXT)")
    connection.execute(f"INSERT OR IGNORE INTO {state_table}(singleton,cursor,frontier) VALUES (1,NULL,NULL)")
    if "last_was_dirty" not in {row[1] for row in connection.execute(f"PRAGMA table_info({state_table})")}:
        connection.execute(f"ALTER TABLE {state_table} ADD COLUMN last_was_dirty INTEGER NOT NULL DEFAULT 0")
    for action, references in (("INSERT", ("NEW",)), ("UPDATE", ("OLD", "NEW")), ("DELETE", ("OLD",))):
        def dirty_day_expression(ref):
            value = f"{ref}.{source_time_column}"
            return value if source_time_column == "day" else f"substr({value},1,10)"
        body = ' '.join(f"INSERT OR IGNORE INTO {dirty_table}(day) SELECT {dirty_day_expression(ref)} "
                        f"WHERE {ref}.{source_time_column} IS NOT NULL;" for ref in references)
        connection.execute(f"CREATE TRIGGER IF NOT EXISTS {trigger_prefix}_{action.lower()} AFTER {action} ON {source_table} BEGIN {body} END")


def daily_projection_is_ready(connection, state_table, dirty_table, boundary,
                              source_table="spend_events", source_time_column="day"):
    """Check whether a projection covers closed days without outstanding repairs."""
    try:
        state = connection.execute(f"SELECT cursor,frontier FROM {state_table} WHERE singleton=1").fetchone()
        dirty = connection.execute(f"SELECT day FROM {dirty_table} WHERE day<? LIMIT 1", (bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<")),)).fetchone()
        if state is None or dirty:
            return False
        cursor, frontier = state
        if cursor is None and frontier == boundary:
            return True
        start = cursor if cursor is not None else frontier
        operator = '>' if cursor is not None or start is None else '>='
        start_bound = bind_ledger_time_bound(normalize_ledger_time_bound(start or '', "start", operator, precision="day_label"))
        boundary_bound = bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<"))
        if source_time_column != "day" and operator == ">" and start:
            start_bound = (date.fromisoformat(start) + timedelta(days=1)).isoformat()
            operator = ">="
        return connection.execute(f"SELECT 1 FROM {source_table} WHERE {source_time_column}{operator}? AND {source_time_column}<? LIMIT 1",
                                  (start_bound, boundary_bound)).fetchone() is None
    except sqlite3.OperationalError:
        return False


def _push_rollup_day_aggregate(money):
    """Build the authoritative grouping shared by publishing and the audit."""
    dimensions = ','.join(PUSH_ROLLUP_DIMENSIONS)
    sums = ','.join(f"SUM({column})" for column in money.values())
    tokens = ','.join(f"CASE WHEN COUNT({column})=COUNT(*) THEN SUM({column}) ELSE NULL END" for column in PUSH_ROLLUP_TOKENS)
    return f"SELECT {dimensions},{sums},{tokens},COUNT(*) FROM spend_events WHERE day=? AND {PUSH_ROLLUP_FILTER} GROUP BY {dimensions}"


def push_rollup_day_mismatch(connection, day, money):
    """Compare the projection with the authoritative grouping on one snapshot."""
    day_bound = bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "="))
    expected = Counter(tuple(row) for row in connection.execute(_push_rollup_day_aggregate(money), (day_bound,)))
    cached = Counter(tuple(row) for row in connection.execute(f"SELECT * FROM {PUSH_ROLLUP_TABLE} WHERE day=?", (day_bound,)))
    return expected != cached


def _push_rollup_rebuild_day(connection, day, money):
    """Rebuild one day atomically with the dirty marker and cursor."""
    day_bound = bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "="))
    connection.execute(f"DELETE FROM {PUSH_ROLLUP_TABLE} WHERE day=?", (day_bound,))
    connection.execute(f"INSERT INTO {PUSH_ROLLUP_TABLE} {_push_rollup_day_aggregate(money)}", (day_bound,))
    connection.execute(f"DELETE FROM {PUSH_ROLLUP_DIRTY_TABLE} WHERE day=?", (day_bound,))


def maintain_daily_projection(context, boundary, deadline, day_limit, initialize, rebuild, state_table, dirty_table,
                              progress=None, source_table="spend_events", source_time_column="day", *, lock_settings):
    """Advance a projection's sweep and dirty repair in bounded day transactions."""
    from .ledger_writer_accessors import (resolve_active_ledger_writer_connection, run_wired_ledger_write,
                                          enter_isolated_nested_ledger_write)
    money = context._daily_rollup_money_columns
    busy_timeout_ms = int(lock_settings.SPEND_DAILY_ROLLUP_WRITE_TIMEOUT_S * lock_settings.LEDGER_TIMEOUT_MS_PER_S)
    def write_projection_unit(operation):
        connection = resolve_active_ledger_writer_connection(context.db_path)
        with (deadline_guarded_rollup_sql(connection, deadline, PUSH_ROLLUP_PROGRESS_STEPS),
              enter_isolated_nested_ledger_write(connection, sqlite_busy_timeout_ms=busy_timeout_ms)):
            return operation(connection)

    initialized = run_wired_ledger_write(lambda: write_projection_unit(lambda connection: initialize(connection, money)),
                                         context.db_path, deadline_at=deadline)
    if initialized is False:
        return True
    def advance_projection_unit(connection):
        cursor, frontier, last_was_dirty = connection.execute(
            f"SELECT cursor,frontier,last_was_dirty FROM {state_table} WHERE singleton=1").fetchone()
        start = cursor if cursor is not None else frontier
        operator = '>' if cursor is not None or start is None else '>='
        start_bound = bind_ledger_time_bound(normalize_ledger_time_bound(start or '', "start", operator, precision="day_label"))
        boundary_bound = bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<"))
        if source_time_column != "day" and operator == ">" and start:
            start_bound = (date.fromisoformat(start) + timedelta(days=1)).isoformat()
            operator = ">="
        source_day = source_time_column if source_time_column == "day" else f"substr({source_time_column},1,10)"
        candidate = connection.execute(f"SELECT {source_day} FROM {source_table} "
                                       f"WHERE {source_time_column}{operator}? AND {source_time_column}<? "
                                       f"ORDER BY {source_time_column} LIMIT 1", (start_bound, boundary_bound)).fetchone()
        dirty = connection.execute(f"SELECT day FROM {dirty_table} WHERE day<? ORDER BY day LIMIT 1", (boundary_bound,)).fetchone()
        if not candidate and not dirty:
            connection.execute(f"UPDATE {state_table} SET cursor=NULL,frontier=? WHERE singleton=1", (boundary,))
            return True
        use_dirty = bool(dirty and (not candidate or (dirty[0] < candidate[0] and not last_was_dirty)))
        day = dirty[0] if use_dirty else candidate[0]
        rebuild(connection, day, money)
        advance_closed_day_change_counter(connection)
        if candidate and day == candidate[0]:
            connection.execute(f"UPDATE {state_table} SET cursor=? WHERE singleton=1", (day,))
        connection.execute(f"UPDATE {state_table} SET last_was_dirty=? WHERE singleton=1", (int(use_dirty),))
        return False
    for _ in range(day_limit):
        if time.monotonic() >= deadline:
            return False
        complete = run_wired_ledger_write(lambda: write_projection_unit(advance_projection_unit),
                                          context.db_path, deadline_at=deadline)
        if complete:
            return True
        if progress is not None:
            progress["days_backfilled"] += 1
    return False


def maintain_push_rollup(context, boundary, deadline, day_limit, progress=None):
    """Advance the push projection under short per-day writer transactions."""
    return maintain_daily_projection(context, boundary, deadline, day_limit, _initialize_push_rollup,
                                     _push_rollup_rebuild_day, PUSH_ROLLUP_STATE_TABLE, PUSH_ROLLUP_DIRTY_TABLE,
                                     progress, lock_settings=resolve_ledger_rollup_lock_settings())


def read_push_rollup(ledger, money_columns, boundary, request_maintenance, since=None):
    """Read trusted closed-day groups and day-bounded live groups or fail closed."""
    connection = ledger._conn
    ready = daily_projection_is_ready(connection, PUSH_ROLLUP_STATE_TABLE, PUSH_ROLLUP_DIRTY_TABLE, boundary)
    if not ready:
        request_maintenance(ledger.db_path)
        closed_exists = connection.execute("SELECT day FROM spend_events WHERE day<? LIMIT 1", (bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<")),)).fetchone()
        if closed_exists:
            raise RuntimeError('daily push rollup is awaiting background maintenance')
    dimensions = ','.join(PUSH_ROLLUP_DIMENSIONS)
    nanos = [ledger._daily_rollup_money_columns[column] for column in money_columns]
    measures = ','.join(nanos)
    tokens = ','.join(PUSH_ROLLUP_TOKENS)
    bound = ' AND day>=?' if since else ''
    since_args = [bind_ledger_time_bound(normalize_ledger_time_bound(since, "since", ">="))] if since else []
    closed_args = [bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<")), *since_args]
    closed = (connection.execute(f"SELECT {dimensions},{measures},{tokens},n FROM {PUSH_ROLLUP_TABLE} WHERE day<?{bound}", closed_args).fetchall()
              if ready else ())
    sums = ','.join(f"SUM({column})" for column in nanos)
    token_sums = ','.join(f"CASE WHEN COUNT({column})=COUNT(*) THEN SUM({column}) ELSE NULL END" for column in PUSH_ROLLUP_TOKENS)
    live_args = [bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", ">=")), *since_args]
    live = connection.execute(f"SELECT {dimensions},{sums},{token_sums},COUNT(*) FROM spend_events WHERE (day>=? OR day IS NULL){bound} AND {PUSH_ROLLUP_FILTER} GROUP BY {dimensions}", live_args).fetchall()
    result = {}
    count = len(PUSH_ROLLUP_DIMENSIONS)
    for row in (*closed, *live):
        value = sum((ledger._daily_rollup_nano_to_decimal(item) for item in row[count:count + len(nanos)]), Decimal(0))
        token_values = row[count + len(nanos):-1]
        result[tuple(row[:count])] = {'usd': format(value, 'f'), 'n': row[-1], **dict(zip(PUSH_ROLLUP_TOKENS, token_values))}
    return result
