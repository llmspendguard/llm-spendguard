"""Pins for shadow isolation, ancestry, retention, and recording refusal."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-shadow-gate-observation-pins-', enabled=__name__ == "__main__")
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest import SkipTest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import chunked_suite as runner, prepush_ci_parity_gate as gate, shadow_test_selection as shadow  # noqa: E402


@patch.dict(os.environ, {'SPENDGUARD_TEST_SHADOW_DISABLED': ''})
def verify_shadow_gate_exception_pin():
    output = io.StringIO()
    with (patch.object(gate, 'prepare_prepush_clean_interpreter', return_value=Path(sys.executable)),
          patch.object(gate, 'prepare_prepush_armed_development_interpreter', return_value=Path(sys.executable)),
          patch.object(gate, 'run_prepush_suite_leg', side_effect=[7, 0]),
          patch.object(gate, 'prepush_bounded_observation', side_effect=RuntimeError('shadow boom')),
          redirect_stdout(output)):
        assert gate.prepush_parity_main() == 1
    assert '[gate] FAIL' in output.getvalue()
    assert 'shadow boom' in output.getvalue()


def verify_shadow_ancestry_retention_pin():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        entries = [dict(commit=commit, mode=mode, file=commit + mode) for commit, mode in
                   [('a', shadow.SHADOW_MODES[0]), ('b', shadow.SHADOW_MODES[1]),
                    ('c', shadow.SHADOW_MODES[0]), ('d', shadow.SHADOW_MODES[1])]]
        for entry in entries:
            (root / entry['file']).write_text('{}')
        (root / shadow.SHADOW_MANIFEST_NAME).write_text(json.dumps({'maps': entries}))
        def ancestor(*args, **kwargs):
            return subprocess.CompletedProcess(args, 1 if args[2] == 'c' else 0, b'', b'')
        with patch.object(shadow, 'shadow_git', side_effect=ancestor):
            assert shadow.shadow_ancestor_map(root, shadow.SHADOW_MODES[0], 'head')['commit'] == 'a'
        kept = shadow.shadow_prune_maps(root, entries, 1)
        assert {entry['commit'] for entry in kept} == {'c', 'd'}
        assert all((root / entry['file']).exists() for entry in kept)


def verify_shadow_dirty_refusal_pin():
    with patch.object(shadow, 'shadow_git', return_value=subprocess.CompletedProcess([], 0, b'dirty', b'')), \
         patch.object(shadow, 'shadow_state_directory', side_effect=AssertionError('wrote state')):
        try:
            shadow.shadow_record_both_modes()
        except RuntimeError as error:
            assert 'clean tree' in str(error)
        else:
            raise AssertionError('dirty recording was accepted')


def verify_shadow_miss_log_pin():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        test, path = 'tests/a.py', 'src/import_only.py'
        dependency_map = {'tests': {test: {'paths': [path], 'units': {path: ['<module>']}, 'complete': True}}}
        result = shadow.shadow_policy_selection(dependency_map, {test}, {path: 'value = 1\n'},
                                                {path: 'value = 2\n'}, {path})
        git = subprocess.CompletedProcess([], 0, b'head', b'')
        with patch.object(shadow, 'shadow_state_directory', return_value=root), \
             patch.object(shadow, 'shadow_git', return_value=git), \
             patch.object(shadow, 'shadow_ancestor_map', return_value=None), \
             patch.object(shadow, 'shadow_policy_selection', return_value=result), redirect_stdout(io.StringIO()):
            shadow.shadow_observe_leg(shadow.SHADOW_MODES[0], ['tests/a.py'])
        record = json.loads((root / shadow.SHADOW_LOG_NAME).read_text())
        assert record['misses']['conservative'] == []
        assert record['misses']['narrow'] == ['tests/a.py']


def verify_shadow_recording_scratch_pin():
    with tempfile.TemporaryDirectory() as directory:
        state = Path(directory) / ('s' * runner.DARWIN_AF_UNIX_SUN_PATH_CAPACITY_BYTES)
        seen = []
        def fake_git(*args, **kwargs):
            return subprocess.CompletedProcess(args, 0, b'' if args[0] == 'status' else b'head', b'')
        def fake_leg(mode, python, env):
            probe = ("import tempfile, shutil; from scripts.test import chunked_suite as r; "
                     "p = tempfile.mkdtemp(prefix=r.SCRATCH_HOME_PREFIX, dir=r.GATE_SHORT_TMPDIR_BASE); "
                     "r.validate_gate_broker_socket_path_capacity(p, p); shutil.rmtree(p)")
            subprocess.run([str(python), '-c', probe], env=env, cwd=gate.PREPUSH_ROOT, check=True)
            assert not Path(env['SPENDGUARD_TEST_DEPENDENCY_MAP']).is_relative_to(state)
            Path(env['SPENDGUARD_TEST_DEPENDENCY_MAP']).write_text(json.dumps({'commit': 'head', 'dirty': False, 'tests': {}}))
            Path(env['SPENDGUARD_TEST_SHADOW_RESULT']).write_text(json.dumps(
                {'completed': True, 'recording_completed': True, 'failing_files': []}))
            seen.append(mode)
            return 0
        with patch.object(shadow, 'shadow_state_directory', return_value=state), \
             patch.object(shadow, 'shadow_git', side_effect=fake_git), \
             patch.object(gate, 'prepare_prepush_clean_interpreter', return_value=Path(sys.executable)), \
             patch.object(gate, 'prepare_prepush_armed_development_interpreter', return_value=Path(sys.executable)), \
             patch.object(gate, 'run_prepush_suite_leg', side_effect=fake_leg), redirect_stdout(io.StringIO()):
            shadow.shadow_record_both_modes()
        assert tuple(seen) == shadow.SHADOW_MODES
        assert all((state / entry['file']).is_file() for entry in shadow.shadow_manifest_entries(state))


def verify_shadow_failed_leg_never_publishes_map_pin():
    with tempfile.TemporaryDirectory() as directory:
        state = Path(directory)
        def fake_git(*args, **kwargs):
            return subprocess.CompletedProcess(args, 0, b'' if args[0] == 'status' else b'head', b'')
        def failed_leg(mode, python, env):
            Path(env['SPENDGUARD_TEST_DEPENDENCY_MAP']).write_text(json.dumps({'commit': 'head', 'dirty': False}))
            Path(env['SPENDGUARD_TEST_SHADOW_RESULT']).write_text(json.dumps(
                {'completed': True, 'failing_files': ['tests/test_failed.py']}))
            return 1
        with patch.object(shadow, 'shadow_state_directory', return_value=state), \
             patch.object(shadow, 'shadow_git', side_effect=fake_git), \
             patch.object(gate, 'prepare_prepush_clean_interpreter', return_value=Path(sys.executable)), \
             patch.object(gate, 'prepare_prepush_armed_development_interpreter', return_value=Path(sys.executable)), \
             patch.object(gate, 'run_prepush_suite_leg', side_effect=failed_leg), redirect_stdout(io.StringIO()):
            try:
                shadow.shadow_record_both_modes()
            except RuntimeError as error:
                assert 'did not run to completion' in str(error)
            else:
                raise AssertionError('failed leg accepted')
        assert shadow.shadow_ancestor_map(state, shadow.SHADOW_MODES[0], 'head') is None
        assert not list(state.glob('*.json'))


def verify_shadow_completed_failure_publishes_incomplete_pin():
    with tempfile.TemporaryDirectory() as directory:
        state = Path(directory)
        failed = 'tests/test_failed.py'
        other = 'tests/test_other.py'
        path = 'src/example.py'
        def fake_git(*args, **kwargs):
            return subprocess.CompletedProcess(args, 0, b'' if args[0] == 'status' else b'head', b'')
        def completed_leg(mode, python, env):
            records = {name: {'complete': True, 'units': {path: ['f']}, 'paths': [path]}
                       for name in (failed, other)}
            records[failed]['units'] = {}
            Path(env['SPENDGUARD_TEST_DEPENDENCY_MAP']).write_text(json.dumps(
                {'commit': 'head', 'dirty': False, 'tests': records}))
            Path(env['SPENDGUARD_TEST_SHADOW_RESULT']).write_text(json.dumps(
                {'completed': True, 'recording_completed': True, 'failing_files': [failed]}))
            return 1
        output = io.StringIO()
        with (patch.object(shadow, 'shadow_state_directory', return_value=state),
              patch.object(shadow, 'shadow_git', side_effect=fake_git),
              patch.object(gate, 'prepare_prepush_clean_interpreter', return_value=Path(sys.executable)),
              patch.object(gate, 'prepare_prepush_armed_development_interpreter', return_value=Path(sys.executable)),
              patch.object(gate, 'run_prepush_suite_leg', side_effect=completed_leg), redirect_stdout(output)):
            shadow.shadow_record_both_modes()
        entries = shadow.shadow_manifest_entries(state)
        assert len(entries) == len(shadow.SHADOW_MODES)
        for entry in entries:
            assert entry['failing_files'] == [failed] and entry['failed_file_count'] == 1
            recorded = json.loads((state / entry['file']).read_text())
            assert not recorded['tests'][failed]['complete']
            assert 'failed during recording' in recorded['tests'][failed]['reasons']
            selection = shadow.shadow_policy_selection(recorded, {failed, other},
                {path: 'def f():\n    return 1\n'}, {path: 'def f():\n    return 2\n'}, {path})
            assert failed in selection['conservative'] and failed in selection['narrow']
        assert output.getvalue().count(failed) == len(shadow.SHADOW_MODES)


def verify_shadow_recording_real_interpreters_pin():
    if not gate.prepush_development_interpreter_path().is_file():
        raise SkipTest(f'hooked development interpreter unavailable: {gate.prepush_development_interpreter_path()}')
    if (not gate.PREPUSH_STAMP.is_file() or not (gate.PREPUSH_CACHE / 'bin' / 'python').exists()
            or gate.PREPUSH_STAMP.read_text() != gate.prepush_dependency_fingerprint(gate.PREPUSH_ROOT)):
        raise SkipTest('hook-less interpreter cache unavailable or stale')
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        probe = root / 'probe.py'
        probe.write_text("import json, os, pathlib, sys\n"
                         "pathlib.Path(os.environ['SPENDGUARD_TEST_DEPENDENCY_MAP']).write_text("
                         "json.dumps({'commit': os.environ['SHADOW_PROBE_COMMIT'], 'dirty': False, "
                         "'tests': {}, 'hook': getattr(sys.modules.get('sitecustomize'), '__file__', None)}))\n"
                         "pathlib.Path(os.environ['SPENDGUARD_TEST_SHADOW_RESULT']).write_text("
                         "json.dumps({'completed': True, 'recording_completed': True, 'failing_files': []}))\n")
        commit = 'fixture'
        def fake_git(*args, **kwargs):
            return subprocess.CompletedProcess(args, 0, b'' if args[0] == 'status' else commit.encode(), b'')
        with patch.object(shadow, 'shadow_state_directory', return_value=root), \
             patch.object(shadow, 'shadow_git', side_effect=fake_git), \
             patch.object(gate, 'PREPUSH_RUNNER', probe), \
             patch.dict('os.environ', {'SHADOW_PROBE_COMMIT': commit}), redirect_stdout(io.StringIO()):
            try:
                shadow.shadow_record_both_modes()
            except (OSError, subprocess.CalledProcessError, RuntimeError) as error:
                if 'startup hook present' in str(error):
                    raise SkipTest(f'hook-less interpreter unavailable: {error}') from error
                raise
        entries = shadow.shadow_manifest_entries(root)
        hooks = {entry['mode']: json.loads((root / entry['file']).read_text())['hook'] for entry in entries}
        assert hooks[shadow.SHADOW_MODES[0]] is None
        assert hooks[shadow.SHADOW_MODES[1]] is not None


def run_shadow_real_interpreter_probe():
    try:
        verify_shadow_recording_real_interpreters_pin()
    except SkipTest as error:
        print(f'could not evaluate recording interpreter probe: {error}')
        return 1
    return 0


def verify_shadow_unavailable_interpreter_reports_failure_pin():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        script = (
            'import runpy, sys\n'
            'from pathlib import Path\n'
            'sys.path.insert(0, str(Path(sys.argv[2]).parent))\n'
            'from scripts.test import prepush_ci_parity_gate as gate\n'
            'gate.prepush_development_interpreter_path = lambda: Path(sys.executable)\n'
            'gate.PREPUSH_STAMP = Path(sys.argv[1]) / "missing-stamp"\n'
            'pins = runpy.run_path(sys.argv[2])\n'
            'sys.exit(pins["run_shadow_real_interpreter_probe"]())\n'
        )
        result = subprocess.run([sys.executable, '-c', script, str(root), __file__],
                                cwd=gate.PREPUSH_ROOT, text=True, capture_output=True)
        assert result.returncode != 0, result.stdout
        assert 'could not evaluate' in result.stdout
        assert 'hook-less interpreter cache unavailable or stale' in result.stdout
        assert 'shadow gate pins passed' not in result.stdout


def verify_shadow_push_summary_pin():
    records = [
        {'run_id': 'paired', 'head': 'paired', 'mode': shadow.SHADOW_MODES[0], 'suite_size': 4,
         'selected': {'conservative': 4, 'narrow': 2}, 'reason': 'missing map',
         'misses': {'conservative': [], 'narrow': ['tests/missed.py']}},
        {'run_id': 'paired', 'head': 'paired', 'mode': shadow.SHADOW_MODES[1], 'suite_size': 4,
         'selected': {'conservative': 4, 'narrow': 4}, 'reason': 'missing map', 'misses': {}},
        {'run_id': 'single', 'head': 'single', 'mode': shadow.SHADOW_MODES[0], 'suite_size': 4,
         'selected': {'conservative': 2, 'narrow': 1}, 'reason': None, 'misses': {}},
    ]
    output = io.StringIO()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / shadow.SHADOW_LOG_NAME).write_text(''.join(json.dumps(record) + '\n' for record in records))
        with patch.object(shadow, 'shadow_state_directory', return_value=root), redirect_stdout(output):
            shadow.shadow_print_summary()
    result = output.getvalue()
    assert '2 pushes, 3 legs' in result
    assert 'mean 58.3%, median 50.0%' in result
    assert f'push single: 1 legs ({shadow.SHADOW_MODES[0]})' in result
    assert 'forced whole suite: 1 pushes' in result
    assert f'forced paired {shadow.SHADOW_MODES[0]}: missing map' in result
    assert f'MISS paired {shadow.SHADOW_MODES[0]} tests/missed.py' in result
    assert 'data and import opens' in result and 'module-execution units' in result


def verify_shadow_bad_log_lines_pin():
    record = {'run_id': 'one', 'head': 'head', 'mode': shadow.SHADOW_MODES[0],
              'suite_size': 1, 'selected': {'conservative': 1, 'narrow': 0},
              'misses': {'conservative': [], 'narrow': ['tests/missed.py']}}
    output = io.StringIO()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / shadow.SHADOW_LOG_NAME).write_text(json.dumps(record) + '\n{bad\n' + json.dumps(record) + '\n{')
        with patch.object(shadow, 'shadow_state_directory', return_value=root), redirect_stdout(output):
            shadow.shadow_print_summary()
    assert '2 unreadable' in output.getvalue() and '2, 4' in output.getvalue()
    assert output.getvalue().count('MISS head') == 2


def verify_shadow_same_head_separate_runs_pin():
    records = [{'run_id': run_id, 'head': 'same', 'mode': mode} for run_id, mode in
               [('first', shadow.SHADOW_MODES[0]), ('second', shadow.SHADOW_MODES[1])]]
    output = io.StringIO()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / shadow.SHADOW_LOG_NAME).write_text(''.join(json.dumps(record) + '\n' for record in records))
        with patch.object(shadow, 'shadow_state_directory', return_value=root), redirect_stdout(output):
            shadow.shadow_print_summary()
    assert '2 pushes, 2 legs' in output.getvalue()


def verify_shadow_runner_failure_survives_exception():
    with tempfile.TemporaryDirectory() as directory:
        result = Path(directory) / 'result.json'
        files = [str(Path(directory) / name) for name in ('test_failure.py', 'test_later.py')]
        with (patch.object(runner, '_test_files', return_value=files),
              patch.object(runner, 'defined_case_reachability_failures', return_value={}),
              patch.object(runner, '_chunked_timed_file', side_effect=[((1, '', ''), 1), RuntimeError('later')]),
              patch.object(runner.subprocess, 'run', return_value=SimpleNamespace(returncode=0)),
              patch.dict(os.environ, {runner.SHADOW_RESULT_ENV: str(result)}),
              redirect_stdout(io.StringIO())):
            try:
                runner.main(['--sequential'])
            except RuntimeError as error:
                assert str(error) == 'later'
            else:
                raise AssertionError('expected runner exception')
        record = json.loads(result.read_text())
        assert record['failing_files'] == ['tests/' + Path(files[0]).name]
        assert record['completed'] is False


if __name__ == '__main__':
    verify_shadow_gate_exception_pin()
    verify_shadow_ancestry_retention_pin()
    verify_shadow_dirty_refusal_pin()
    verify_shadow_miss_log_pin()
    verify_shadow_recording_scratch_pin()
    verify_shadow_failed_leg_never_publishes_map_pin()
    verify_shadow_completed_failure_publishes_incomplete_pin()
    interpreter_probe_skipped = run_shadow_real_interpreter_probe()
    verify_shadow_unavailable_interpreter_reports_failure_pin()
    verify_shadow_push_summary_pin()
    verify_shadow_bad_log_lines_pin()
    verify_shadow_same_head_separate_runs_pin()
    verify_shadow_runner_failure_survives_exception()
    print('shadow gate pins passed' if not interpreter_probe_skipped else 'shadow gate independent pins passed; interpreter probe skipped')
