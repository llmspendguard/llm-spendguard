"""Bounded, project-grain closed-day spend projection for receipt cells."""
import datetime
import sqlite3

from spendguard.store.spend_search import bind_ledger_time_bound, normalize_ledger_time_bound
# Resolve writer-owned settings here; projection contexts do not share a settings shape.
from .ledger_writer_accessors import resolve_ledger_rollup_lock_settings
from .ledger_money_aggregation import LLM_USD_COLS, _DecSum
from .ledger_push_rollup import ReceiptRollupNotReady, initialize_daily_projection_state, maintain_daily_projection

PROJECT_SPEND_ROLLUP_TABLE = "spend_daily_project_rollup"
PROJECT_SPEND_STATE_TABLE = "spend_daily_project_state"
PROJECT_SPEND_DIRTY_TABLE = "spend_daily_project_dirty"
PROJECT_SPEND_DIMENSIONS = ("day", "is_meta", "reconciled", "status", "cost_basis", "currency",
                            "project_primary", "recon_marker", "money_sign")
PROJECT_SPEND_TOKEN_COLUMNS = ("in_tok", "cache_read_tok", "cache_write_tok")


def _initialize_project_spend_rollup(connection, money):
    connection.create_aggregate("dec_sum", 1, _DecSum)
    required = (PROJECT_SPEND_ROLLUP_TABLE, PROJECT_SPEND_STATE_TABLE, PROJECT_SPEND_DIRTY_TABLE)
    missing = any(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                  is None for table in required)
    dimensions = ','.join(PROJECT_SPEND_DIMENSIONS)
    measures = ','.join(f"{column} TEXT" for column in money.values())
    tokens = ','.join(PROJECT_SPEND_TOKEN_COLUMNS)
    connection.execute(f"CREATE TABLE IF NOT EXISTS {PROJECT_SPEND_ROLLUP_TABLE} "
                       f"({dimensions},{measures},{tokens},event_count INTEGER)")
    connection.execute(f"CREATE INDEX IF NOT EXISTS {PROJECT_SPEND_ROLLUP_TABLE}_day_project "
                       f"ON {PROJECT_SPEND_ROLLUP_TABLE}(day,project_primary)")
    connection.execute(f"CREATE INDEX IF NOT EXISTS {PROJECT_SPEND_ROLLUP_TABLE}_project_day "
                       f"ON {PROJECT_SPEND_ROLLUP_TABLE}(project_primary,day)")
    initialize_daily_projection_state(connection, PROJECT_SPEND_DIRTY_TABLE, PROJECT_SPEND_STATE_TABLE,
                                      "project_spend_rollup_event")
    if missing:
        connection.execute(f"UPDATE {PROJECT_SPEND_STATE_TABLE} SET cursor=NULL,frontier=NULL WHERE singleton=1")


def _rebuild_project_spend_day(connection, day, money, expression):
    bound = bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "=", precision="day_label"))
    event_money = '+'.join(f"COALESCE({expression(column)},0)" for column in LLM_USD_COLS)
    sign = f"CASE WHEN ({event_money})>0 THEN 1 WHEN ({event_money})<0 THEN -1 ELSE 0 END"
    source_dimensions = ','.join(PROJECT_SPEND_DIMENSIONS[:-1]) + ',' + sign
    measures = ','.join(f"dec_sum({expression(column)})" for column in money)
    tokens = ','.join(f"CASE WHEN COUNT({column})=COUNT(*) THEN SUM({column}) ELSE NULL END"
                      for column in PROJECT_SPEND_TOKEN_COLUMNS)
    connection.execute(f"DELETE FROM {PROJECT_SPEND_ROLLUP_TABLE} WHERE day=?", (bound,))
    connection.execute(f"INSERT INTO {PROJECT_SPEND_ROLLUP_TABLE} SELECT {source_dimensions},{measures},{tokens},COUNT(*) "
                       f"FROM spend_events WHERE day=? GROUP BY {source_dimensions}", (bound,))
    connection.execute(f"DELETE FROM {PROJECT_SPEND_DIRTY_TABLE} WHERE day=?", (bound,))


def maintain_project_spend_rollup(context, boundary, deadline, day_limit, progress=None):
    """Advance project-grain backfill and repairs one atomic day at a time."""
    return maintain_daily_projection(context, boundary, deadline, day_limit, _initialize_project_spend_rollup,
                                     lambda connection, day, money: _rebuild_project_spend_day(
                                         connection, day, money, context._daily_rollup_nano_expression),
                                     PROJECT_SPEND_STATE_TABLE, PROJECT_SPEND_DIRTY_TABLE, progress,
                                     lock_settings=resolve_ledger_rollup_lock_settings())


def require_project_spend_coverage(connection, boundary, since=None, until=None, *,
                                   table=PROJECT_SPEND_ROLLUP_TABLE, state_table=PROJECT_SPEND_STATE_TABLE,
                                   dirty_table=PROJECT_SPEND_DIRTY_TABLE, label="project spend"):
    """Refuse unbuilt or dirty requested days without reading closed ledger rows."""
    last = (datetime.date.fromisoformat(boundary) - datetime.timedelta(days=1)).isoformat()
    if until:
        last = min(last, str(until)[:10])
    first = str(since)[:10] if since else None
    if first and first > last:
        return
    try:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        if not exists:
            raise ReceiptRollupNotReady(f"{label} rollup awaiting closed day {first or last}")
        state = connection.execute(f"SELECT cursor,frontier FROM {state_table} WHERE singleton=1").fetchone()
        predicates = ["day<=?"]
        args = [last]
        if first:
            predicates.append("day>=?")
            args.append(first)
        dirty = connection.execute(f"SELECT day FROM {dirty_table} WHERE " +
                                   ' AND '.join(predicates) + " ORDER BY day LIMIT 1", args).fetchone()
        if dirty:
            raise ReceiptRollupNotReady(f"{label} rollup awaiting closed day {dirty[0]}")
        if state:
            cursor, frontier = state
            if (cursor is not None and cursor >= last) or (frontier is not None and frontier > last):
                return
            missing = (datetime.date.fromisoformat(cursor) + datetime.timedelta(days=1)).isoformat() if cursor else frontier
        else:
            missing = None
    except sqlite3.OperationalError:
        missing = None
    missing = max(first, missing) if first and missing else (first or missing or last)
    raise ReceiptRollupNotReady(f"{label} rollup awaiting closed day {missing}")
