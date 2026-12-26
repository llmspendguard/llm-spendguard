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
    assert compare_dependency_map_safety(baseline, candidate, set(), candidate['tests']) == {
        'test': {'missing_paths': ['b.py'], 'missing_units': {'a.py': ['two'], 'b.py': ['old']},
                 'candidate_complete': True}}
    assert compare_dependency_map_safety(baseline, candidate, {'a.py', 'b.py'}, candidate['tests']) == {}
    candidate['tests']['test']['complete'] = False
    assert not compare_dependency_map_safety(baseline, candidate, set(), candidate['tests'])['test']['candidate_complete']


def test_dependency_map_safety_ignores_reviewed_test_artifacts():
    artifacts = ['pytest-cache-files-abc/README.md', '.hypothesis/constants/.tmp-abc',
                 'gate-duration-records/tmpabc', 'tests/tmpabcdefgh/fixture.py',
                 'src/spendguard/__pycache__/example.cpython-311.pyc']
    baseline = {'tests': {'test': {'paths': artifacts + ['tests/test_real.py'], 'units': {}, 'complete': True}}}
    candidate = {'tests': {'test': {'paths': [], 'units': {}, 'complete': True}}}
    assert compare_dependency_map_safety(baseline, candidate, set(), candidate['tests'])['test']['missing_paths'] == ['tests/test_real.py']
    from scripts.test.test_dependency_map_reader import dependency_is_reviewed_test_artifact
    assert not dependency_is_reviewed_test_artifact('tests/tmp_util.py')
    assert not dependency_is_reviewed_test_artifact('tests/tmp_package/source.py', {'tests/tmp_package/source.py'})


def test_dependency_map_safety_rejects_empty_candidate():
    record = {'paths': [], 'units': {}, 'complete': True}
    first, second = 'tests/test_first.py', 'tests/test_second.py'
    baseline = {'tests': {first: record, second: record}}
    inventory = {first, second}
    empty_losses = compare_dependency_map_safety(baseline, {'tests': {}}, set(), inventory)
    assert set(empty_losses) == inventory


def test_dependency_map_safety_names_missing_existing_test():
    record = {'paths': [], 'units': {}, 'complete': True}
    first, second = 'tests/test_first.py', 'tests/test_second.py'
    baseline = {'tests': {first: record, second: record}}
    losses = compare_dependency_map_safety(baseline, {'tests': {first: record}}, set(), {first, second})
    assert set(losses) == {second}


def test_dependency_map_safety_exempts_deleted_test():
    record = {'paths': [], 'units': {}, 'complete': True}
    first, second = 'tests/test_first.py', 'tests/test_second.py'
    baseline = {'tests': {first: record, second: record}}
    assert not compare_dependency_map_safety(baseline, {'tests': {first: record}}, set(), {first})


def test_dependency_map_safety_cli_reports_new_tests_without_failure():
    import json
    import tempfile
    from unittest.mock import patch
    from scripts.test.dependency_map_safety_comparison import dependency_map_safety_cli

    old, new = 'tests/test_first.py', 'tests/test_new.py'
    record = {'paths': [], 'units': {}, 'complete': True}
    baseline = {'tests': {old: record}, 'dirty': False, 'commit': 'baseline'}
    candidate = {'tests': {old: record, new: record}, 'dirty': False, 'commit': 'candidate'}
    with tempfile.TemporaryDirectory() as directory:
        baseline_path, candidate_path = Path(directory, 'baseline.json'), Path(directory, 'candidate.json')
        baseline_path.write_text(json.dumps(baseline))
        candidate_path.write_text(json.dumps(candidate))
        with patch('scripts.test.dependency_map_safety_comparison.subprocess.run') as run, \
                patch('builtins.print') as output:
            run.side_effect = lambda command, **kwargs: type('Result', (), {
                'stdout': (old + '\0' + new + '\0').encode() if 'ls-tree' in command else b''})()
            assert dependency_map_safety_cli([str(baseline_path), str(candidate_path)]) == 0
    assert new in ' '.join(str(call) for call in output.call_args_list)


def test_dependency_map_safety_cli_fails_for_inventory_omission():
    import json
    import tempfile
    from unittest.mock import patch
    from scripts.test.dependency_map_safety_comparison import dependency_map_safety_cli

    test_path = 'tests/test_existing.py'
    record = {'paths': [], 'units': {}, 'complete': True}
    baseline = {'tests': {test_path: record}, 'dirty': False, 'commit': 'baseline'}
    candidate = {'tests': {}, 'dirty': False, 'commit': 'candidate'}
    with tempfile.TemporaryDirectory() as directory:
        baseline_path, candidate_path = Path(directory, 'baseline.json'), Path(directory, 'candidate.json')
        baseline_path.write_text(json.dumps(baseline))
        candidate_path.write_text(json.dumps(candidate))
        with patch('scripts.test.dependency_map_safety_comparison.subprocess.run') as run, \
                patch('builtins.print') as output:
            run.side_effect = lambda command, **kwargs: type('Result', (), {
                'stdout': (test_path + '\0').encode() if 'ls-tree' in command else b''})()
            assert dependency_map_safety_cli([str(baseline_path), str(candidate_path)]) == 1
    assert test_path in ' '.join(str(call) for call in output.call_args_list)


