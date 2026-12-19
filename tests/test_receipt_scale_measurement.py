"""Scale measurement compares all projects and detects mismatches."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)

import importlib.util
from pathlib import Path
from unittest.mock import Mock, patch


def test_receipt_scale_probe_enforces_every_attempt_and_requires_publication():
    import pytest
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    budget = 5.0
    with patch.object(probe.time, 'monotonic', side_effect=[0.0, budget + 1.0]):
        with pytest.raises(AssertionError, match='receipt attempt took'):
            probe.measure_receipt_publication_attempts(lambda **_: {'status': 'deferred'}, budget)
    with patch.object(probe.time, 'monotonic', side_effect=[0.0, 1.0]):
        with pytest.raises(AssertionError, match='did not publish'):
            probe.measure_receipt_publication_attempts(lambda **_: {}, budget)
    results = iter(({'status': 'deferred'}, {'as_of': 'published'}))
    with patch.object(probe.time, 'monotonic', side_effect=[0.0, 1.0, 1.0, 3.0]):
        snapshot, attempts = probe.measure_receipt_publication_attempts(lambda **_: next(results), budget)
    assert snapshot['as_of'] == 'published'
    assert attempts == [1.0, 2.0]


def test_receipt_scale_timed_reader_forwards_project_bounds():
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    original = Mock(return_value=['row'])
    timings = []
    reader = probe.make_timed_receipt_project_detail_reader(original, timings)
    bounds = ('lower', 'upper')
    assert reader('ledger', 'since', project_bounds=bounds) == ['row']
    original.assert_called_once_with('ledger', 'since', project_bounds=bounds)
    assert len(timings) == 1 and timings[0] >= 0


def test_receipt_scale_profile_records_build_and_returns_snapshot(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    expected = {'project_tallies': {'example': {}}}
    output = tmp_path / 'profile.txt'
    assert probe.profile_receipt_scale_build(lambda: expected, output) is expected
    summary = output.read_text()
    assert 'cumulative' in summary
    assert 'function calls' in summary


def test_receipt_scale_profile_only_stops_before_parity(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    report = {'status': 'parity_pending'}
    args = ['probe', '--home', str(tmp_path), '--deadline', '1', '--projects', '1',
            '--profile', str(tmp_path / 'profile.txt'), '--profile-only']
    with patch('sys.argv', args), patch.dict('os.environ', {'SPENDGUARD_HOME': str(tmp_path)}), \
         patch.object(probe, 'measure_receipt_grouped_scale', return_value=report) as measure:
        probe.run_receipt_grouped_scale_measurement()
    assert measure.call_args.args[-2:] == (tmp_path / 'profile.txt', True)


def test_receipt_scale_comparison_visits_all_projects():
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    visited = []
    def legacy(project):
        visited.append(project)
        return {'total': project}
    assert probe.compare_receipt_project_tallies({'a': {'total': 'a'}, 'b': {'total': 'b'}}, legacy) == []
    assert visited == ['a', 'b']
    assert probe.compare_receipt_project_tallies({'a': {'total': 'wrong'}}, legacy) == ['a']


def test_scale_backfill_stops_after_receipt_projections_complete():
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_project_ledger_rollups.py'
    spec = importlib.util.spec_from_file_location('project_rollup_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    result = {'status': 'deferred', 'receipt_backfill_complete': True, 'operation': 'rollup_fingerprint_audit'}
    with patch('spendguard.store.money_ledger.ledger.maintain_closed_day_rollups',
               side_effect=[result, RuntimeError('unexpected extra tick')]):
        assert probe.measure_project_rollup_backfill(Path('fixture'), 1)['ticks'] == 1


def test_scale_parity_includes_projects_outside_receipt_inventory():
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    grouped = {'visible': {'total': 1}}
    extra = Mock(return_value={'meta-only': {'total': 2}})
    result = probe.complete_receipt_scale_project_tallies(grouped, {'visible', 'meta-only'}, extra)
    assert result == {'visible': {'total': 1}, 'meta-only': {'total': 2}}
    extra.assert_called_once_with({'meta-only'})
    assert grouped == {'visible': {'total': 1}}


def test_scale_parity_compares_refusal_payloads_and_continues():
    from spendguard.analyze.spend_reporting.receipt_tally import ReceiptPlanAllocationRefused, receipt_project_failure_payload
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    error = ReceiptPlanAllocationRefused('no usage basis')
    visited = []
    def legacy(project):
        visited.append(project)
        if project == 'refused':
            raise error
        return {'total': 1}
    grouped = {'refused': receipt_project_failure_payload(error), 'visible': {'total': 1}}
    assert probe.compare_receipt_project_tallies(grouped, legacy) == []
    assert visited == ['refused', 'visible']
    grouped['refused'] = {'error': 'different', 'refused': True}
    assert probe.compare_receipt_project_tallies(grouped, legacy) == ['refused']


def test_scale_parity_shards_cover_inventory_and_reject_missing_results():
    import pytest
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    projects = {name: {} for name in ('a', 'b', 'c', 'd', 'e')}
    shards = [probe.receipt_scale_parity_shard(projects, 3, index) for index in range(3)]
    assert set().union(*(set(shard) for shard in shards)) == set(projects)
    assert sum(map(len, shards)) == len(projects)
    reports = [{'project_digest': 'same', 'fixture_projects': 5, 'parity_projects_total': 5,
                'shard_count': 3, 'shard_index': index, 'parity_projects': len(shard),
                'status': 'complete', 'mismatches': []} for index, shard in enumerate(shards)]
    assert probe.aggregate_receipt_scale_shards(reports)['parity_projects'] == 5
    with pytest.raises(ValueError):
        probe.aggregate_receipt_scale_shards(reports[:-1])
    with pytest.raises(ValueError):
        probe.aggregate_receipt_scale_shards([reports[0], reports[0], reports[2]])
    with pytest.raises(ValueError):
        probe.aggregate_receipt_scale_shards([{**reports[0], 'status': 'parity_pending'}, *reports[1:]])


if __name__ == '__main__':
    import tempfile
    test_receipt_scale_probe_enforces_every_attempt_and_requires_publication()
    test_receipt_scale_timed_reader_forwards_project_bounds()
    with tempfile.TemporaryDirectory() as directory:
        test_receipt_scale_profile_records_build_and_returns_snapshot(Path(directory))
        test_receipt_scale_profile_only_stops_before_parity(Path(directory))
    test_receipt_scale_comparison_visits_all_projects()
    test_scale_backfill_stops_after_receipt_projections_complete()
    test_scale_parity_includes_projects_outside_receipt_inventory()
    test_scale_parity_compares_refusal_payloads_and_continues()
    test_scale_parity_shards_cover_inventory_and_reject_missing_results()
