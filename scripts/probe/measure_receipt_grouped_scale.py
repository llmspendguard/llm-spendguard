"""Measure a grouped snapshot and compare every project against a raw SQL oracle.

Use only a disposable, already-backfilled synthetic home. Set HOME,
SPENDGUARD_HOME, PYTHONUSERBASE and PYTHONPATH before starting Python.
The fixture may include both closed and current days.
"""
import argparse
import cProfile
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import pstats
import sys
import time

PARITY_PROGRESS_INTERVAL = 100
RECEIPT_PROFILE_TOP_FUNCTIONS = 15
RECEIPT_WEEK_LOOKBACK_DAYS = 6
RECEIPT_ATTEMPT_WALL_CLOCK_ALLOWANCE_SECONDS = 0.25


def measure_receipt_publication_attempts(refresh, deadline):
    """Require every real refresh attempt to meet the wall-clock budget."""
    attempts = []
    while True:
        started = time.monotonic()
        snapshot = refresh(deadline_s=deadline)
        elapsed = time.monotonic() - started
        attempts.append(elapsed)
        if elapsed > deadline + RECEIPT_ATTEMPT_WALL_CLOCK_ALLOWANCE_SECONDS:
            raise AssertionError(f'receipt attempt took {elapsed:.3f}s with a {deadline:.3f}s budget')
        if snapshot.get('status') != 'deferred':
            if not snapshot.get('as_of'):
                raise AssertionError(f'receipt did not publish: {snapshot}')
            return snapshot, attempts
        if snapshot.get('reason') not in (None, 'generation_changed', 'deadline'):
            raise RuntimeError(f'snapshot deferred unexpectedly: {snapshot}')


def profile_receipt_scale_build(build, destination):
    """Capture the cumulative build profile without changing its result."""
    profiler = cProfile.Profile()
    result = profiler.runcall(build)
    with destination.open('w') as output:
        pstats.Stats(profiler, stream=output).sort_stats('cumulative').print_stats(RECEIPT_PROFILE_TOP_FUNCTIONS)
    return result

def receipt_raw_ledger_reference_tallies(projects):
    """Compute fixture expectations from the test oracle's raw SQL only."""
    import importlib.util
    from spendguard.store import configuration
    from datetime import timedelta
    oracle_path = Path(__file__).resolve().parents[2] / 'tests' / '_receipt_sql_oracle.py'
    spec = importlib.util.spec_from_file_location('receipt_sql_oracle', oracle_path)
    oracle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(oracle)
    today = datetime.now(timezone.utc).date()
    windows = {'today': today.isoformat(), 'week': (today - timedelta(days=RECEIPT_WEEK_LOOKBACK_DAYS)).isoformat(),
               'month': today.replace(day=1).isoformat()}
    with configuration.open_ledger_connection(configuration.db_path()) as connection:
        plan = os.environ.get('SPENDGUARD_PLAN_USD')
        has_estimates = connection.execute(
            'SELECT EXISTS(SELECT 1 FROM spend_events WHERE est_chat_usd IS NOT NULL AND billed=0)'
        ).fetchone()[0]
        if has_estimates and not plan:
            raise ValueError('set SPENDGUARD_PLAN_USD explicitly for estimate parity')
        return oracle.sql_receipt_fixture_tallies(connection, projects, windows,
                                                   plan_usd=float(plan) if plan else 0.0,
                                                   plan_assumed=not bool(plan))


def compare_receipt_project_tallies(grouped, legacy_tally):
    """Visit every grouped project and return every exact mismatch."""
    from spendguard.analyze.spend_reporting.receipt_tally import receipt_project_failure_payload
    from spendguard.store.money_ledger import ReceiptRollupNotReady
    from spendguard.store.spend_search import LedgerQueryDeadline, LedgerReadTimeout
    mismatches = []
    for index, (project, value) in enumerate(grouped.items(), 1):
        try:
            legacy = legacy_tally(project)
        except (LedgerQueryDeadline, LedgerReadTimeout, ReceiptRollupNotReady):
            raise
        except Exception as error:
            legacy = receipt_project_failure_payload(error)
        if value != legacy:
            mismatches.append(project)
        if index % PARITY_PROGRESS_INTERVAL == 0:
            print(f'parity {index}/{len(grouped)} mismatches={len(mismatches)}', file=sys.stderr, flush=True)
    return mismatches


