"""Conservative selection must fail closed when dependency evidence is unsafe."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-selection-policy-')
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.test.test_selection_policy import CORE_TEST_REASONS, choose_test_selection  # noqa: E402

SOURCE = 'src/example/module.py'
MAPPED = 'tests/test_example_mapped.py'
INCOMPLETE = 'tests/test_example_incomplete.py'
UNRELATED = 'tests/test_example_unrelated.py'
ADDED = 'tests/test_example_added.py'
BASE = 'example-base-commit'
SUITE = set(CORE_TEST_REASONS) | {MAPPED, INCOMPLETE, UNRELATED}


def selection_fixture():
    records = {path: {'paths': [], 'listed_directories': [], 'complete': True} for path in SUITE}
    records[MAPPED]['paths'] = [SOURCE]
    records[INCOMPLETE]['complete'] = False
    return {'commit': BASE, 'dirty': False, 'tests': records}


def check_selection_policy_contract():
    evidence = selection_fixture()
    choose = lambda paths, mapping=evidence, suite=SUITE, base_suite=SUITE: choose_test_selection(  # noqa: E731
        mapping, suite, paths, BASE, base_suite=base_suite)
    result = choose({SOURCE: 'M'})
    assert not result['full']
    assert set(result['tests']) == set(CORE_TEST_REASONS) | {MAPPED, INCOMPLETE}
    assert UNRELATED not in result['tests']
    assert choose({SOURCE: 'M'}, None)['full']
    assert choose({SOURCE: 'M'}, {**evidence, 'commit': 'older'})['full']
    assert choose({SOURCE: 'M'}, {**evidence, 'dirty': True})['full']
    assert choose({SOURCE: 'M'}, {**evidence, 'tests': {}})['full']
    before_listings = choose({SOURCE: 'M'}, {**evidence, 'tests': {
        test: {key: value for key, value in record.items() if key != 'listed_directories'}
        for test, record in evidence['tests'].items()}})
    assert before_listings['full'] and before_listings['gap'], before_listings
    added_after_map = choose({SOURCE: 'M'}, suite=SUITE | {ADDED})
    assert not added_after_map['full'] and ADDED in added_after_map['tests']
    added_source = choose({'src/example/new.py': 'A', SOURCE: 'M'})
    assert not added_source['full'] and MAPPED in added_source['tests']
    assert choose({'src/example/missing.py': 'M'})['full']
    assert not choose({'scripts/example/new.py': 'A', SOURCE: 'M'})['full']
    assert choose({'docs/example/new.md': 'A'})['full']
    assert choose({SOURCE: 'D'})['full']
    changed = choose({ADDED: 'A'}, suite=SUITE | {ADDED})
    assert not changed['full'] and ADDED in changed['tests']
    changed_existing = choose({UNRELATED: 'M'})
    assert not changed_existing['full'] and UNRELATED in changed_existing['tests']
    assert choose_test_selection(evidence, SUITE, {SOURCE: 'M'}, BASE,
                                 base_suite=SUITE, force_full=True)['full']
    assert choose({SOURCE: 'M'}, base_suite=None)['full']


def check_always_full_policy_paths():
    evidence = selection_fixture()
    paths = ('tests/conftest.py', 'tests/test_runner.py', 'tests/_gate_shard_plan.py',
             'tests/_real_registry_guard.py', 'tests/_runner_budget_calibration.py',
             'scripts/test/chunked_suite.py',
             'scripts/test/dependency_execution_coverage.ini')
    for path in paths:
        result = choose_test_selection(evidence, SUITE, {path: 'M'}, BASE, base_suite=SUITE)
        assert result['full'] and result['reason'] == f'always-full path: {path}', (path, result)


def check_recorded_test_helpers_are_selected_by_dependency():
    evidence = selection_fixture()
    for path in ('tests/_xp_rate_worker.py', 'scripts/test/flake_rate_under_cpu_load.py',
                 'scripts/catalog/build_catalog_db.py'):
        evidence['tests'][MAPPED]['paths'] = [path]
        result = choose_test_selection(evidence, SUITE, {path: 'M'}, BASE, base_suite=SUITE)
        assert not result['full'] and MAPPED in result['tests'] and UNRELATED not in result['tests'], result


def check_non_global_paths_use_recorded_dependencies():
    evidence = selection_fixture()
    paths = ('pyproject.toml', '.github/workflows/ci.yml',
             'src/spendguard/capability_cli_manual_schema_data.json',
             'src/spendguard/platform/setup.py')
    for path in paths:
        evidence['tests'][MAPPED]['paths'] = [path]
        result = choose_test_selection(evidence, SUITE, {path: 'M'}, BASE, base_suite=SUITE)
        assert not result['full'] and MAPPED in result['tests'] and UNRELATED not in result['tests'], result
        evidence['tests'][MAPPED]['paths'] = []
        result = choose_test_selection(evidence, SUITE, {path: 'M'}, BASE, base_suite=SUITE)
        assert result['full'] and 'unmapped paths' in result['reason'], result


if __name__ == '__main__':
    check_non_global_paths_use_recorded_dependencies()
    check_selection_policy_contract()
    check_always_full_policy_paths()
    check_recorded_test_helpers_are_selected_by_dependency()
    print('selection policy: PASS')