def test_dependency_map_safety_cli_supports_script_and_module_entrypoints():
    import subprocess

    root = Path(__file__).resolve().parent.parent
    script = Path('scripts/test/dependency_map_safety_comparison.py')
    module = '.'.join(script.with_suffix('').parts)
    for entrypoint in ([str(script)], ['-m', module]):
        result = subprocess.run([sys.executable, *entrypoint, '--help'], cwd=root,
                                capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr
        assert 'baseline' in result.stdout and 'candidate' in result.stdout


def test_dependency_recording_keeps_state_dependent_scopes():
    import json
    import tempfile
    from scripts.test.test_dependency_recording import merge_dependency_process_records

    source = 'scripts/test/test_selection_plan.py'
    start = {'pid': 1, 'parent_pid': 0}
    exit_record = {'pid': 1, 'paths': [source], 'opened_paths': [], 'listed_directories': [], 'launches': [],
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
    assert result['paths'] == ['pyproject.toml', 'setup.py', source]
    assert result['opened_paths'] == [source]
    assert result['units'] == {source: ['<module>']}

    temporary_test = 'tests/tmpabcdefgh/test_fixture.py'
    records = {temporary_test: {'paths': [temporary_test, artifact], 'opened_paths': [artifact],
                                'units': {temporary_test: ['<module>'], artifact: ['<module>']}}}
    with patch.object(chunked_suite, 'dependency_dynamic_code_scope', return_value=([], [])):
        result = chunked_suite.chunked_dependency_map_envelope(records, 'commit', False)['tests'][temporary_test]
    assert result['paths'] == ['pyproject.toml', 'setup.py', artifact, temporary_test]
    assert result['opened_paths'] == [artifact]
    assert set(result['units']) == {temporary_test, artifact}


def test_generated_install_metadata_maps_to_always_full_configuration():
    from unittest.mock import patch
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts' / 'test'))
    from scripts.test import chunked_suite
    from scripts.test.test_dependency_map_reader import dependency_install_source_paths
    from scripts.test.test_selection_policy import choose_test_selection

    metadata = ['src/llm_spendguard.egg-info/entry_points.txt',
                'src/llm_spendguard.egg-info/direct_url.json']
    records = {'test': {'paths': metadata, 'opened_paths': metadata, 'units': {}}}
    with patch.object(chunked_suite, 'dependency_dynamic_code_scope', return_value=([], [])):
        result = chunked_suite.chunked_dependency_map_envelope(records, 'commit', False)['tests']['test']
    assert result['paths'] == ['pyproject.toml', 'setup.py']
    assert result['opened_paths'] == []
    for configuration in ('pyproject.toml', 'setup.py'):
        selection = choose_test_selection(None, {'tests/example.py'}, {configuration: 'M'}, None)
        assert selection['full'] and selection['tests'] == ['tests/example.py']
    assert dependency_install_source_paths(metadata, set(metadata)) == set(metadata)
    baseline = {'tests': {'test': {'paths': metadata, 'units': {}, 'complete': True}}}
    candidate = {'tests': {'test': dict(result, complete=True)}}
    assert compare_dependency_map_safety(baseline, candidate, set(), candidate['tests']) == {}
    baseline['tests']['test']['listed_directories'] = ['docs']
    losses = compare_dependency_map_safety(baseline, candidate, set(), candidate['tests'])
    assert losses['test']['missing_directories'] == ['docs'], losses


if __name__ == '__main__':
    test_dependency_map_safety_reports_losses_and_exempts_changed_sources()
    test_dependency_map_safety_ignores_reviewed_test_artifacts()
    test_dependency_map_safety_rejects_empty_candidate()
    test_dependency_map_safety_names_missing_existing_test()
    test_dependency_map_safety_exempts_deleted_test()
    test_dependency_map_safety_cli_reports_new_tests_without_failure()
    test_dependency_map_safety_cli_fails_for_inventory_omission()
    test_dependency_map_safety_cli_supports_script_and_module_entrypoints()
    test_dependency_recording_keeps_state_dependent_scopes()
    test_shared_dependency_envelope_excludes_artifacts()
    test_generated_install_metadata_maps_to_always_full_configuration()
