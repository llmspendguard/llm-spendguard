"""Measure a grouped snapshot and compare every project against its legacy tally.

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


def profile_receipt_scale_build(build, destination):
    """Capture the cumulative build profile without changing its result."""
    profiler = cProfile.Profile()
    result = profiler.runcall(build)
    with destination.open('w') as output:
        pstats.Stats(profiler, stream=output).sort_stats('cumulative').print_stats(RECEIPT_PROFILE_TOP_FUNCTIONS)
    return result

def receipt_raw_ledger_project_measures(projects, windows):
    """Aggregate the raw event and call tables without reading receipt projections."""
    from collections import defaultdict
    from decimal import Decimal
    from spendguard.store import configuration
    from spendguard.store.money_ledger.ledger import spend_event_nano_expression
    from spendguard.store.reference_data import NANO_USD_PER_USD
    from spendguard.manage.admission.admission_accessors import _RECONCILED

    values = defaultdict(lambda: {name: [0, 0, 0, 0] for name in windows})
    tokens = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))
    settlements = defaultdict(lambda: {name: [0, None] for name in windows})
    money = [spend_event_nano_expression(name) for name in ('batch_usd', 'realtime_usd')]
    sql = ('SELECT project_primary,day,is_meta,reconciled,status,cost_basis,recon_marker,'
           + ','.join(money) + ',in_tok,cache_read_tok,cache_write_tok FROM spend_events WHERE day>=?')
    with configuration.open_ledger_connection(configuration.db_path()) as connection:
        for project, day, meta, reconciled, status, basis, marker, batch, realtime, *counts in connection.execute(
                sql, (min(windows.values()),)):
            if status in ('void', 'reversed'):
                continue
            amount = int(batch or 0) + int(realtime or 0)
            for window, start in windows.items():
                if day < start:
                    continue
                target = values[project][window]
                if not meta and not reconciled and basis != 'reconstructed':
                    target[0] += amount
                if not meta and reconciled == 1 and marker == _RECONCILED:
                    target[1 if amount > 0 else 2] += amount
                    target[3] += 1
            if day >= windows['month'] and not reconciled:
                daily = tokens[project][day]
                for index, count in enumerate(counts):
                    daily[index] = None if daily[index] is None or count is None else daily[index] + count
        columns = {row[1] for row in connection.execute('PRAGMA table_info(calls)')}
        if 'settlement_complete' in columns:
            floor = ('input_cost_floor_nano' if 'input_cost_floor_nano' in columns else
                     'input_cost_floor' if 'input_cost_floor' in columns else None)
            if floor:
                for project, timestamp, amount in connection.execute(
                        f'SELECT project,ts,{floor} FROM calls WHERE settlement_complete=0 AND ts>=?',
                        (min(windows.values()),)):
                    for window, start in windows.items():
                        if timestamp >= start:
                            target = settlements[project][window]
                            target[0] += 1
                            if floor == 'input_cost_floor_nano':
                                amount = amount or 0
                            if amount is not None:
                                target[1] = (target[1] or 0) + amount
                if floor == 'input_cost_floor_nano':
                    for per_window in settlements.values():
                        for target in per_window.values():
                            if target[1] is not None:
                                target[1] /= NANO_USD_PER_USD
    result = {}
    for project in projects:
        normalized = project.strip().lower()
        converted = {name: [float(Decimal(value) / NANO_USD_PER_USD) for value in data[:3]] + [data[3]]
                     for name, data in values[normalized].items()}
        api = {name: data[0] for name, data in converted.items()}
        splits = {name: {'reconciled_provider': data[1], 'over_attribution': abs(data[2]),
                         'reconciliation_count': data[3], 'gate_recorded': data[0],
                         'api_total': data[0] + data[1] - abs(data[2])}
                  for name, data in converted.items()}
        totals = [sum(int(day[index] or 0) for day in tokens[normalized].values()) for index in range(3)]
        total = sum(totals)
        cache = {'cache_read_tok': totals[1], 'cache_write_tok': totals[2], 'input_tok': total,
                 'cache_read_share': totals[1] / total if total else 0.0,
                 'cache_write_share': totals[2] / total if total else 0.0}
        coverage = {name: {'n': data[0], 'input_cost_floor': data[1]}
                    for name, data in settlements[project].items()}
        result[project] = {'api': api, 'provenance': {'api_provenance': splits}
                           if any(data[3] for data in converted.values()) else {},
                           'input_cache': cache, 'settlements': coverage}
    return result


def receipt_raw_ledger_estimate_rows(since, until):
    """Aggregate raw subscription estimates by their source and attribution."""
    from decimal import Decimal
    from spendguard.store import configuration
    from spendguard.store.reference_data import NANO_USD_PER_USD
    with configuration.open_ledger_connection(configuration.db_path()) as connection:
        rows = connection.execute(
            "SELECT source,day,org,team,project_primary,SUM(COALESCE(est_chat_usd_nano,0)) "
            "FROM spend_events WHERE day>=? AND day<=? AND est_chat_usd IS NOT NULL AND billed=0 "
            "AND COALESCE(is_meta,0)=0 AND COALESCE(status,'') NOT IN ('void','reversed') "
            "GROUP BY source,day,org,team,project_primary", (since, until)).fetchall()
    return [(*row[:-1], float(Decimal(row[-1]) / NANO_USD_PER_USD)) for row in rows]


def receipt_raw_ledger_reference_tallies(projects):
    """Use raw event/call aggregates with the shared receipt presentation contract."""
    from unittest.mock import patch
    from spendguard.analyze.spend_reporting.receipt_tally import receipt_grouped_project_tallies
    with patch('spendguard.manage.admission.receipt_grouped_project_spend_measures',
               side_effect=receipt_raw_ledger_project_measures), \
         patch('spendguard.manage.admission.receipt_snapshot_est_records',
               side_effect=receipt_raw_ledger_estimate_rows):
        return receipt_grouped_project_tallies(projects)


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

    def timed_project_detail_read(ledger, since):
        started_read = time.monotonic()
        try:
            return original_detail_read(ledger, since)
        finally:
            project_detail_seconds.append(time.monotonic() - started_read)

    SpendLedger.receipt_all_project_detail_rows = timed_project_detail_read
    started = time.monotonic()
    try:
        def build():
            return refresh_receipt_render_snapshot(deadline_s=deadline)
        result = profile_receipt_scale_build(build, profile_path) if profile_path else build()
    finally:
        SpendLedger.receipt_all_project_detail_rows = original_detail_read
    build_seconds = time.monotonic() - started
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
              'build_seconds': build_seconds, 'cell_seconds': result['cell_seconds'],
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
    parser.add_argument('--profile-only', action='store_true', help='stop before legacy parity measurement')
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
