"""A changed file must select every test that reads it, even when that file is itself a test.

Whole-tree guards list a directory and read each file as data. The evidence here is
recorded by the real recorder from a small process, then given to the real policy.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-changed-files-readers-')
import os
from pathlib import Path
import subprocess
import sys
import tempfile

READERS_REPOSITORY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(READERS_REPOSITORY))
from scripts.test.test_dependency_recording import (  # noqa: E402
    dependency_recording_environment, merge_dependency_process_records)
from scripts.test.test_selection_policy import CORE_TEST_REASONS, choose_test_selection  # noqa: E402

SCANNING_GUARD = 'tests/test_example_scans_test_files.py'
UNRELATED_TEST = 'tests/test_example_reads_nothing.py'
CHANGED_TEST = 'tests/test_selection_policy.py'  # a real file, so the scan really opens it
ADDED_TEST = 'tests/test_example_added_later.py'
RECORDED_COMMIT = 'example-recorded-commit'
RECORDED_SUITE = {*CORE_TEST_REASONS, SCANNING_GUARD, UNRELATED_TEST, CHANGED_TEST}
SCAN_TEST_FILES = "[path.read_bytes() for path in Path('tests').glob('test_*.py')]"
LISTING_PROGRAMS = {
    'Path.glob': "list(Path('tests').glob('*.py'))",
    'Path.rglob': "list(Path('tests').rglob('*.json'))",
    'Path.iterdir': "list(Path('tests').iterdir())",
    'os.walk': "list(os.walk('tests'))",
    'glob.glob': "glob.glob('tests/*.py')",
    'os.listdir': "os.listdir(os.path.abspath('tests'))",
    'os.listdir of the current directory': "os.chdir('tests'); os.listdir()",
    'os.scandir of a descriptor': "list(os.scandir(os.open('tests', os.O_RDONLY)))",
}


def record_reads(program):
    """Return the merged evidence the real recorder writes for ``program``."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith('COVERAGE')}
    with tempfile.TemporaryDirectory(prefix='sg-changed-files-record-') as directory:
        result = subprocess.run([sys.executable, '-c', 'import glob, os; from pathlib import Path; ' + program],
                                cwd=READERS_REPOSITORY, capture_output=True, text=True,
                                env=dependency_recording_environment(environment, directory))
        assert result.returncode == 0, result.stderr
        evidence = merge_dependency_process_records(directory)
    assert evidence['complete'], evidence['reasons']
    return evidence


def select_with_guard_evidence(guard_evidence, changed_paths):
    """Select for ``changed_paths`` when one guard has ``guard_evidence`` and no other test reads anything."""
    records = {test: {'paths': [test], 'opened_paths': [test], 'listed_directories': [], 'units': {},
                      'complete': True, 'non_python_launches': 0} for test in RECORDED_SUITE}
    records[SCANNING_GUARD] = guard_evidence
    added = {path for path, status in changed_paths.items() if status == 'A' and path.startswith('tests/test_')}
    selection = choose_test_selection({'commit': RECORDED_COMMIT, 'dirty': False, 'tests': records},
                                      RECORDED_SUITE | added, changed_paths, RECORDED_COMMIT,
                                      base_suite=RECORDED_SUITE)
    assert not selection['full'], selection['reason']
    return set(selection['tests'])


def test_changed_test_file_selects_the_guard_that_reads_it():
    selected = select_with_guard_evidence(record_reads(SCAN_TEST_FILES), {CHANGED_TEST: 'M'})
    assert selected == {*CORE_TEST_REASONS, CHANGED_TEST, SCANNING_GUARD}, selected


def test_added_file_selects_the_guard_that_lists_its_directory():
    evidence = record_reads(SCAN_TEST_FILES)
    for added in (ADDED_TEST, 'tests/_example_added_helper.py', 'tests/new_directory/example.py'):
        selected = select_with_guard_evidence(evidence, {added: 'A'})
        assert SCANNING_GUARD in selected and UNRELATED_TEST not in selected, (added, selected)
    elsewhere = select_with_guard_evidence(evidence, {'src/spendguard/platform/example_added.py': 'A'})
    assert SCANNING_GUARD not in elsewhere, elsewhere


def test_every_way_of_listing_a_directory_is_recorded():
    for name, program in LISTING_PROGRAMS.items():
        evidence = record_reads(program)
        assert 'tests' in evidence.get('listed_directories', ()), name


def test_finding_a_module_is_not_a_directory_listing():
    evidence = record_reads("import sys; sys.path.insert(0, os.path.abspath('tests')); import _pytest_fixture_bridge; "
                            "import importlib.metadata; list(importlib.metadata.distributions())")
    assert 'tests/_pytest_fixture_bridge.py' in evidence['paths']
    assert evidence['listed_directories'] == [], evidence['listed_directories']


def test_names_supplied_by_another_program_select_the_reader_of_the_siblings():
    evidence = record_reads(f"import subprocess; subprocess.run(['true'], check=True); open({CHANGED_TEST!r}).close()")
    assert evidence['listed_directories'] == [] and evidence['non_python_launches'] == 1, evidence
    assert SCANNING_GUARD in select_with_guard_evidence(evidence, {ADDED_TEST: 'A'})
    assert SCANNING_GUARD not in select_with_guard_evidence(evidence, {'src/example_added.py': 'A'})


def test_missing_listing_evidence_selects_the_test():
    evidence = record_reads('pass')
    assert SCANNING_GUARD not in select_with_guard_evidence(evidence, {CHANGED_TEST: 'M'})
    del evidence['listed_directories']
    assert SCANNING_GUARD in select_with_guard_evidence(evidence, {CHANGED_TEST: 'M'})


if __name__ == '__main__':
    failures = 0
    for check in (test_changed_test_file_selects_the_guard_that_reads_it,
                  test_added_file_selects_the_guard_that_lists_its_directory,
                  test_every_way_of_listing_a_directory_is_recorded,
                  test_finding_a_module_is_not_a_directory_listing,
                  test_names_supplied_by_another_program_select_the_reader_of_the_siblings,
                  test_missing_listing_evidence_selects_the_test):
        try:
            check()
        except (AssertionError, KeyError) as error:
            failures += 1
            print(f'FAIL {check.__name__}: {type(error).__name__}: {str(error)[:200]}')
    if failures:
        raise SystemExit(f'{failures} changed-file reader checks failed')
    print('PASS changed files select the tests that read them')
