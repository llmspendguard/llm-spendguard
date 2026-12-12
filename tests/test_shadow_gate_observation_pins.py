"""Pins for shadow isolation, ancestry, retention, and recording refusal."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import prepush_ci_parity_gate as gate, shadow_test_selection as shadow  # noqa: E402


def verify_shadow_gate_exception_pin():
    output = io.StringIO()
    def fake_run(command, cwd, env):
        Path(env['SPENDGUARD_TEST_SHADOW_RESULT']).write_text(json.dumps({'failing_files': []}))
        return subprocess.CompletedProcess(command, 7)
    with tempfile.TemporaryDirectory() as directory, \
         patch.object(shadow, 'shadow_state_directory', return_value=Path(directory)), \
         patch.object(gate.subprocess, 'run', side_effect=fake_run), \
         patch.object(shadow, 'shadow_observe_leg', side_effect=RuntimeError('shadow boom')), \
         redirect_stdout(output):
        assert gate.run_prepush_suite_leg('hooked development', Path(sys.executable), {}) == 7
    assert '[hooked development] FAIL:' in output.getvalue()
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
        result = {'conservative': {'tests/a.py'}, 'narrow': set(), 'incomplete': set(), 'new': set(), 'reason': None}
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
        state = Path(directory)
        seen = []
        def fake_git(*args, **kwargs):
            return subprocess.CompletedProcess(args, 0, b'' if args[0] == 'status' else b'head', b'')
        def fake_leg(mode, python, env):
            assert Path(env['TMPDIR']).is_relative_to(state)
            assert Path(env['SPENDGUARD_TEST_DEPENDENCY_MAP']).is_relative_to(state)
            if mode == shadow.SHADOW_MODES[0]:
                assert env['PYTHONUSERBASE'] == env['TMPDIR']
            Path(env['SPENDGUARD_TEST_DEPENDENCY_MAP']).write_text(json.dumps({'commit': 'head', 'dirty': False}))
            seen.append(mode)
            return 0
        with patch.object(shadow, 'shadow_state_directory', return_value=state), \
             patch.object(shadow, 'shadow_git', side_effect=fake_git), \
             patch.object(gate, 'prepare_prepush_clean_interpreter', return_value=Path(sys.executable)), \
             patch.object(gate, 'run_prepush_suite_leg', side_effect=fake_leg), \
             patch.object(tempfile, 'gettempdir', side_effect=AssertionError('OS temp used')), \
             redirect_stdout(io.StringIO()):
            shadow.shadow_record_both_modes()
        assert tuple(seen) == shadow.SHADOW_MODES


def verify_shadow_push_summary_pin():
    records = [
        {'head': 'paired', 'mode': shadow.SHADOW_MODES[0], 'suite_size': 4,
         'selected': {'conservative': 4, 'narrow': 2}, 'reason': 'missing map',
         'misses': {'conservative': [], 'narrow': ['tests/missed.py']}},
        {'head': 'paired', 'mode': shadow.SHADOW_MODES[1], 'suite_size': 4,
         'selected': {'conservative': 4, 'narrow': 4}, 'reason': 'missing map', 'misses': {}},
        {'head': 'single', 'mode': shadow.SHADOW_MODES[0], 'suite_size': 4,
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


if __name__ == '__main__':
    verify_shadow_gate_exception_pin()
    verify_shadow_ancestry_retention_pin()
    verify_shadow_dirty_refusal_pin()
    verify_shadow_miss_log_pin()
    verify_shadow_recording_scratch_pin()
    verify_shadow_push_summary_pin()
    print('shadow gate pins passed')
