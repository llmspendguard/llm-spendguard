"""Writer-maintained daily projection of incomplete call settlements."""
from datetime import date, timedelta
import sqlite3

from spendguard.store.reference_data import NANO_USD_PER_USD
# Resolve writer-owned settings here; projection contexts do not share a settings shape.
from .ledger_writer_accessors import resolve_ledger_rollup_lock_settings
from spendguard.store.spend_search import (attach_call_time_disclosure, attach_direct_call_time_disclosure,
                                          bind_ledger_time_bound, ledger_nullable_call_time_predicate,
                                          normalize_ledger_time_bound)
from .ledger_push_rollup import initialize_daily_projection_state, maintain_daily_projection
from .ledger_receipt_est_rollup import ReceiptRollupNotReady
from .ledger_rollup_capture import advance_closed_day_change_counter

RECEIPT_SETTLEMENT_TABLE = "receipt_daily_settlement_rollup"
RECEIPT_SETTLEMENT_DIRTY_TABLE = "receipt_daily_settlement_dirty"
RECEIPT_SETTLEMENT_STATE_TABLE = "receipt_daily_settlement_state"
RECEIPT_SETTLEMENT_SCHEMA_TABLE = "receipt_daily_settlement_schema"
RECEIPT_SETTLEMENT_SOURCE_TABLE = "calls"
RECEIPT_SETTLEMENT_TIME_COLUMN = "ts"
RECEIPT_SETTLEMENT_NANO_FLOOR = "input_cost_floor_nano"
RECEIPT_SETTLEMENT_LEGACY_FLOOR = "input_cost_floor"


def _settlement_source_columns(connection):
    return {row[1] for row in connection.execute("PRAGMA table_info(calls)")}


def _settlement_floor_column(columns):
    if "settlement_complete" not in columns:
        return None
    return next((column for column in (RECEIPT_SETTLEMENT_NANO_FLOOR, RECEIPT_SETTLEMENT_LEGACY_FLOOR)
                 if column in columns), None)


def _initialize_receipt_settlement_rollup(connection, money):
    columns = _settlement_source_columns(connection)
    if not columns:
        return False
    floor = _settlement_floor_column(columns)
    required = (RECEIPT_SETTLEMENT_TABLE, RECEIPT_SETTLEMENT_STATE_TABLE, RECEIPT_SETTLEMENT_DIRTY_TABLE)
    missing = any(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                  is None for table in required)
    connection.execute(f"CREATE TABLE IF NOT EXISTS {RECEIPT_SETTLEMENT_TABLE} (day TEXT, project TEXT, n INTEGER, floor)")
    connection.execute(f"CREATE INDEX IF NOT EXISTS {RECEIPT_SETTLEMENT_TABLE}_day_project "
                       f"ON {RECEIPT_SETTLEMENT_TABLE}(day,project)")
    connection.execute(f"CREATE INDEX IF NOT EXISTS {RECEIPT_SETTLEMENT_TABLE}_project_day "
                       f"ON {RECEIPT_SETTLEMENT_TABLE}(project,day)")
    connection.execute(f"CREATE TABLE IF NOT EXISTS {RECEIPT_SETTLEMENT_SCHEMA_TABLE} (singleton INTEGER PRIMARY KEY, floor_column TEXT)")
    initialize_daily_projection_state(connection, RECEIPT_SETTLEMENT_DIRTY_TABLE, RECEIPT_SETTLEMENT_STATE_TABLE,
                                      "receipt_settlement_event", RECEIPT_SETTLEMENT_SOURCE_TABLE,
                                      RECEIPT_SETTLEMENT_TIME_COLUMN)
    prior = connection.execute(f"SELECT floor_column FROM {RECEIPT_SETTLEMENT_SCHEMA_TABLE} WHERE singleton=1").fetchone()
    if missing or prior is None or prior[0] != floor:
        connection.execute(f"UPDATE {RECEIPT_SETTLEMENT_STATE_TABLE} SET cursor=NULL,frontier=NULL WHERE singleton=1")
        connection.execute(f"INSERT OR REPLACE INTO {RECEIPT_SETTLEMENT_SCHEMA_TABLE} VALUES (1,?)", (floor,))
        advance_closed_day_change_counter(connection)


