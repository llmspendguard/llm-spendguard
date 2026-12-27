"""Background-maintained daily receipt estimates and basis measures."""
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, timedelta
from decimal import Decimal
import sqlite3

from spendguard.store.reference_data import NANO_USD_PER_USD
# Resolve writer-owned settings here; projection contexts do not share a settings shape.
from .ledger_writer_accessors import resolve_ledger_rollup_lock_settings
from spendguard.store.spend_search import bind_ledger_time_bound, normalize_ledger_time_bound
from .ledger_push_rollup import (RECEIPT_EST_FILTER, ReceiptRollupNotReady, daily_projection_is_ready,
                                 initialize_daily_projection_state, maintain_daily_projection)

RECEIPT_EST_ROLLUP_TABLE = "spend_daily_receipt_est_rollup"
RECEIPT_ACTIVITY_ROLLUP_TABLE = "spend_daily_receipt_activity_rollup"
RECEIPT_EST_DIRTY_TABLE = "spend_daily_receipt_est_dirty"
RECEIPT_EST_STATE_TABLE = "spend_daily_receipt_est_state"
RECEIPT_EST_DIMENSIONS = ("source", "day", "org", "team", "project_primary", "cost_basis")
RECEIPT_EST_MONEY = ("batch_usd", "realtime_usd", "est_chat_usd", "remote_compute_usd", "subscription_usd", "external_usd")
RECEIPT_BASIS_FILTER = "is_meta=0 AND reconciled=0 AND COALESCE(status,'') NOT IN ('void','reversed') AND COALESCE(cost_basis,'') != 'unpriced'"


_receipt_rollups_required = ContextVar("receipt_rollups_required", default=False)


def receipt_rollups_are_required():
    """Report whether this context forbids closed-day ledger fallback."""
    return _receipt_rollups_required.get()


@contextmanager
def require_ready_receipt_rollups():
    """Disallow expensive closed-day fallback while materializing a receipt."""
    token = _receipt_rollups_required.set(True)
    try:
        yield
    finally:
        _receipt_rollups_required.reset(token)


def _receipt_scope_has_no_closed_days(connection, boundary):
    if not _receipt_rollups_required.get():
        return False
    bound = bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<"))
    if connection.execute("SELECT 1 FROM spend_events WHERE day<? LIMIT 1", (bound,)).fetchone() is None:
        return True
    raise ReceiptRollupNotReady("closed-day receipt rollups are incomplete")


def _initialize_receipt_est_rollup(connection, money):
    """Install the projection and its transactionally maintained dirty stream."""
    required = (RECEIPT_EST_ROLLUP_TABLE, RECEIPT_ACTIVITY_ROLLUP_TABLE, RECEIPT_EST_DIRTY_TABLE, RECEIPT_EST_STATE_TABLE)
    missing = any(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                     (table,)).fetchone() is None for table in required)
    dimensions = ','.join(RECEIPT_EST_DIMENSIONS)
    measures = ','.join(f"basis_{money[column]}" for column in RECEIPT_EST_MONEY)
    connection.execute(f"CREATE TABLE IF NOT EXISTS {RECEIPT_EST_ROLLUP_TABLE} ({dimensions},est_nano,est_count INTEGER,{measures},basis_count INTEGER)")
    connection.execute(f"CREATE INDEX IF NOT EXISTS {RECEIPT_EST_ROLLUP_TABLE}_day ON {RECEIPT_EST_ROLLUP_TABLE}(day)")
    connection.execute(f"CREATE TABLE IF NOT EXISTS {RECEIPT_ACTIVITY_ROLLUP_TABLE} (day,project_primary,intent,project_count INTEGER,batch_nano INTEGER,realtime_nano INTEGER,call_count INTEGER)")
    connection.execute(f"CREATE INDEX IF NOT EXISTS {RECEIPT_ACTIVITY_ROLLUP_TABLE}_day ON {RECEIPT_ACTIVITY_ROLLUP_TABLE}(day)")
    initialize_daily_projection_state(connection, RECEIPT_EST_DIRTY_TABLE, RECEIPT_EST_STATE_TABLE, "receipt_est_rollup_event")
    if missing:
        connection.execute(f"UPDATE {RECEIPT_EST_STATE_TABLE} SET cursor=NULL,frontier=NULL WHERE singleton=1")


