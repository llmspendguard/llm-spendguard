"""Regression guards for the shared chaos tier and clean interpreter check."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-prepush-ci-parity-gate-")
from pathlib import Path
import json
import os
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.test import chunked_suite, prepush_ci_parity_gate  # noqa: E402
from spendguard.platform import distribution  # noqa: E402

# A POSIX venv's own interpreter location: a fact of `python -m venv`, independent of the gate under test.
PREPUSH_FIXTURE_VENV_INTERPRETER = Path('bin') / 'python'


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


def prepush_fixture_dev_venv_python(checkout):
    """`distribute.dev_venv` (its schema default under the scratch home) under a checkout, plus the venv interpreter."""
    return checkout / str(distribution.distribution_config_value('dev_venv')) / PREPUSH_FIXTURE_VENV_INTERPRETER


def build_prepush_linked_worktree_layout(root):
    """A main checkout and a linked worktree, each with its own real but UNARMED `.venv.nosync` interpreter.

    The interpreters start Python with `-S`, so no startup hook can load: exactly what a worktree venv looks
    like after `spendguard distribute` disarms it, and what an unarmed configured dev venv looks like.
    """
    main_checkout, worktree = root / 'main', root / 'worktree'
    (main_checkout / '.git' / 'worktrees' / worktree.name).mkdir(parents=True)
    worktree.mkdir()
    (worktree / '.git').write_text(f'gitdir: {main_checkout / ".git" / "worktrees" / worktree.name}\n')
    for checkout in (main_checkout, worktree):
        python = prepush_fixture_dev_venv_python(checkout)
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\nexec "{sys.executable}" -S "$@"\n')
        python.chmod(0o755)
    return main_checkout.resolve(), worktree


def verify_prepush_hooked_leg_never_runs_unarmed():
    """The hooked leg must fail at preflight, naming the interpreter, rather than run unhooked (0.16.74 push)."""
    from io import StringIO
    from contextlib import redirect_stdout
    with TemporaryDirectory() as directory:
        main_checkout, worktree = build_prepush_linked_worktree_layout(Path(directory))
        legs = []
        def run_leg(label, python, env):
            legs.append((label, Path(python)))
            return 0
        output = StringIO()
        with patch.dict(os.environ, {'SPENDGUARD_TEST_SHADOW_DISABLED': '1'}), \
             patch.object(prepush_ci_parity_gate, 'PREPUSH_ROOT', worktree), \
             patch.object(prepush_ci_parity_gate, 'prepare_prepush_clean_interpreter', return_value=sys.executable), \
             patch.object(prepush_ci_parity_gate, 'run_prepush_suite_leg', side_effect=run_leg), \
             redirect_stdout(output):
            status = prepush_ci_parity_gate.prepush_parity_main()
        assert status == 1, output.getvalue()
        assert legs == [], f'a leg ran although the hooked interpreter is unarmed: {legs}'
        expected = prepush_fixture_dev_venv_python(main_checkout)
        assert 'not armed' in output.getvalue() and str(expected) in output.getvalue(), output.getvalue()


def verify_prepush_hooked_leg_uses_distribute_dev_venv():
    """From a linked worktree the hooked leg runs the venv distribute arms, never the worktree's own venv."""
    from spendguard.platform import setup
    with TemporaryDirectory() as directory:
        main_checkout, worktree = build_prepush_linked_worktree_layout(Path(directory))
        armed = prepush_fixture_dev_venv_python(main_checkout)
        with patch.object(prepush_ci_parity_gate, 'PREPUSH_ROOT', worktree):
            assert prepush_ci_parity_gate.prepush_development_interpreter_path() == armed
            with patch.object(distribution, 'distribution_config_value', return_value='custom-dev-venv'):
                assert prepush_ci_parity_gate.prepush_development_interpreter_path() == \
                    main_checkout / 'custom-dev-venv' / PREPUSH_FIXTURE_VENV_INTERPRETER
            legs = []
            def run_leg(label, python, env):
                legs.append((label, Path(python)))
                return 0
            with patch.dict(os.environ, {'SPENDGUARD_TEST_SHADOW_DISABLED': '1'}), \
                 patch.object(setup, '_startup_gate_active', return_value=True) as probe, \
                 patch.object(prepush_ci_parity_gate, 'prepare_prepush_clean_interpreter',
                              return_value=sys.executable), \
                 patch.object(prepush_ci_parity_gate, 'run_prepush_suite_leg', side_effect=run_leg):
                assert prepush_ci_parity_gate.prepush_parity_main() == 0
        assert probe.call_args.args[0] == str(armed)
        assert ('hooked development', armed) in legs, legs
        assert all(python != prepush_fixture_dev_venv_python(worktree) for _, python in legs), legs


def verify_prepush_help_exits_without_running():
    result = subprocess.run([sys.executable, str(Path(prepush_ci_parity_gate.__file__)), '--help'],
                            capture_output=True, text=True, check=True)
    assert 'usage:' in result.stdout
    assert '[hook-less CI]' not in result.stdout


def verify_chunked_chaos_stage_is_invoked():
    import inspect
    assert 'run_chunked_chaos_stage(runner_budget_scale)' in inspect.getsource(chunked_suite.main)


def verify_prepush_shares_one_selection_between_legs():
    selection = {'tests': ['tests/test_example.py'], 'reason': 'fixture', 'full': False}
    seen = []
    def run_leg(label, python, env):
        del label, python
        seen.append((env[chunked_suite.CHUNKED_SELECTION_FILE_ENV],
                     json.loads(Path(env[chunked_suite.CHUNKED_SELECTION_FILE_ENV]).read_text())))
        return 0
    with patch.dict(os.environ, {'SPENDGUARD_TEST_SHADOW_DISABLED': '1'}), \
         patch.object(prepush_ci_parity_gate, 'prepush_resolve_selection', return_value=selection) as resolve, \
         patch.object(prepush_ci_parity_gate, 'prepare_prepush_armed_development_interpreter',
                      return_value=Path(sys.executable)), \
         patch.object(prepush_ci_parity_gate, 'prepare_prepush_clean_interpreter', return_value=sys.executable), \
         patch.object(prepush_ci_parity_gate, 'run_prepush_suite_leg', side_effect=run_leg):
        assert prepush_ci_parity_gate.prepush_parity_main() == 0
        assert resolve.call_count == 1
        assert len(seen) == 2 and seen[0] == seen[1] and seen[0][1] == selection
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
    assert len(seen) == 2 and seen[0] == seen[1]
    assert not seen[0]['full'] and mapped in seen[0]['tests'] and len(seen[0]['tests']) < len(suite)


if __name__ == '__main__':
    verify_prepush_rejects_startup_hook()
    verify_prepush_venv_matches_ci()
    verify_prepush_clean_leg_environment()
    verify_prepush_real_redirected_user_site()
    verify_prepush_help_exits_without_running()
    verify_prepush_hooked_leg_never_runs_unarmed()
    verify_prepush_hooked_leg_uses_distribute_dev_venv()
    verify_chunked_chaos_stage_is_invoked()
    verify_prepush_shares_one_selection_between_legs()
    verify_prepush_script_uses_real_merge_base_policy()
    print('PASS pre-push clean interpreter and chaos stage guards')
