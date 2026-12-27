"""Only shared test machinery forces every test; local helpers use their readers."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-always-full-contract-')

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.test.test_selection_policy import (  # noqa: E402
    CORE_TEST_REASONS, SELECTION_ALWAYS_FULL_PATTERNS, choose_test_selection,
)

EXPECTED_RETAINED_PATHS = (
    'tests/conftest.py', 'tests/test_runner.py', 'tests/_gate_shard_plan.py',
    'tests/_real_registry_guard.py', 'tests/_runner_budget_calibration.py',
    'scripts/test/chunked_suite.py', 'scripts/test/test_selection_plan.py',
    'scripts/test/test_selection_policy.py', 'scripts/test/test_dependency_recording.py',
    'scripts/test/test_dependency_map_reader.py', 'scripts/test/dependency_execution_coverage.ini',
    'scripts/test/dependency_process_journal.py', 'scripts/test/dependency_child_observation.py',
    'scripts/test/dependency_isolated_child_bootstrap.py',
)
MAPPED_PATH_COVERAGE = {
    'scripts/test/prepush_ci_parity_gate.py': (
        'tests/test_prepush_ci_parity_gate.py',
        'tests/test_distribution_hook_free_declaration.py',
    ),
    'scripts/test/shadow_test_selection.py': (
        'tests/test_shadow_dependency_selection_pins.py',
        'tests/test_shadow_gate_observation_pins.py',
    ),
}
UNRELATED_TEST = 'tests/test_selection_policy.py'
RECORDED_COMMIT = 'selection-contract-base'


def test_narrow_always_full_paths_preserve_named_coverage():
    suite = set(CORE_TEST_REASONS) | {UNRELATED_TEST}
    suite.update(test for readers in MAPPED_PATH_COVERAGE.values() for test in readers)
    records = {test: {'paths': [], 'listed_directories': [], 'complete': True} for test in suite}
    for path, readers in MAPPED_PATH_COVERAGE.items():
        for test in readers:
            records[test]['paths'].append(path)
    dependency_map = {'commit': RECORDED_COMMIT, 'dirty': False, 'tests': records}

    for path, readers in MAPPED_PATH_COVERAGE.items():
        selected = choose_test_selection(dependency_map, suite, {path: 'M'}, RECORDED_COMMIT,
                                         base_suite=suite)
        assert not selected['full'], (path, selected)
        assert set(readers) <= set(selected['tests']), (path, selected)
        assert UNRELATED_TEST not in selected['tests'], (path, selected)
        assert len(selected['tests']) < len(suite), (path, selected)

        without_reader = {'commit': RECORDED_COMMIT, 'dirty': False, 'tests': {
            test: {**record, 'paths': [item for item in record['paths'] if item != path]}
            for test, record in records.items()}}
        unobserved = choose_test_selection(without_reader, suite, {path: 'M'}, RECORDED_COMMIT,
                                           base_suite=suite)
        assert unobserved['full'] and unobserved['gap'], (path, unobserved)

    assert set(SELECTION_ALWAYS_FULL_PATTERNS) == set(EXPECTED_RETAINED_PATHS)
    for path in EXPECTED_RETAINED_PATHS:
        selected = choose_test_selection(dependency_map, suite, {path: 'M'}, RECORDED_COMMIT,
                                         base_suite=suite)
        assert selected['full'] and not selected['gap'], (path, selected)
        assert set(selected['tests']) == suite, (path, selected)


if __name__ == '__main__':
    test_narrow_always_full_paths_preserve_named_coverage()
    print('narrow always-full path contract: PASS')