def _receipt_est_day_aggregate(money):
    """Return one full day of receipt and cost-basis measures."""
    dimensions = ','.join(RECEIPT_EST_DIMENSIONS)
    basis = ','.join(f"SUM(CASE WHEN {RECEIPT_BASIS_FILTER} THEN {money[column]} END)" for column in RECEIPT_EST_MONEY)
    return (f"SELECT {dimensions},SUM(CASE WHEN {RECEIPT_EST_FILTER} THEN COALESCE(est_chat_usd_nano,0) ELSE 0 END),"
            f"SUM(CASE WHEN {RECEIPT_EST_FILTER} THEN 1 ELSE 0 END),{basis},"
            f"SUM(CASE WHEN {RECEIPT_BASIS_FILTER} THEN 1 ELSE 0 END) "
            f"FROM spend_events WHERE day=? GROUP BY {dimensions}")


def _receipt_activity_day_aggregate(money, countable):
    """Aggregate the exact project and countable intent populations for a day."""
    return ("SELECT day,project_primary,intent,"
            "SUM(CASE WHEN is_meta=0 AND reconciled=0 THEN 1 ELSE 0 END),"
            f"SUM(CASE WHEN {countable} THEN {money['batch_usd']} END),"
            f"SUM(CASE WHEN {countable} THEN {money['realtime_usd']} END),"
            f"SUM(CASE WHEN {countable} THEN 1 ELSE 0 END) "
            "FROM spend_events WHERE day=? GROUP BY day,project_primary,intent")


def receipt_est_rollup_day_mismatch(connection, day, money, countable):
    """Compare all daily measures with the authoritative event snapshot."""
    day_bound = bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "="))
    expected = Counter(tuple(row) for row in connection.execute(_receipt_est_day_aggregate(money), (day_bound,)))
    cached = Counter(tuple(row) for row in connection.execute(f"SELECT * FROM {RECEIPT_EST_ROLLUP_TABLE} WHERE day=?", (day_bound,)))
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (RECEIPT_ACTIVITY_ROLLUP_TABLE,)).fetchone() is None:
        return True
    activity = Counter(tuple(row) for row in connection.execute(_receipt_activity_day_aggregate(money, countable), (day_bound,)))
    activity_cached = Counter(tuple(row) for row in connection.execute(f"SELECT * FROM {RECEIPT_ACTIVITY_ROLLUP_TABLE} WHERE day=?", (day_bound,)))
    return expected != cached or activity != activity_cached


def _rebuild_receipt_est_rollup_day(connection, day, money, countable):
    """Replace one day atomically with its dirty marker."""
    day_bound = bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "="))
    connection.execute(f"DELETE FROM {RECEIPT_EST_ROLLUP_TABLE} WHERE day=?", (day_bound,))
    connection.execute(f"INSERT INTO {RECEIPT_EST_ROLLUP_TABLE} {_receipt_est_day_aggregate(money)}", (day_bound,))
    connection.execute(f"DELETE FROM {RECEIPT_ACTIVITY_ROLLUP_TABLE} WHERE day=?", (day_bound,))
    connection.execute(f"INSERT INTO {RECEIPT_ACTIVITY_ROLLUP_TABLE} {_receipt_activity_day_aggregate(money, countable)}", (day_bound,))
    connection.execute(f"DELETE FROM {RECEIPT_EST_DIRTY_TABLE} WHERE day=?", (day_bound,))