def _rebuild_receipt_settlement_day(connection, day, money):
    floor = _settlement_floor_column(_settlement_source_columns(connection))
    connection.execute(f"DELETE FROM {RECEIPT_SETTLEMENT_TABLE} WHERE day=?", (day,))
    if floor is not None:
        end = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        expression = f"COALESCE({floor},0)" if floor == RECEIPT_SETTLEMENT_NANO_FLOOR else floor
        connection.execute(f"INSERT INTO {RECEIPT_SETTLEMENT_TABLE} "
                           f"SELECT ?,project,COUNT(*),SUM({expression}) FROM calls "
                           "WHERE ts>=? AND ts<? AND settlement_complete=0 GROUP BY project", (day, day, end))
    connection.execute(f"DELETE FROM {RECEIPT_SETTLEMENT_DIRTY_TABLE} WHERE day=?", (day,))


def maintain_receipt_settlement_rollup(context, boundary, deadline, day_limit, progress=None):
    """Backfill and repair the calls projection using the shared daily writer."""
    return maintain_daily_projection(context, boundary, deadline, day_limit, _initialize_receipt_settlement_rollup,
                                     _rebuild_receipt_settlement_day, RECEIPT_SETTLEMENT_STATE_TABLE,
                                     RECEIPT_SETTLEMENT_DIRTY_TABLE, progress, RECEIPT_SETTLEMENT_SOURCE_TABLE,
                                     RECEIPT_SETTLEMENT_TIME_COLUMN,
                                     lock_settings=resolve_ledger_rollup_lock_settings())


def receipt_settlement_rollup_ready(connection, boundary):
    """Refuse reads until the current calls schema and closed-day cursor agree."""
    columns = _settlement_source_columns(connection)
    if not columns:
        return True
    try:
        exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                    (RECEIPT_SETTLEMENT_TABLE,)).fetchone()
        recorded = connection.execute(f"SELECT floor_column FROM {RECEIPT_SETTLEMENT_SCHEMA_TABLE} WHERE singleton=1").fetchone()
        state = connection.execute(f"SELECT frontier FROM {RECEIPT_SETTLEMENT_STATE_TABLE} WHERE singleton=1").fetchone()
        dirty = connection.execute(f"SELECT day FROM {RECEIPT_SETTLEMENT_DIRTY_TABLE} WHERE day<? LIMIT 1", (boundary,)).fetchone()
        return bool(exists and recorded is not None and recorded[0] == _settlement_floor_column(columns)
                    and state is not None and state[0] is not None and state[0] >= boundary and not dirty)
    except sqlite3.OperationalError:
        return False


def _require_receipt_settlement_readable(connection, since, boundary):
    if len(since) > len(boundary) and since[:len(boundary)] < boundary:
        raise ReceiptRollupNotReady(f"closed-day receipt settlement partial day {since[:len(boundary)]} is incomplete")
    if not receipt_settlement_rollup_ready(connection, boundary):
        try:
            dirty = connection.execute(f"SELECT day FROM {RECEIPT_SETTLEMENT_DIRTY_TABLE} WHERE day<? ORDER BY day LIMIT 1", (boundary,)).fetchone()
        except sqlite3.OperationalError:
            dirty = None
        day = dirty[0] if dirty else since[:len(boundary)]
        raise ReceiptRollupNotReady(f"closed-day receipt settlement rollup is incomplete for {day}")


