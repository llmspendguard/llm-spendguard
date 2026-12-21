"""Regression guards for the shared chaos tier and clean interpreter check."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-prepush-ci-parity-gate-")
from pathlib import Path
import json
import contextlib
import io
import os
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import chunked_suite, prepush_ci_parity_gate  # noqa: E402


def verify_chunked_script_output_failure_parity():
    with TemporaryDirectory() as directory:
        fixture = Path(directory) / 'fixture.py'
        for text, expected in (('[FAIL] x', 1), ('FAIL: x', 1), ('PASS', 0)):
            fixture.write_text(f'print({text!r})\n')
            for options in ([], ['--sequential']):
                output = io.StringIO()
                with (patch.object(chunked_suite, '_test_files', return_value=[str(fixture)]),
                      patch.object(chunked_suite, 'TESTS', directory),
                      patch.object(chunked_suite, 'prepare_chunked_tiktoken_cache'),
                      patch.object(chunked_suite, 'defined_case_reachability_failures', return_value={}),
                      patch.object(chunked_suite, 'measure_isolated_runner_budget_scale', return_value=(0, 1)),
                      patch.object(chunked_suite, 'run_chunked_chaos_stage', return_value=0),
                      patch.object(chunked_suite, '_chunked_write_owned_duration_cache'),
                      patch.object(chunked_suite, '_chunked_manifest_payload'),
                      contextlib.redirect_stdout(output)):
                    result = chunked_suite.main(options)
                assert result == expected, (text, options, output.getvalue())


def verify_prepush_verdict_identity_guard():
    prepush_ci_parity_gate.verify_prepush_script_verdict_identity()
    assert chunked_suite.runner_script_failed(1, '')
    assert not chunked_suite.runner_script_failed(0, 'PASS')
    with patch.object(chunked_suite, 'runner_script_failed', lambda _rc, _out: False):
        try:
            prepush_ci_parity_gate.verify_prepush_script_verdict_identity()
        except RuntimeError:
            pass
        else:
            raise AssertionError('divergent script predicates were accepted')


def verify_prepush_rejects_startup_hook():
    with TemporaryDirectory() as system_site, TemporaryDirectory() as user_site:
        class ProbeResult:
            stdout = json.dumps({'enabled': True, 'directories': [system_site, user_site]})
        with patch.object(prepush_ci_parity_gate.subprocess, 'run', return_value=ProbeResult()):
            prepush_ci_parity_gate.verify_prepush_hook_absence(sys.executable, {})
            for directory in (system_site, user_site):
                hook = Path(directory) / prepush_ci_parity_gate.PREPUSH_HOOK_NAMES[0]
                hook.write_text('# fixture')
                try:
                    prepush_ci_parity_gate.verify_prepush_hook_absence(sys.executable, {})
                except RuntimeError as error:
                    assert str(hook) in str(error)
                else:
                    raise AssertionError('startup hook was accepted')
                hook.unlink()
            ProbeResult.stdout = json.dumps({'enabled': False, 'directories': []})
            prepush_ci_parity_gate.verify_prepush_hook_absence(sys.executable, {})


def verify_prepush_venv_matches_ci():
    workflow = (prepush_ci_parity_gate.PREPUSH_ROOT / '.github/workflows/ci.yml').read_text()
    ci_venv_line = next(line for line in workflow.splitlines() if 'uv venv --python ' in line)
    assert '--system-site-packages' not in ci_venv_line
    with TemporaryDirectory() as cache:
        cache_path = Path(cache) / 'venv'
        with patch.object(prepush_ci_parity_gate, 'PREPUSH_CACHE', cache_path), \
             patch.object(prepush_ci_parity_gate, 'PREPUSH_STAMP', cache_path / 'stamp'), \
             patch.object(prepush_ci_parity_gate.subprocess, 'run') as run, \
             patch.object(prepush_ci_parity_gate.shutil, 'rmtree'), \
             patch.object(prepush_ci_parity_gate, 'verify_prepush_hook_absence'):
            cache_path.mkdir()
            prepush_ci_parity_gate.prepare_prepush_clean_interpreter({})
        venv_command = run.call_args_list[0].args[0]
        assert venv_command == [sys.executable, '-m', 'venv', str(cache_path)]


def verify_prepush_clean_leg_environment():
    captured = {}
    def prepare(env):
        captured['env'] = env.copy()
        assert Path(env['PYTHONUSERBASE']).is_dir()
        assert not list(Path(env['PYTHONUSERBASE']).iterdir())
        return sys.executable
    def run_leg(label, python, env):
        if label == 'hook-less CI':
            assert env == captured['env']
            assert 'PYTHONNOUSERSITE' not in env
        return 0
    with patch.dict(os.environ, {'PYTHONNOUSERSITE': '1'}), \
         patch.object(prepush_ci_parity_gate, 'prepare_prepush_clean_interpreter', side_effect=prepare), \
         patch.object(prepush_ci_parity_gate, 'prepare_prepush_armed_development_interpreter',
                      return_value=Path(sys.executable)), \
         patch.object(prepush_ci_parity_gate, 'run_prepush_suite_leg', side_effect=run_leg):
        assert prepush_ci_parity_gate.prepush_parity_main() == 0
    assert not Path(captured['env']['PYTHONUSERBASE']).exists()


def verify_prepush_real_redirected_user_site():
    with TemporaryDirectory() as userbase, TemporaryDirectory() as venv_root:
        env = os.environ.copy()
        env.pop('PYTHONNOUSERSITE', None)
        env['PYTHONUSERBASE'] = userbase
        subprocess.run([sys.executable, '-m', 'venv', venv_root], env=env, check=True)
        python = str(Path(venv_root) / 'bin' / 'python')
        site_path = Path(subprocess.check_output(
            [python, '-c', 'import site; print(site.getusersitepackages())'], env=env, text=True).strip())
        site_path.mkdir(parents=True)
        hook = site_path / prepush_ci_parity_gate.PREPUSH_HOOK_NAMES[1]
        hook.write_text('# fixture')
        try:
            prepush_ci_parity_gate.verify_prepush_hook_absence(python, env)
        except RuntimeError as error:
            assert str(hook) in str(error)
        else:
            raise AssertionError('redirected user-site hook was accepted')


def verify_prepush_help_exits_without_running():
    result = subprocess.run([sys.executable, str(Path(prepush_ci_parity_gate.__file__)), '--help'],
                            capture_output=True, text=True, check=True)
    assert 'usage:' in result.stdout
    assert '[hook-less CI]' not in result.stdout


def verify_chunked_chaos_stage_is_invoked():
    import inspect
    assert 'run_chunked_chaos_stage(runner_budget_scale)' in inspect.getsource(chunked_suite.main)


def verify_prepush_runs_one_selected_ci_mode():
    selection = {'tests': ['tests/test_example.py'], 'reason': 'fixture', 'full': False}
    seen = []
    def run_leg(label, python, env):
        assert label == 'hook-less CI'
        del python
        seen.append((env[chunked_suite.CHUNKED_SELECTION_FILE_ENV],
                     json.loads(Path(env[chunked_suite.CHUNKED_SELECTION_FILE_ENV]).read_text())))
        return 0
    with patch.dict(os.environ, {'SPENDGUARD_TEST_SHADOW_DISABLED': '1'}), \
         patch.object(prepush_ci_parity_gate, 'prepush_resolve_selection', return_value=selection) as resolve, \
         patch.object(prepush_ci_parity_gate, 'prepare_prepush_armed_development_interpreter',
                      side_effect=AssertionError('unexpected hooked mode')), \
         patch.object(prepush_ci_parity_gate, 'prepare_prepush_clean_interpreter', return_value=sys.executable), \
         patch.object(prepush_ci_parity_gate, 'run_prepush_suite_leg', side_effect=run_leg):
        assert prepush_ci_parity_gate.prepush_parity_main() == 0
        assert resolve.call_count == 1
        assert len(seen) == 1 and seen[0][1] == selection
        assert prepush_ci_parity_gate.prepush_parity_main(force_full=True) == 0
        assert resolve.call_args.kwargs == {'force_full': True}


def verify_prepush_script_uses_real_merge_base_policy():
    from scripts.test import test_selection_plan, test_selection_policy
    script = runpy.run_path(str(prepush_ci_parity_gate.PREPUSH_ROOT / 'scripts/test/prepush_ci_parity_gate.py'))
    suite = test_selection_plan.selection_test_inventory(
        str(path.relative_to(prepush_ci_parity_gate.PREPUSH_ROOT))
        for path in (prepush_ci_parity_gate.PREPUSH_ROOT / 'tests').glob('test_*.py'))
    mapped = next(name for name in suite if name not in test_selection_policy.CORE_TEST_REASONS)
    changed_path = 'src/selection_fixture.py'
    base = 'fixture-base'
    dependency_map = {'commit': base, 'dirty': False,
                      'tests': {name: {'paths': [changed_path] if name == mapped else [], 'complete': True}
                                for name in suite}}
    def fixture_git(_repo, *args):
        if args[0] == 'merge-base':
            return base
        if args[0] == 'ls-tree':
            return '\n'.join(suite)
        if args[0] == 'diff':
            return 'M\t' + changed_path
        return ''
    seen = []
    def fixture_leg(_label, _python, env):
        seen.append(json.loads(Path(env[chunked_suite.CHUNKED_SELECTION_FILE_ENV]).read_text()))
        return 0
    with (patch.object(test_selection_plan, 'selection_git', side_effect=fixture_git),
          patch.object(test_selection_plan, 'selection_download_map', return_value=dependency_map),
          patch.dict(os.environ, {'SPENDGUARD_TEST_SHADOW_DISABLED': '1'}),
          patch.dict(script['prepush_parity_main'].__globals__, {
              'prepare_prepush_armed_development_interpreter': lambda: Path(sys.executable),
              'prepare_prepush_clean_interpreter': lambda _env: sys.executable,
              'run_prepush_suite_leg': fixture_leg})):
        assert script['prepush_parity_main']() == 0
    assert len(seen) == 1
    assert not seen[0]['full'] and mapped in seen[0]['tests'] and len(seen[0]['tests']) < len(suite)


if __name__ == '__main__':
    verify_chunked_script_output_failure_parity()
    verify_prepush_verdict_identity_guard()
    verify_prepush_rejects_startup_hook()
    verify_prepush_venv_matches_ci()
    verify_prepush_clean_leg_environment()
    verify_prepush_real_redirected_user_site()
    verify_prepush_help_exits_without_running()
    verify_chunked_chaos_stage_is_invoked()
    verify_prepush_runs_one_selected_ci_mode()
    verify_prepush_script_uses_real_merge_base_policy()
    print('PASS pre-push clean interpreter and chaos stage guards')
