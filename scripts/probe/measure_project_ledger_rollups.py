"""Measure backfill, receipt rendering, and exact project/day ledger parity.

Run with HOME, SPENDGUARD_HOME, PYTHONUSERBASE and PYTHONPATH set before Python
starts. The target home must be a disposable synthetic ledger.
"""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import statistics
import time

MILLISECONDS_PER_SECOND = 1000
PROGRESS_INTERVAL_TICKS = 20


def read_project_measurement_dimensions(connection, expected_projects, expected_days):
    """Read and validate the synthetic ledger's complete closed-day grid."""
    rows = connection.execute('SELECT DISTINCT day, project_primary FROM spend_events')
    days, projects = set(), set()
    for day, project in rows:
        days.add(day)
        projects.add(project)
    if len(days) != expected_days or len(projects) != expected_projects:
        raise ValueError(f'dimension mismatch: {len(days)} days, {len(projects)} projects')
    if any(day >= datetime.now(timezone.utc).date().isoformat() for day in days):
        raise ValueError('all fixture days must be closed in UTC')
    return sorted(days), sorted(projects)


def measure_project_rollup_backfill(path, deadline):
    """Invoke the background owner's bounded backfill until it completes."""
    from spendguard.store.money_ledger.ledger import maintain_closed_day_rollups

    start, ticks = time.monotonic(), 0
    while True:
        result = maintain_closed_day_rollups(path, deadline_at=time.monotonic() + deadline)
        ticks += 1
        if result['status'] == 'complete' or result.get('receipt_backfill_complete'):
            return {'ticks': ticks, 'seconds': time.monotonic() - start, 'last': result}
        if ticks % PROGRESS_INTERVAL_TICKS == 0:
            print(json.dumps({'ticks': ticks, 'seconds': time.monotonic() - start,
                              'last': result}), flush=True)


def measure_project_receipt_render(connection, expected_projects, expected_days, deadline):
    """Time each synthetic project's tally and the complete snapshot refresh."""
    import spendguard.analyze.spend_reporting.receipt_snapshot_materializer as materializer

    _, projects = read_project_measurement_dimensions(connection, expected_projects, expected_days)
    projects = set(projects)
    durations = {}
    original_tally = materializer.tally

    def time_project_receipt_tally(*positional, **keywords):
        start = time.monotonic()
        try:
            return original_tally(*positional, **keywords)
        finally:
            if keywords.get('project'):
                durations[keywords['project']] = time.monotonic() - start

    materializer.tally = time_project_receipt_tally
    start, attempts = time.monotonic(), 0
    try:
        while True:
            attempts += 1
            result = materializer.refresh_receipt_render_snapshot(deadline_s=deadline)
            if result.get('status') != 'deferred':
                break
            if result.get('reason') == 'generation_changed':
                durations.clear()
    finally:
        materializer.tally = original_tally
    elapsed = time.monotonic() - start
    values = [duration for project, duration in durations.items() if project in projects]
    errors = {name: value for name, value in result.get('project_tallies', {}).items()
              if isinstance(value, dict) and 'error' in value}
    if len(values) != expected_projects or errors:
        raise RuntimeError(f'incomplete render: {len(values)} timed projects, errors: {errors}')
    return {'projects': len(values), 'additional_projects': len(durations.keys() - projects),
            'attempts': attempts, 'median_ms': statistics.median(values) * MILLISECONDS_PER_SECOND,
            'max_ms': max(values) * MILLISECONDS_PER_SECOND,
            'cell_total_ms': sum(values) * MILLISECONDS_PER_SECOND,
            'slowest_project': max(projects, key=durations.__getitem__), 'render_seconds': elapsed}


