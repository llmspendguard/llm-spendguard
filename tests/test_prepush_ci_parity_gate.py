"""Regression guards for the shared chaos tier and clean interpreter check."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-prepush-ci-parity-gate-")
from pathlib import Path
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import chunked_suite, prepush_ci_parity_gate  # noqa: E402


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


if __name__ == '__main__':
    verify_prepush_rejects_startup_hook()
    verify_prepush_venv_matches_ci()
    verify_prepush_clean_leg_environment()
    verify_prepush_real_redirected_user_site()
    verify_prepush_help_exits_without_running()
    verify_chunked_chaos_stage_is_invoked()
    print('PASS pre-push clean interpreter and chaos stage guards')