def complete_receipt_scale_project_tallies(grouped, projects, grouped_tally):
    """Include fixture projects outside the receipt inventory in parity checks."""
    extra = projects - grouped.keys()
    supplemental = grouped_tally(extra) if extra else {}
    if supplemental.keys() != extra:
        raise RuntimeError('grouped tally omitted fixture projects')
    return {**grouped, **supplemental}


def receipt_scale_parity_shard(projects, shard_count, shard_index):
    """Select a deterministic, disjoint share of the complete project inventory."""
    if shard_count <= 0 or not 0 <= shard_index < shard_count:
        raise ValueError('invalid shard count or index')
    return {name: projects[name] for index, name in enumerate(sorted(projects))
            if index % shard_count == shard_index}


def aggregate_receipt_scale_shards(reports):
    """Require a complete compatible shard set before reporting parity."""
    if not reports:
        raise ValueError('no shard reports')
    if any(report.get('status') != 'complete' for report in reports):
        raise ValueError('incomplete shard report')
    first = reports[0]
    shared = ('project_digest', 'fixture_projects', 'parity_projects_total', 'shard_count')
    if any(any(report[key] != first[key] for key in shared) for report in reports):
        raise ValueError('incompatible shard reports')
    if {report['shard_index'] for report in reports} != set(range(first['shard_count'])) or len(reports) != first['shard_count']:
        raise ValueError('missing or duplicated shard reports')
    count = sum(report['parity_projects'] for report in reports)
    if count != first['parity_projects_total']:
        raise ValueError('shards do not cover the project inventory')
    if any(report['parity_projects'] != len(range(report['shard_index'], count, first['shard_count']))
           for report in reports):
        raise ValueError('incorrect project count for shard')
    return {'parity_projects': count, 'fixture_projects': first['fixture_projects'],
            'project_digest': first['project_digest'],
            'mismatches': [name for report in reports for name in report['mismatches']]}


def make_timed_receipt_project_detail_reader(original, timings):
    """Preserve the reader's complete call signature while timing each query."""
    def timed_project_detail_read(*args, **kwargs):
        started_read = time.monotonic()
        try:
            return original(*args, **kwargs)
        finally:
            timings.append(time.monotonic() - started_read)
    return timed_project_detail_read


