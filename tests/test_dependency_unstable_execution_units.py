"""Recording retains dependencies whose execution depends on cache or timing."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-dependency-unstable-units-')
import ast
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.test.test_dependency_recording import merge_dependency_process_records  # noqa: E402

UNSTABLE_UNIT_CASES = {
    'src/spendguard/interface/capability_catalog_connection.py': 'capability_open_indexed_catalog',
    'src/spendguard/store/configuration/ledger_connection.py': '_CountedLedgerConnection.__del__',
    'src/spendguard/store/spend_search/ledger_request_cursor.py':
        'ManagedRequestCursorState.release_idle_managed_request_cursor',
}

STATE_DEPENDENT_UNIT_CASES = {
    'src/spendguard/platform/setup.py': {'manifest_egg_link_exists', 'manifest_origin_install_kind'},
    'src/spendguard/store/spend_search/ledger_read.py': {
        '_ledger_bounded_read_handle', '_ledger_bounded_read_handle.ledger_read_progress'},
    'src/spendguard/manage/token_operations/owner_liveness.py': {'classify_recorded_owner_liveness'},
    'src/spendguard/analyze/cost_estimation/expected_output.py': {'_discard_if_contaminated', '_model_ceiling'},
}


def check_recording_retains_state_dependent_execution_units():
    missing = {}
    for source, expected in STATE_DEPENDENT_UNIT_CASES.items():
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'process.start.json').write_text(json.dumps({'pid': 1, 'parent_pid': 0}))
            (directory / 'process.exit.json').write_text(json.dumps({
                'pid': 1, 'paths': [source], 'opened_paths': [], 'listed_directories': [], 'launches': [],
                'non_python_launches': [], 'gaps': [], 'executed_lines': {source: []},
                'startup_execution_gap': False,
            }))
            record = merge_dependency_process_records(directory)
            assert record['complete'], record
            absent = expected - set(record['units'].get(source, []))
            if absent:
                missing[source] = sorted(absent)
    assert not missing, missing


def check_recording_retains_cache_and_cleanup_units():
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        (directory / 'process.start.json').write_text(json.dumps({'pid': 1, 'parent_pid': 0}))
        (directory / 'process.exit.json').write_text(json.dumps({
            'pid': 1, 'paths': [next(iter(UNSTABLE_UNIT_CASES))], 'opened_paths': [], 'listed_directories': [], 'launches': [],
            'non_python_launches': [], 'gaps': [],
            'executed_lines': {next(iter(UNSTABLE_UNIT_CASES)): [1]},
            'startup_execution_gap': False,
        }))
        record = merge_dependency_process_records(directory)
        assert record['complete'], record
        for path, unit in UNSTABLE_UNIT_CASES.items():
            assert unit in record['units'][path], (path, unit)


def check_recording_retains_cold_catalog_inputs_after_warm_open():
    root = Path(__file__).resolve().parent.parent
    catalog = next(iter(UNSTABLE_UNIT_CASES))
    module = ast.parse((root / catalog).read_text())
    opening = next(node for node in module.body
                   if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and node.name == 'open_capability_catalog')
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        (directory / 'process.start.json').write_text(json.dumps({'pid': 1, 'parent_pid': 0}))
        (directory / 'process.exit.json').write_text(json.dumps({
            'pid': 1, 'paths': [catalog], 'opened_paths': [], 'listed_directories': [], 'launches': [],
            'non_python_launches': [], 'gaps': [],
            'executed_lines': {catalog: [opening.body[0].lineno]},
            'startup_execution_gap': False,
        }))
        record = merge_dependency_process_records(directory)
        assert record['complete'], record
        assert 'src/spendguard/platform/setup.py' in record['paths']
        compiler = 'src/spendguard/interface/capability_sqlite_compiler.py'
        assert compiler in record['paths']
        assert len(record['units'][compiler]) > 1


def check_recording_retains_cleanup_without_observation():
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        (directory / 'process.start.json').write_text(json.dumps({'pid': 1, 'parent_pid': 0}))
        (directory / 'process.exit.json').write_text(json.dumps({
            'pid': 1, 'paths': [], 'opened_paths': [], 'listed_directories': [], 'launches': [],
            'non_python_launches': [], 'gaps': [], 'executed_lines': {},
            'startup_execution_gap': False,
        }))
        record = merge_dependency_process_records(directory)
        assert record['complete'], record
        for path, unit in list(UNSTABLE_UNIT_CASES.items())[1:]:
            assert unit in record['units'][path], (path, unit)


if __name__ == '__main__':
    check_recording_retains_state_dependent_execution_units()
    check_recording_retains_cache_and_cleanup_units()
    check_recording_retains_cold_catalog_inputs_after_warm_open()
    check_recording_retains_cleanup_without_observation()