def compare_project_rollup_ledger(connection, writer, expected_projects, expected_days):
    """Compare all closed project/day cells to a full exact source ledger scan."""
    from spendguard.store.money_ledger import ledger
    from spendguard.store.money_ledger.ledger_receipt_est_rollup import require_ready_receipt_rollups
    from spendguard.store.reference_data import NANO_USD_PER_USD
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_incomplete_call_settlements

    start = time.monotonic()
    days, projects = read_project_measurement_dimensions(connection, expected_projects, expected_days)
    categories = (
        (ledger.LLM_USD_COLS, writer._COUNTABLE, {}),
        (('external_usd',), writer._LIVE_FILTER + ' AND ' + writer._NOT_UNPRICED, {'is_meta': 0}),
        (ledger.LLM_USD_COLS, 'COALESCE(is_meta,0)=1 AND ' + writer._NOT_VOID, {}),
    )
    columns = (*ledger.LLM_USD_COLS, 'external_usd')
    expressions = ','.join(ledger.spend_event_nano_expression(column) for column in columns)
    conditions = (writer._COUNTABLE, writer._LIVE_FILTER + ' AND ' + writer._NOT_UNPRICED
                  + ' AND is_meta=0', 'COALESCE(is_meta,0)=1 AND ' + writer._NOT_VOID)
    predicates = ','.join(f'CASE WHEN ({condition}) THEN 1 ELSE 0 END' for condition in conditions)
    expected = defaultdict(Decimal)
    category_counts = [0] * len(categories)
    events = 0
    for row in connection.execute(f'SELECT day,project_primary,{expressions},{predicates} FROM spend_events'):
        day, project = row[:2]
        values, flags = row[2:-len(categories)], row[-len(categories):]
        llm = sum((ledger.spend_event_nano_sum_to_decimal(int(value))
                   for value in values[:-1] if value is not None), Decimal(0))
        external = ledger.spend_event_nano_sum_to_decimal(int(values[-1])) if values[-1] is not None else Decimal(0)
        for category, amount in enumerate((llm, external, llm)):
            if flags[category]:
                expected[category, day, project] += amount
                category_counts[category] += 1
        events += 1
    settlements = {}
    for day, project, count, floor in connection.execute(
        'SELECT substr(ts,1,10),project,COUNT(*),SUM(COALESCE(input_cost_floor_nano,0)) '
        'FROM calls WHERE settlement_complete=0 GROUP BY substr(ts,1,10),project'
    ):
        settlements[day, project] = (count, Decimal(floor) / Decimal(NANO_USD_PER_USD))
    cumulative_settlements = {}
    for project in projects:
        cumulative_count, cumulative_floor = 0, Decimal(0)
        for day in reversed(days):
            count, floor = settlements.get((day, project), (0, Decimal(0)))
            cumulative_count += count
            cumulative_floor += floor
            cumulative_settlements[day, project] = (cumulative_count, cumulative_floor)
    mismatches = 0
    with require_ready_receipt_rollups():
        for day in days:
            for project in projects:
                for category, (columns, predicate, scope) in enumerate(categories):
                    actual = Decimal(writer._cat_dec(columns, predicate, since=day, until=day,
                                                     where={'project_primary': project, **scope}))
                    mismatches += actual != expected[category, day, project]
                count, floor = connection.execute(
                    'SELECT SUM(n),SUM(floor) FROM receipt_daily_settlement_rollup WHERE day=? AND project=?',
                    (day, project),
                ).fetchone()
                actual_settlement = (count or 0, Decimal(floor or 0) / Decimal(NANO_USD_PER_USD))
                mismatches += actual_settlement != settlements.get((day, project), (0, Decimal(0)))
                expected_count, expected_floor = cumulative_settlements[day, project]
                receipt_settlement = resolve_read_incomplete_call_settlements(since=day, project=project, path=writer.db_path)
                actual_floor = receipt_settlement["input_cost_floor"]
                mismatches += receipt_settlement["n"] != expected_count
                mismatches += (Decimal(str(actual_floor)) if actual_floor is not None else Decimal(0)) != (
                    Decimal(str(float(expected_floor))) if expected_count else Decimal(0))
    return {'events': events, 'days': len(days), 'projects': len(projects),
            'spend_comparisons': len(days) * len(projects) * len(categories),
            'settlement_comparisons': len(days) * len(projects), 'category_counts': category_counts,
            'incomplete_calls': sum(value[0] for value in settlements.values()),
            'mismatches': mismatches, 'seconds': time.monotonic() - start}


def parse_project_rollup_measurement_arguments():
    """Parse the scratch ledger and measurement settings."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', required=True, type=Path)
    parser.add_argument('--phase', required=True, choices=('backfill', 'render', 'parity'))
    parser.add_argument('--deadline', required=True, type=float)
    parser.add_argument('--projects', required=True, type=int)
    parser.add_argument('--days', required=True, type=int)
    return parser.parse_args()


def run_project_rollup_measurement():
    """Run the requested phase against the explicitly selected scratch home."""
    arguments = parse_project_rollup_measurement_arguments()
    if Path(os.environ['SPENDGUARD_HOME']).resolve() != arguments.home.resolve():
        raise ValueError('SPENDGUARD_HOME must match --home before Python starts')
    if min(arguments.deadline, arguments.projects, arguments.days) <= 0:
        raise ValueError('deadline and dimension counts must be positive')
    from spendguard.store import configuration as config
    from spendguard.store.money_ledger import ledger

    if arguments.phase == 'backfill':
        result = measure_project_rollup_backfill(config.db_path(), arguments.deadline)
    else:
        connection = (sqlite3.connect(config.db_path()) if arguments.phase == 'parity'
                      else config.open_ledger_connection(config.db_path()))
        try:
            if arguments.phase == 'render':
                result = measure_project_receipt_render(connection, arguments.projects, arguments.days,
                                                        arguments.deadline)
            else:
                writer = ledger.SpendLedger(config.db_path(), owned_connection=connection)
                result = compare_project_rollup_ledger(connection, writer, arguments.projects, arguments.days)
        finally:
            connection.close()
    print(json.dumps(result, default=str), flush=True)
    if result.get('mismatches'):
        raise SystemExit(1)


if __name__ == '__main__':
    run_project_rollup_measurement()
