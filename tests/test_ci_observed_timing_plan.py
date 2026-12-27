"""CI observations feed the same manifest the real shard planner consumes."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-ci-observed-timing-plan-")

import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import dependency_shard_aggregation, test_selection_plan  # noqa: E402
from _gate_shard_plan import distribute_gate_shard_nodeids  # noqa: E402
from test_ci_environment_cache import resolve_ci_test_python_versions_for_event  # noqa: E402


def test_ci_observations_balance_and_fallback():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / 'tests').mkdir()
        names = [f'tests/test_sample_{index}.py::case' for index in range(8)]
        committed = {'schema_version': 1, 'shard_count': 2,
                     'durations': dict(zip(names, [100, 90, 80, 70, 60, 50, 40, 30]))}
        observed = dict(zip(names, [10, 10, 10, 10, 1, 1, 1, 1]))
        (root / 'input.json').write_text(json.dumps(committed))
        def git_result(repo, *args):
            if args[0] == 'merge-base':
                return 'base'
            return ''
        def run_with_map(recorded_map):
            argv = ['plan', '--output', 'plan.json', '--timings', 'input.json',
                    '--timings-output', 'timings.json', '--force-full']
            with patch.object(sys, 'argv', argv), patch.object(test_selection_plan, 'selection_git', git_result), \
                    patch.object(test_selection_plan, 'selection_nearest_recorded_map', return_value=('base', recorded_map)):
                test_selection_plan.selection_plan_cli()
            return json.loads((root / 'timings.json').read_text())
        previous = Path.cwd()
        try:
            os.chdir(root)
            fallback = run_with_map(None)
            updated = run_with_map({'durations': {node: [seconds] for node, seconds in observed.items()}})
        finally:
            os.chdir(previous)
        assert fallback == committed
        for manifest in (fallback, updated):
            partitions = distribute_gate_shard_nodeids(names, manifest)
            assert sorted(node for group in partitions for node in group) == sorted(names)
        partitions = distribute_gate_shard_nodeids(names, updated)
        totals = [sum(observed[node] for node in group) for group in partitions]
        assert max(totals) <= sum(totals) / len(totals) * 1.05


def test_ci_observation_times_case_missing_from_committed_manifest():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / 'tests').mkdir()
        recorded = [f'tests/test_sample_{index}.py::case' for index in range(8)]
        missing = 'tests/test_sample_missing.py::case'
        observed = dict(zip(recorded, [50, 50, 50, 50, 5, 5, 5, 5]))
        observed[missing] = 100
        committed = {'schema_version': 1, 'shard_count': 2,
                     'durations': dict.fromkeys(recorded, 5)}
        (root / 'input.json').write_text(json.dumps(committed))

        def git_result(repo, *args):
            return 'base' if args[0] == 'merge-base' else ''

        argv = ['plan', '--output', 'plan.json', '--timings', 'input.json',
                '--timings-output', 'timings.json', '--force-full']
        previous = Path.cwd()
        try:
            os.chdir(root)
            with patch.object(sys, 'argv', argv), patch.object(test_selection_plan, 'selection_git', git_result), \
                    patch.object(test_selection_plan, 'selection_nearest_recorded_map',
                                 return_value=('base', {'durations': {node: [seconds] for node, seconds in observed.items()}})):
                test_selection_plan.selection_plan_cli()
        finally:
            os.chdir(previous)

        frozen = json.loads((root / 'timings.json').read_text())
        assert frozen['durations'][missing] == observed[missing]
        partitions = distribute_gate_shard_nodeids(list(observed), frozen)
        totals = [sum(observed[node] for node in group) for group in partitions]
        assert max(totals) <= sum(totals) / len(totals) * 1.05


def test_ci_report_durations_join_dependency_artifact():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        shard_artifact = root / 'dependency-0'
        shard_artifact.mkdir()
        report = shard_artifact / 'report-0.xml'
        report.write_text('<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0">'
                          '<testcase classname="tests.example" name="test_case" time="12" />'
                          '</testsuite></testsuites>')
        output = root / 'map.json'
        argv = ['--timings', str(root / 'timings.json'), '--artifacts', str(root),
                '--prefix', 'dependency', '--map-name', 'map.json', '--output', str(output),
                '--reports', str(root), '--report-pattern', 'dependency-{index}/report-{index}.xml']
        with patch.object(dependency_shard_aggregation, 'merge_dependency_shard_maps', return_value={'tests': {}}), \
                patch.object(dependency_shard_aggregation, 'read_gate_shard_manifest', return_value={}), \
                patch.object(dependency_shard_aggregation, 'gate_shard_workflow_matrix', return_value=[0]):
            dependency_shard_aggregation.dependency_shard_merge_cli(argv)
        assert json.loads(output.read_text())['durations'] == {'tests/example.py::test_case': [12.0]}


def test_ci_map_fetch_failure_preserves_main_selection_results():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / 'tests').mkdir()
        (root / 'tests' / 'test_example.py').touch()
        calls = []
        def git_result(repo, *args):
            calls.append(args[0])
            if args[0] == 'merge-base':
                return 'base'
            if args[0] == 'ls-tree':
                return 'tests/test_example.py'
            return ''
        def unavailable_map(repo, base):
            raise OSError('map fetch failed')
        with patch.object(test_selection_plan, 'selection_git', git_result), \
                patch.object(test_selection_plan, 'selection_nearest_recorded_map', unavailable_map):
            normal = test_selection_plan.get_merge_base_selection(root)
            assert normal == {'tests': ['tests/test_example.py'],
                              'reason': 'merge-base or dependency artifact unavailable: map fetch failed; '
                                        'changed since unavailable; map from unavailable',
                              'full': True, 'gap': True}
            assert calls == ['merge-base']
            calls.clear()
            main_compatible = test_selection_plan.get_merge_base_selection(root, force_full=True)
            assert main_compatible == {'tests': ['tests/test_example.py'],
                                       'reason': 'full suite explicitly requested; changed since base; map from unavailable',
                                       'full': True, 'gap': False}
            assert calls == ['merge-base', 'ls-tree', 'diff', 'ls-files']
            calls.clear()
            forced = test_selection_plan.get_merge_base_selection(root, force_full=True, observed_durations={})
            assert forced == main_compatible
            assert calls == ['merge-base', 'ls-tree', 'diff', 'ls-files']


def test_ci_case_report_uses_existing_dependency_artifact():
    import yaml
    workflow = yaml.load(Path('.github/workflows/ci.yml').read_text(), Loader=yaml.BaseLoader)
    jobs = workflow['jobs']
    shard_steps = jobs['test']['steps']
    staged = [step for step in shard_steps if step.get('name') == 'Stage the complete case report with dependency evidence']
    assert len(staged) == 1
    upload = next(step for step in shard_steps if step.get('name') == 'Upload shard dependency map')
    assert '${{ runner.temp }}/${{ env.CI_GATE_REPORT_PREFIX }}-${{ matrix.shard-index }}.xml' in upload['with']['path'].splitlines()
    downloads = [step for step in jobs['dependency-map']['steps'] if step.get('uses', '').startswith('actions/download-artifact@')]
    assert len(downloads) == 2
    report_python = next(step['with']['python-version'] for step in jobs['dependency-map']['steps']
                         if step.get('uses', '').startswith('actions/setup-python@'))
    assert report_python in resolve_ci_test_python_versions_for_event(workflow, 'push')
    uploaded = upload['with']['name'].replace('${{ matrix.python-version }}', report_python)
    assert {step['with'].get('pattern', step['with'].get('name')) for step in downloads} == {
        uploaded.replace('${{ matrix.shard-index }}', '*'), 'selection-plan'}


if __name__ == '__main__':
    test_ci_observations_balance_and_fallback()
    test_ci_observation_times_case_missing_from_committed_manifest()
    test_ci_report_durations_join_dependency_artifact()
    test_ci_map_fetch_failure_preserves_main_selection_results()
    test_ci_case_report_uses_existing_dependency_artifact()
