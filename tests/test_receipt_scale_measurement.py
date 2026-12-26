"""Scale measurement compares all projects and detects mismatches."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)

import importlib.util
from pathlib import Path
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

def test_receipt_scale_probe_enforces_every_attempt_and_requires_publication():
    import pytest
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    budget = 5.0
    with patch.object(probe, "time", private_module_time(probe, monotonic=Mock(side_effect=[0.0, budget + 1.0]))):
        with pytest.raises(AssertionError, match='receipt attempt took'):
            probe.measure_receipt_publication_attempts(lambda **_: {'status': 'deferred'}, budget)
    with patch.object(probe, "time", private_module_time(probe, monotonic=Mock(side_effect=[0.0, 1.0]))):
        with pytest.raises(AssertionError, match='did not publish'):
            probe.measure_receipt_publication_attempts(lambda **_: {}, budget)
    results = iter(({'status': 'deferred'}, {'as_of': 'published'}))
    with patch.object(probe, "time", private_module_time(probe, monotonic=Mock(side_effect=[0.0, 1.0, 1.0, 3.0]))):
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


def test_receipt_scale_measures_each_render_cell_and_percentiles():
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    snapshot = {'as_of': 'published'}
    render = Mock(side_effect=lambda snapshot, project: {'project': project, 'snapshot': snapshot})
    with patch.object(probe, "time", private_module_time(probe, monotonic=Mock(side_effect=[0, 1, 2, 5, 6, 8]))):
        cells, samples = probe.measure_receipt_render_project_cells(snapshot, ['a', 'b', 'c'], render)
    assert cells == {name: {'project': name, 'snapshot': snapshot} for name in ('a', 'b', 'c')}
    assert samples == [1, 3, 2]
    assert probe.receipt_render_timing_percentiles(samples) == {'p50': 2, 'p99': 3}
    assert render.call_count == 3


def test_receipt_scale_single_tick_rejects_deferred_publication():
    import pytest
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    with patch.object(probe, "time", private_module_time(probe, monotonic=Mock(side_effect=[0, 1]))):
        with pytest.raises(AssertionError, match='did not publish'):
            probe.measure_receipt_single_tick(lambda **_: {'status': 'deferred'}, 5)


def test_receipt_scale_measures_full_project_renderer():
    from spendguard.analyze.spend_reporting import receipt_render
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    project_reader = Mock(side_effect=lambda snapshot, project: {'project': project})
    def tree(snapshot, project):
        receipt_render.receipt_render_project_tally(snapshot, project)
        return 'rendered receipt'
    with patch.object(receipt_render, 'receipt_render_project_tally', project_reader), \
         patch.object(receipt_render, 'render_materialised_receipt_tree', side_effect=tree) as render:
        cells, samples = probe.measure_receipt_full_project_renders({}, ['one', 'two'])
    assert cells == {'one': {'project': 'one'}, 'two': {'project': 'two'}}
    assert len(samples) == 2 and render.call_count == 2 and project_reader.call_count == 2


def test_receipt_scale_compares_complete_rendered_text():
    from spendguard.analyze.spend_reporting import receipt_render
    script = Path(__file__).resolve().parents[1] / 'scripts/probe/measure_receipt_grouped_scale.py'
    spec = importlib.util.spec_from_file_location('receipt_scale_probe', script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    actual = {'a': {'value': 'same'}, 'b': {'value': 'different'}}
    expected = {'a': {'value': 'same'}, 'b': {'value': 'oracle'}}
    def tree(snapshot, project):
        return receipt_render.receipt_render_project_tally(snapshot, project)['value']
    with patch.object(receipt_render, 'receipt_render_project_tally', side_effect=lambda _, p: actual[p]), \
         patch.object(receipt_render, 'render_materialised_receipt_tree', side_effect=tree):
        assert probe.compare_receipt_rendered_text({}, actual, expected) == ['b']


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
                'status': 'complete', 'mismatches': [], 'render_project_seconds': [1] * len(shard)}
               for index, shard in enumerate(shards)]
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
    test_receipt_scale_measures_each_render_cell_and_percentiles()
    test_receipt_scale_single_tick_rejects_deferred_publication()
    test_receipt_scale_measures_full_project_renderer()
    test_receipt_scale_compares_complete_rendered_text()
    test_scale_backfill_stops_after_receipt_projections_complete()
    test_scale_parity_includes_projects_outside_receipt_inventory()
    test_scale_parity_compares_refusal_payloads_and_continues()
    test_scale_parity_shards_cover_inventory_and_reject_missing_results()