def measure_receipt_grouped_scale(deadline, expected_projects, shard_count=1, shard_index=0, report_path=None,
                                  profile_path=None, profile_only=False):
    """Measure full publication, its grouped cells, and complete tally parity."""
    from spendguard.store import configuration as config
    from spendguard.store.money_ledger import require_ready_receipt_rollups
    from spendguard.store.money_ledger.ledger import SpendLedger
    from spendguard.analyze.spend_reporting.receipt_snapshot_materializer import refresh_receipt_render_snapshot
    from spendguard.analyze.spend_reporting.receipt_tally import (
        _receipt_aggregate_cache_path, _windows, receipt_grouped_project_tallies)
    from spendguard.store.money_ledger.ledger_project_spend_rollup import PROJECT_SPEND_ROLLUP_TABLE

    with config.open_ledger_connection(config.db_path()) as connection:
        rows = connection.execute('SELECT DISTINCT day, project_primary FROM spend_events').fetchall()
        legacy_projects = {row[0] for row in connection.execute(
            'SELECT DISTINCT project_primary FROM spend_events WHERE is_meta=0 AND reconciled=0') if row[0]}
    days = {day for day, _project in rows if day}
    projects = {project for _day, project in rows if project}
    if len(projects) != expected_projects:
        raise ValueError(f'expected {expected_projects} projects, found {len(projects)}')
    today = datetime.now(timezone.utc).date().isoformat()
    with config.open_ledger_connection(config.db_path()) as connection:
        started = time.monotonic()
        grouped_rows = connection.execute(
            f'SELECT project_primary, SUM(event_count) FROM {PROJECT_SPEND_ROLLUP_TABLE} '
            'WHERE day>=? AND day<? GROUP BY project_primary', (min(_windows()), today)).fetchall()
        grouped_query_seconds = time.monotonic() - started
    cache_path = _receipt_aggregate_cache_path()
    partial_path = cache_path.with_name(cache_path.name + '.partial')
    if partial_path.exists():
        raise RuntimeError('remove the synthetic partial cache before measuring a full build')
    project_detail_seconds = []
    original_detail_read = SpendLedger.receipt_all_project_detail_rows

    SpendLedger.receipt_all_project_detail_rows = make_timed_receipt_project_detail_reader(
        original_detail_read, project_detail_seconds)
    started = time.monotonic()
    try:
        def build():
            return measure_receipt_publication_attempts(refresh_receipt_render_snapshot, deadline)
        result, attempt_seconds = profile_receipt_scale_build(build, profile_path) if profile_path else build()
    finally:
        SpendLedger.receipt_all_project_detail_rows = original_detail_read
    build_seconds = time.monotonic() - started
    print(f'wall-clock max_attempt={max(attempt_seconds):.3f}s ticks={len(attempt_seconds)} '
          f'total_work={sum(attempt_seconds):.3f}s', flush=True)
    if result.get('status') == 'deferred':
        raise RuntimeError(f'snapshot did not finish: {result}')
    grouped = result['project_tallies']
    legacy_projects.update(cell.get('project') for cell in result['est_cells'] if cell.get('project'))
    if isinstance(result['project'], str) and result['project']:
        legacy_projects.add(result['project'])
    if grouped.keys() != legacy_projects:
        raise RuntimeError('snapshot project inventory differs from legacy receipt inventory')
    with require_ready_receipt_rollups():
        parity_tallies = complete_receipt_scale_project_tallies(grouped, projects, receipt_grouped_project_tallies)
    project_digest = hashlib.sha256(json.dumps(sorted(parity_tallies), ensure_ascii=False).encode()).hexdigest()
    shard = receipt_scale_parity_shard(parity_tallies, shard_count, shard_index)
    report = {'fixture_projects': len(projects), 'snapshot_projects': len(grouped),
              'closed_days': len([day for day in days if day < today]),
              'active_days': len([day for day in days if day >= today]),
              'grouped_query_seconds': grouped_query_seconds, 'grouped_query_projects': len(grouped_rows),
              'build_seconds': build_seconds, 'attempt_seconds': attempt_seconds, 'cell_seconds': result['cell_seconds'],
              'project_detail_pass_seconds': project_detail_seconds, 'project_digest': project_digest,
              'parity_projects_total': len(parity_tallies), 'shard_count': shard_count,
              'shard_index': shard_index, 'parity_projects': len(shard), 'status': 'parity_pending'}
    print(json.dumps(report, default=str), flush=True)
    if report_path:
        report_path.write_text(json.dumps(report, default=str) + '\n')
    if profile_only:
        return report
    start_parity = time.monotonic()
    reference = receipt_raw_ledger_reference_tallies(parity_tallies.keys())
    if not any((value['api']['month'] or 0) > 0 for value in reference.values()):
        raise RuntimeError('fixture has no nonzero API spend in the receipt window')
    if any('error' in value for value in parity_tallies.values()):
        raise RuntimeError('fixture produced refused or failed project cells')
    mismatches = compare_receipt_project_tallies(shard, reference.__getitem__)
    report.update(parity_seconds=time.monotonic() - start_parity, mismatches=mismatches, status='complete')
    if report_path:
        report_path.write_text(json.dumps(report, default=str) + '\n')
    return report


def run_receipt_grouped_scale_measurement():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path)
    parser.add_argument('--deadline', type=float)
    parser.add_argument('--projects', type=int)
    parser.add_argument('--shard-count', type=int, default=1)
    parser.add_argument('--shard-index', type=int, default=0)
    parser.add_argument('--report', type=Path)
    parser.add_argument('--profile', type=Path, help='write the top cumulative build profile')
    parser.add_argument('--profile-only', action='store_true', help='stop before raw SQL parity measurement')
    parser.add_argument('--aggregate', nargs='+', type=Path)
    arguments = parser.parse_args()
    if arguments.aggregate:
        reports = [json.loads(path.read_text()) for path in arguments.aggregate]
        result = aggregate_receipt_scale_shards(reports)
        print(json.dumps(result), flush=True)
        if result['mismatches']:
            raise SystemExit(1)
        return
    if arguments.home is None or arguments.deadline is None or arguments.projects is None:
        parser.error('--home, --deadline and --projects are required for measurement')
    if Path(os.environ['SPENDGUARD_HOME']).resolve() != arguments.home.resolve():
        raise ValueError('SPENDGUARD_HOME must match --home before Python starts')
    if arguments.deadline <= 0 or arguments.projects <= 0:
        raise ValueError('deadline and project count must be positive')
    result = measure_receipt_grouped_scale(arguments.deadline, arguments.projects,
                                           arguments.shard_count, arguments.shard_index, arguments.report,
                                           arguments.profile, arguments.profile_only)
    print(json.dumps(result, default=str), flush=True)
    if result.get('mismatches'):
        raise SystemExit(1)


if __name__ == '__main__':
    run_receipt_grouped_scale_measurement()