def maintain_receipt_est_rollup(context, boundary, deadline, day_limit, progress=None):
    """Advance the closed-day backfill and repairs under the owner's budget."""
    return maintain_daily_projection(context, boundary, deadline, day_limit, _initialize_receipt_est_rollup,
                                     lambda connection, day, money: _rebuild_receipt_est_rollup_day(
                                         connection, day, money, context._COUNTABLE),
                                     RECEIPT_EST_STATE_TABLE, RECEIPT_EST_DIRTY_TABLE, progress,
                                     lock_settings=resolve_ledger_rollup_lock_settings())


def read_receipt_est_rollup(ledger, month_start, month_end, boundary, request_maintenance, *, basis=False, selected_project=None):
    """Read receipt groups on a pinned snapshot, bounding unready closed days individually."""
    connection = ledger._conn
    if selected_project is not None and not basis:
        from .ledger_project_est_rollup import read_project_est_rollup
        return read_project_est_rollup(connection, month_start, month_end, boundary, selected_project.strip().lower())
    ready = daily_projection_is_ready(connection, RECEIPT_EST_STATE_TABLE, RECEIPT_EST_DIRTY_TABLE, boundary)
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (RECEIPT_EST_ROLLUP_TABLE,)).fetchone() is None:
        ready = False
    rows = []
    if ready:
        rows.extend(connection.execute(
            f"SELECT * FROM {RECEIPT_EST_ROLLUP_TABLE} WHERE day>=? AND day<=? AND day<?",
            (bind_ledger_time_bound(normalize_ledger_time_bound(month_start, "month_start", ">=")),
             bind_ledger_time_bound(normalize_ledger_time_bound(month_end, "month_end", "<=")),
             bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<")))))
    elif not _receipt_scope_has_no_closed_days(connection, boundary):
        request_maintenance(ledger.db_path)
        day = date.fromisoformat(month_start)
        last_closed = min(date.fromisoformat(month_end), date.fromisoformat(boundary) - timedelta(days=1))
        query = _receipt_est_day_aggregate(ledger._daily_rollup_money_columns)
        try:
            state = connection.execute(f"SELECT cursor,frontier FROM {RECEIPT_EST_STATE_TABLE} WHERE singleton=1").fetchone()
            dirty = {row[0] for row in connection.execute(
                f"SELECT day FROM {RECEIPT_EST_DIRTY_TABLE} WHERE day>=? AND day<=?",
                (bind_ledger_time_bound(normalize_ledger_time_bound(month_start, "month_start", ">=")),
                 bind_ledger_time_bound(normalize_ledger_time_bound(last_closed.isoformat(), "last_closed", "<="))))}
        except sqlite3.OperationalError:
            state, dirty = None, set()
        while day <= last_closed:
            day_string = day.isoformat()
            day_bound = bind_ledger_time_bound(normalize_ledger_time_bound(day_string, "day", "="))
            covered = state and ((state[0] is not None and day_string <= state[0])
                                 or (state[1] is not None and day_string < state[1]))
            if covered and day_string not in dirty:
                rows.extend(connection.execute(f"SELECT * FROM {RECEIPT_EST_ROLLUP_TABLE} WHERE day=?", (day_bound,)))
            else:
                rows.extend(connection.execute(query, (day_bound,)))
            day += timedelta(days=1)
    live_query = _receipt_est_day_aggregate(ledger._daily_rollup_money_columns).replace(
        "WHERE day=?", "WHERE day>=? AND day<=?")
    rows.extend(connection.execute(live_query,
        (bind_ledger_time_bound(normalize_ledger_time_bound(max(month_start, boundary), "live_start", ">=")),
         bind_ledger_time_bound(normalize_ledger_time_bound(month_end, "month_end", "<=")))))
    if basis:
        totals = {}
        for row in rows:
            if not row[-1]:
                continue
            key = row[5]
            entry = totals.setdefault(key, {"nano": 0, "n": 0})
            entry["nano"] += sum(value or 0 for value in row[8:-1])
            entry["n"] += row[-1]
        return {(key or ""): {"cost": float(Decimal(totals[key]["nano"]) / NANO_USD_PER_USD),
                              "n": totals[key]["n"]}
                for key in sorted(totals, key=lambda item: (item is not None, item or ""))}
    totals = {}
    for row in rows:
        if row[7]:
            key = tuple(row[:5])
            totals[key] = totals.get(key, 0) + row[6]
    return [(*key, float(Decimal(value) / NANO_USD_PER_USD)) for key, value in totals.items()]


def read_receipt_activity_rollup(ledger, boundary, request_maintenance):
    """Read all-time project and intent groups, falling back one closed day at a time."""
    connection = ledger._conn
    ready = daily_projection_is_ready(connection, RECEIPT_EST_STATE_TABLE, RECEIPT_EST_DIRTY_TABLE, boundary)
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (RECEIPT_ACTIVITY_ROLLUP_TABLE,)).fetchone() is None:
        ready = False
        state_missing = True
    else:
        state_missing = False
    rows = []
    if ready:
        rows.extend(connection.execute(f"SELECT * FROM {RECEIPT_ACTIVITY_ROLLUP_TABLE} WHERE day>'' AND day<?", (bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<")),)))
    elif not _receipt_scope_has_no_closed_days(connection, boundary):
        request_maintenance(ledger.db_path)
        try:
            state = connection.execute(f"SELECT cursor,frontier FROM {RECEIPT_EST_STATE_TABLE} WHERE singleton=1").fetchone()
            dirty = {row[0] for row in connection.execute(f"SELECT day FROM {RECEIPT_EST_DIRTY_TABLE} WHERE day<?", (bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<")),))}
        except sqlite3.OperationalError:
            state, dirty = None, set()
        if state_missing:
            state = None
        query = _receipt_activity_day_aggregate(ledger._daily_rollup_money_columns, ledger._COUNTABLE)
        next_day = ""
        while True:
            candidate = connection.execute(
                "SELECT day FROM spend_events WHERE day>? AND day<? ORDER BY day LIMIT 1",
                (bind_ledger_time_bound(normalize_ledger_time_bound(next_day, "next_day", ">", precision="day_label")),
                 bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", "<")))).fetchone()
            if candidate is None:
                break
            day = candidate[0]
            day_bound = bind_ledger_time_bound(normalize_ledger_time_bound(day, "day", "="))
            next_day = day
            covered = state and ((state[0] is not None and day <= state[0])
                                 or (state[1] is not None and day < state[1]))
            if covered and day not in dirty:
                rows.extend(connection.execute(f"SELECT * FROM {RECEIPT_ACTIVITY_ROLLUP_TABLE} WHERE day=?", (day_bound,)))
            else:
                rows.extend(connection.execute(query, (day_bound,)))
    query = _receipt_activity_day_aggregate(ledger._daily_rollup_money_columns, ledger._COUNTABLE)
    rows.extend(connection.execute(query.replace("WHERE day=?", "WHERE (day>=? OR day='' OR day IS NULL)"), (bind_ledger_time_bound(normalize_ledger_time_bound(boundary, "boundary", ">=")),)))
    projects = set()
    totals = {}
    for day, project, intent, project_count, batch, realtime, count in rows:
        if project_count and project:
            projects.add(project)
        if count:
            key = (day, intent)
            value = totals.setdefault(key, [0, 0])
            value[0] += (batch or 0) + (realtime or 0)
            value[1] += count
    intents = {}
    # Preserve the former raw-intent grouping and its subsequent label mapping.
    for (day, intent), (amount, count) in sorted(totals.items(), key=lambda item: ((item[0][0] is not None, item[0][0] or ""), (item[0][1] is not None, item[0][1] or ""))):
        intents.setdefault(day, {})[intent or "(unlabelled)"] = {
            "cost": float(Decimal(amount) / NANO_USD_PER_USD), "calls": count}
    return sorted(projects), intents
