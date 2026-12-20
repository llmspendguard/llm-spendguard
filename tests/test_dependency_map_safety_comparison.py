"""A candidate map must retain every unchanged baseline dependency."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix='sg-map-safety-')

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.test.dependency_map_safety_comparison import compare_dependency_map_safety  # noqa: E402


def test_dependency_map_safety_reports_losses_and_exempts_changed_sources():
    baseline = {'tests': {'test': {'paths': ['a.py', 'b.py'],
                                   'units': {'a.py': ['one', 'two'], 'b.py': ['old']},
                                   'complete': True},
                          'removed': {'paths': ['gone'], 'units': {}, 'complete': True}}}
    candidate = {'tests': {'test': {'paths': ['a.py'], 'units': {'a.py': ['one']}, 'complete': True},
                           'added': {'paths': [], 'units': {}, 'complete': True}}}
    assert compare_dependency_map_safety(baseline, candidate, set()) == {
        'test': {'missing_paths': ['b.py'], 'missing_units': {'a.py': ['two'], 'b.py': ['old']},
                 'candidate_complete': True}}
    assert compare_dependency_map_safety(baseline, candidate, {'a.py', 'b.py'}) == {}
    candidate['tests']['test']['complete'] = False
    assert not compare_dependency_map_safety(baseline, candidate, set())['test']['candidate_complete']


def test_dependency_map_safety_ignores_reviewed_test_artifacts():
    artifacts = ['pytest-cache-files-abc/README.md', '.hypothesis/constants/.tmp-abc',
                 'gate-duration-records/tmpabc', 'tests/tmpabcdefgh/fixture.py',
                 'src/spendguard/__pycache__/example.cpython-311.pyc']
    baseline = {'tests': {'test': {'paths': artifacts + ['tests/test_real.py'], 'units': {}, 'complete': True}}}
    candidate = {'tests': {'test': {'paths': [], 'units': {}, 'complete': True}}}
    assert compare_dependency_map_safety(baseline, candidate, set())['test']['missing_paths'] == ['tests/test_real.py']
    from scripts.test.test_dependency_map_reader import dependency_is_reviewed_test_artifact
    assert not dependency_is_reviewed_test_artifact('tests/tmp_util.py')
    assert not dependency_is_reviewed_test_artifact('tests/tmp_package/source.py', {'tests/tmp_package/source.py'})


def test_dependency_recording_keeps_state_dependent_scopes():
    import json
    import tempfile
    from scripts.test.test_dependency_recording import merge_dependency_process_records

    source = 'scripts/test/test_selection_plan.py'
    start = {'pid': 1, 'parent_pid': 0}
    exit_record = {'pid': 1, 'paths': [source], 'opened_paths': [], 'launches': [],
                   'non_python_launches': [], 'gaps': [], 'executed_lines': {source: []},
                   'startup_execution_gap': False}
    with tempfile.TemporaryDirectory() as directory:
        Path(directory, 'probe.start.json').write_text(json.dumps(start))
        Path(directory, 'probe.exit.json').write_text(json.dumps(exit_record))
        record = merge_dependency_process_records(directory)
    assert 'selection_download_map' in record['units'][source]


def test_shared_dependency_envelope_excludes_artifacts():
    from unittest.mock import patch
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts' / 'test'))
    from scripts.test import chunked_suite

    artifact = 'tests/tmpabcdefgh/fixture.py'
    source = 'tests/test_real.py'
    records = {'test': {'paths': [artifact, source], 'opened_paths': [artifact, source],
                        'units': {artifact: ['<module>'], source: ['<module>']}}}
    with patch.object(chunked_suite, 'dependency_dynamic_code_scope', return_value=([], [])):
        result = chunked_suite.chunked_dependency_map_envelope(records, 'commit', False)['tests']['test']
    assert result['paths'] == result['opened_paths'] == [source]
    assert result['units'] == {source: ['<module>']}

    temporary_test = 'tests/tmpabcdefgh/test_fixture.py'
    records = {temporary_test: {'paths': [temporary_test, artifact], 'opened_paths': [artifact],
                                'units': {temporary_test: ['<module>'], artifact: ['<module>']}}}
    with patch.object(chunked_suite, 'dependency_dynamic_code_scope', return_value=([], [])):
        result = chunked_suite.chunked_dependency_map_envelope(records, 'commit', False)['tests'][temporary_test]
    assert result['paths'] == [temporary_test, artifact]
    assert result['opened_paths'] == [artifact]
    assert set(result['units']) == {temporary_test, artifact}


if __name__ == '__main__':
    test_dependency_map_safety_reports_losses_and_exempts_changed_sources()
    test_dependency_map_safety_ignores_reviewed_test_artifacts()
    test_dependency_recording_keeps_state_dependent_scopes()
    test_shared_dependency_envelope_excludes_artifacts()
