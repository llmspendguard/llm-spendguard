"""Background-maintained daily receipt estimates and basis measures."""
from collections import Counter

from spendguard.store.reference_data import NANO_USD_PER_USD
from .ledger_push_rollup import daily_projection_is_ready, initialize_daily_projection_state, maintain_daily_projection

RECEIPT_EST_ROLLUP_TABLE = "spend_daily_receipt_est_rollup"
RECEIPT_EST_DIRTY_TABLE = "spend_daily_receipt_est_dirty"
RECEIPT_EST_STATE_TABLE = "spend_daily_receipt_est_state"
RECEIPT_EST_DIMENSIONS = ("source", "day", "org", "team", "project_primary", "cost_basis")
RECEIPT_EST_MONEY = ("batch_usd", "realtime_usd", "est_chat_usd", "remote_compute_usd", "subscription_usd", "external_usd")
RECEIPT_EST_FILTER = "est_chat_usd IS NOT NULL AND billed = 0 AND COALESCE(is_meta,0)=0 AND COALESCE(status,'') NOT IN ('void','reversed')"
RECEIPT_BASIS_FILTER = "is_meta=0 AND reconciled=0 AND COALESCE(status,'') NOT IN ('void','reversed') AND COALESCE(cost_basis,'') != 'unpriced'"


def _initialize_receipt_est_rollup(connection, money):
    """Install the projection and its transactionally maintained dirty stream."""
    required = (RECEIPT_EST_ROLLUP_TABLE, RECEIPT_EST_DIRTY_TABLE, RECEIPT_EST_STATE_TABLE)
    missing = any(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                     (table,)).fetchone() is None for table in required)
    dimensions = ','.join(RECEIPT_EST_DIMENSIONS)
    measures = ','.join(f"basis_{money[column]}" for column in RECEIPT_EST_MONEY)
    connection.execute(f"CREATE TABLE IF NOT EXISTS {RECEIPT_EST_ROLLUP_TABLE} ({dimensions},est_nano,est_count INTEGER,{measures},basis_count INTEGER)")
    connection.execute(f"CREATE INDEX IF NOT EXISTS {RECEIPT_EST_ROLLUP_TABLE}_day ON {RECEIPT_EST_ROLLUP_TABLE}(day)")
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


def receipt_est_rollup_day_mismatch(connection, day, money):
    """Compare all daily measures with the authoritative event snapshot."""
    expected = Counter(tuple(row) for row in connection.execute(_receipt_est_day_aggregate(money), (day,)))
    cached = Counter(tuple(row) for row in connection.execute(f"SELECT * FROM {RECEIPT_EST_ROLLUP_TABLE} WHERE day=?", (day,)))
    return expected != cached


def _rebuild_receipt_est_rollup_day(connection, day, money):
    """Replace one day atomically with its dirty marker."""
    connection.execute(f"DELETE FROM {RECEIPT_EST_ROLLUP_TABLE} WHERE day=?", (day,))
    connection.execute(f"INSERT INTO {RECEIPT_EST_ROLLUP_TABLE} {_receipt_est_day_aggregate(money)}", (day,))
    connection.execute(f"DELETE FROM {RECEIPT_EST_DIRTY_TABLE} WHERE day=?", (day,))


def maintain_receipt_est_rollup(context, boundary, deadline, day_limit):
    """Advance the closed-day backfill and repairs under the owner's budget."""
    return maintain_daily_projection(context, boundary, deadline, day_limit, _initialize_receipt_est_rollup,
                                     _rebuild_receipt_est_rollup_day, RECEIPT_EST_STATE_TABLE, RECEIPT_EST_DIRTY_TABLE)


def read_receipt_est_rollup(ledger, month_start, month_end, boundary, request_maintenance):
    """Return receipt estimate groups for an inclusive date window on a pinned snapshot."""
    connection = ledger._conn
    ready = daily_projection_is_ready(connection, RECEIPT_EST_STATE_TABLE, RECEIPT_EST_DIRTY_TABLE, boundary)
    if not ready:
        request_maintenance(ledger.db_path)
        if connection.execute("SELECT day FROM spend_events WHERE day>=? AND day<=? AND day<? LIMIT 1", (month_start, month_end, boundary)).fetchone():
            raise RuntimeError('daily receipt estimate rollup is awaiting background maintenance')
    dimensions = ','.join(RECEIPT_EST_DIMENSIONS[:-1])
    closed = (connection.execute(f"SELECT {dimensions},SUM(est_nano)/{NANO_USD_PER_USD}.0 FROM {RECEIPT_EST_ROLLUP_TABLE} WHERE day>=? AND day<=? AND day<? AND est_count>0 GROUP BY {dimensions}", (month_start, month_end, boundary)).fetchall() if ready else ())
    live = connection.execute(f"SELECT {dimensions},SUM(COALESCE(est_chat_usd_nano,0))/{NANO_USD_PER_USD}.0 FROM spend_events WHERE day>=? AND day<=? AND day>=? AND {RECEIPT_EST_FILTER} GROUP BY {dimensions}", (month_start, month_end, boundary)).fetchall()
    return [tuple(row) for row in (*closed, *live)]
