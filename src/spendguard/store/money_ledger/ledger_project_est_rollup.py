"""Project-indexed closed-day receipt estimate projection."""
from datetime import date, timedelta
from decimal import Decimal

from spendguard.store.reference_data import NANO_USD_PER_USD
# Resolve writer-owned settings here; projection contexts do not share a settings shape.
from .ledger_writer_accessors import resolve_ledger_rollup_lock_settings
from .ledger_project_spend_rollup import require_project_spend_coverage
from .ledger_push_rollup import (RECEIPT_EST_FILTER, ReceiptRollupNotReady,
                                 initialize_daily_projection_state, maintain_daily_projection)

PROJECT_EST_ROLLUP_TABLE = "spend_daily_project_est_rollup"
PROJECT_EST_SOURCE_TABLE = "spend_daily_project_est_sources"
PROJECT_EST_STATE_TABLE = "spend_daily_project_est_state"
PROJECT_EST_DIRTY_TABLE = "spend_daily_project_est_dirty"
PROJECT_EST_DIMENSIONS = ("source", "day", "org", "team", "project_primary")
PROJECT_EST_NORMALIZED_DIMENSIONS = ("source", "day", "org", "LOWER(TRIM(COALESCE(team,'')))", "LOWER(TRIM(COALESCE(project_primary,'')))")


def _initialize_project_est_rollup(connection, money):
    required = (PROJECT_EST_ROLLUP_TABLE, PROJECT_EST_SOURCE_TABLE, PROJECT_EST_STATE_TABLE, PROJECT_EST_DIRTY_TABLE)
    missing = any(connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                  is None for table in required)
    connection.execute(f"CREATE TABLE IF NOT EXISTS {PROJECT_EST_ROLLUP_TABLE} "
                       "(source,day,org,team,project_primary,est_nano)")
    connection.execute(f"CREATE TABLE IF NOT EXISTS {PROJECT_EST_SOURCE_TABLE} (day,source, PRIMARY KEY(day,source))")
    for column in ("project_primary", "team"):
        connection.execute(f"CREATE INDEX IF NOT EXISTS {PROJECT_EST_ROLLUP_TABLE}_{column}_day "
                           f"ON {PROJECT_EST_ROLLUP_TABLE}({column},day)")
    connection.execute(f"CREATE INDEX IF NOT EXISTS {PROJECT_EST_ROLLUP_TABLE}_day "
                       f"ON {PROJECT_EST_ROLLUP_TABLE}(day)")
    initialize_daily_projection_state(connection, PROJECT_EST_DIRTY_TABLE, PROJECT_EST_STATE_TABLE,
                                      "project_est_rollup_event")
    if missing:
        connection.execute(f"UPDATE {PROJECT_EST_STATE_TABLE} SET cursor=NULL,frontier=NULL WHERE singleton=1")


def _project_est_aggregate(predicate):
    dimensions = ','.join(PROJECT_EST_NORMALIZED_DIMENSIONS)
    return (f"SELECT {dimensions},SUM(COALESCE(est_chat_usd_nano,0)) FROM spend_events "
            f"WHERE {predicate} AND {RECEIPT_EST_FILTER} GROUP BY {dimensions}")


def _rebuild_project_est_day(connection, day, money):
    connection.execute(f"DELETE FROM {PROJECT_EST_ROLLUP_TABLE} WHERE day=?", (day,))
    connection.execute(f"INSERT INTO {PROJECT_EST_ROLLUP_TABLE} {_project_est_aggregate('day=?')}", (day,))
    connection.execute(f"DELETE FROM {PROJECT_EST_SOURCE_TABLE} WHERE day=?", (day,))
    connection.execute(f"INSERT INTO {PROJECT_EST_SOURCE_TABLE} SELECT day,source FROM spend_events "
                       f"WHERE day=? AND {RECEIPT_EST_FILTER} GROUP BY day,source", (day,))
    connection.execute(f"DELETE FROM {PROJECT_EST_DIRTY_TABLE} WHERE day=?", (day,))


def maintain_project_est_rollup(context, boundary, deadline, day_limit, progress=None):
    """Advance estimate backfill and correction repairs under the shared writer lease."""
    return maintain_daily_projection(context, boundary, deadline, day_limit, _initialize_project_est_rollup,
                                     _rebuild_project_est_day, PROJECT_EST_STATE_TABLE, PROJECT_EST_DIRTY_TABLE,
                                     progress, lock_settings=resolve_ledger_rollup_lock_settings())


def read_project_est_rollup(connection, since, until, boundary, project=None):
    """Read closed project cells and a time-indexed open-day source range."""
    require_project_spend_coverage(connection, boundary, since=since, until=until,
                                   table=PROJECT_EST_ROLLUP_TABLE, state_table=PROJECT_EST_STATE_TABLE,
                                   dirty_table=PROJECT_EST_DIRTY_TABLE, label="project estimate")
    dimensions = ','.join(PROJECT_EST_DIMENSIONS)
    closed_query = (f"SELECT {dimensions},est_nano FROM {PROJECT_EST_ROLLUP_TABLE} "
                    "WHERE day>=? AND day<=? AND day<?")
    bounds = (since, until, boundary)
    if since >= boundary:
        closed = []
    elif project is None:
        closed = connection.execute(closed_query, bounds).fetchall()
    else:
        for column in ("project_primary", "team"):
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                                      (f"{PROJECT_EST_ROLLUP_TABLE}_{column}_day",)).fetchone():
                raise ReceiptRollupNotReady(f"project estimate index pending at boundary {boundary}")
        closed = connection.execute(closed_query + " AND project_primary=?", (*bounds, project)).fetchall()
        closed.extend(connection.execute(closed_query + " AND team=? AND project_primary!=?",
                                         (*bounds, project, project)))
    tomorrow = (date.fromisoformat(boundary) + timedelta(days=1)).isoformat()
    live_predicate = "day>=? AND day<? AND day>=? AND day<=?"
    live_bounds = (boundary, tomorrow, since, until)
    if project is not None:
        live_predicate += " AND (LOWER(TRIM(COALESCE(team,'')))=? OR LOWER(TRIM(COALESCE(project_primary,'')))=?)"
        live_bounds += (project, project)
    live = connection.execute(_project_est_aggregate(live_predicate), live_bounds).fetchall()
    return [(*row[:5], float(Decimal(row[5]) / NANO_USD_PER_USD)) for row in (*closed, *live)]


def read_project_estimate_sources(connection, since, until, boundary):
    """Find authoritative sources without reading other projects' estimate cells."""
    require_project_spend_coverage(connection, boundary, since=since, until=until,
                                   table=PROJECT_EST_SOURCE_TABLE, state_table=PROJECT_EST_STATE_TABLE,
                                   dirty_table=PROJECT_EST_DIRTY_TABLE, label="project estimate")
    sources = ({row[0] for row in connection.execute(
        f"SELECT DISTINCT source FROM {PROJECT_EST_SOURCE_TABLE} WHERE day>=? AND day<=? AND day<?",
        (since, until, boundary))} if since < boundary else set())
    tomorrow = (date.fromisoformat(boundary) + timedelta(days=1)).isoformat()
    sources.update(row[0] for row in connection.execute(
        f"SELECT DISTINCT source FROM spend_events WHERE day>=? AND day<? AND day>=? AND day<=? AND {RECEIPT_EST_FILTER}",
        (boundary, tomorrow, since, until)))
    return sources