def read_receipt_settlement_rollup(connection, since, project, boundary):
    """Read closed days from the projection and the open day from calls."""
    columns = _settlement_source_columns(connection)
    floor = _settlement_floor_column(columns)
    if floor is None:
        return {"n": 0, "input_cost_floor": None}
    _require_receipt_settlement_readable(connection, since, boundary)
    closed = connection.execute(f"SELECT SUM(n),SUM(floor) FROM {RECEIPT_SETTLEMENT_TABLE} "
                                "WHERE day>=? AND day<? AND project=?", (since, boundary, project)).fetchone()
    expression = f"COALESCE({floor},0)" if floor == RECEIPT_SETTLEMENT_NANO_FLOOR else floor
    predicate, parameters = ledger_nullable_call_time_predicate(
        "ts", normalize_ledger_time_bound(since, "since"))
    live = connection.execute(f"SELECT COUNT(*),SUM({expression}) FROM calls "
                              f"WHERE ts>=? AND {predicate} AND project=? AND settlement_complete=0",
                              (boundary, *parameters, project)).fetchone()
    count = (closed[0] or 0) + live[0]
    values = [value for value in (closed[1], live[1]) if value is not None]
    total = sum(values) if values else None
    if total is not None and floor == RECEIPT_SETTLEMENT_NANO_FLOOR:
        total /= NANO_USD_PER_USD
    return {"n": count, "input_cost_floor": total}



def read_receipt_settlement_rollup_by_project(connection, since, boundary, *, project_bounds=None, selected_project=None):
    """Read all project settlement gaps with one grouped query per time segment."""
    columns = _settlement_source_columns(connection)
    floor = _settlement_floor_column(columns)
    if floor is None:
        return attach_direct_call_time_disclosure({}, connection, "since", ">=",
            normalize_ledger_time_bound(since, "since"), bind_ledger_time_bound, available_columns=columns)
    _require_receipt_settlement_readable(connection, since, boundary)
    if selected_project is not None and not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
        (RECEIPT_SETTLEMENT_TABLE + "_project_day",),
    ).fetchone():
        raise ReceiptRollupNotReady(f"project settlement index pending at boundary {boundary}")
    project_predicate = ""
    project_parameters = ()
    if selected_project is not None:
        project_predicate = " AND project=?"
        project_parameters = (selected_project,)
    if project_bounds is not None:
        lower, upper = project_bounds
        if lower is not None:
            project_predicate += " AND project>=?"
            project_parameters += (lower,)
        if upper is not None:
            project_predicate += " AND project<?"
            project_parameters += (upper,)
    closed = connection.execute(f"SELECT project,SUM(n),SUM(floor) FROM {RECEIPT_SETTLEMENT_TABLE} "
                                f"WHERE day>=? AND day<? AND project IS NOT NULL{project_predicate} GROUP BY project",
                                (since, boundary, *project_parameters)).fetchall()
    expression = f"COALESCE({floor},0)" if floor == RECEIPT_SETTLEMENT_NANO_FLOOR else floor
    predicate, parameters = ledger_nullable_call_time_predicate(
        "ts", normalize_ledger_time_bound(since, "since"))
    live = connection.execute(f"SELECT project,COUNT(*),SUM({expression}) FROM calls "
                              f"WHERE ts>=? AND {predicate} AND project IS NOT NULL "
                              f"AND settlement_complete=0{project_predicate} GROUP BY project",
                              (boundary, *parameters, *project_parameters)).fetchall()
    result = {}
    for project, count, amount in (*closed, *live):
        entry = result.setdefault(project, {"n": 0, "input_cost_floor": None})
        entry["n"] += count or 0
        if amount is not None:
            entry["input_cost_floor"] = (entry["input_cost_floor"] or 0) + amount
    if floor == RECEIPT_SETTLEMENT_NANO_FLOOR:
        for entry in result.values():
            if entry["input_cost_floor"] is not None:
                entry["input_cost_floor"] /= NANO_USD_PER_USD
    disclosed = attach_direct_call_time_disclosure(result, connection, "since", ">=",
        normalize_ledger_time_bound(since, "since"), bind_ledger_time_bound, available_columns=columns)
    if hasattr(disclosed, "call_time_disclosure"):
        for project, entry in disclosed.items():
            disclosed[project] = attach_call_time_disclosure(entry, disclosed.call_time_disclosure)
    return disclosed
