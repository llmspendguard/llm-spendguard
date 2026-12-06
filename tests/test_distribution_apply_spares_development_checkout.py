"""A real offline apply must leave an editable sibling checkout untouched."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from spendguard.platform import distribution, fleet

APPLY_FIXTURE_VERSION = "1.0.0"
APPLY_FIXTURE_GIT_NAME = "fixture"
APPLY_FIXTURE_GIT_EMAIL = "fixture@example.invalid"
APPLY_FIXTURE_TIMEOUT = 120


def apply_fixture_command(*args, env=None):
    return subprocess.run([str(arg) for arg in args], check=True, capture_output=True, text=True, env=env)


def apply_fixture_site_snapshot(site):
    files = sorted(path.relative_to(site).as_posix() for path in site.rglob('*') if path.is_file())
    contents = {name: (site / name).read_bytes() for name in files
                if name.endswith('.pth') or Path(name).name in {'sitecustomize.py', 'direct_url.json'}}
    return files, contents


def verify_distribution_apply_spares_development_checkout():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        home = root / 'home'
        home.mkdir()
        deployed = root / 'deployed'
        deployed.mkdir()
        (deployed / 'setup.py').write_text(
            'from setuptools import setup\n'
            f'setup(name="llm-spendguard", version="{APPLY_FIXTURE_VERSION}", packages=["spendguard"], package_dir={{"": "src"}})\n')
        package = deployed / 'src' / 'spendguard'
        package.mkdir(parents=True)
        (package / '__init__.py').write_text('')
        (package / 'platform').mkdir()
        (package / 'platform' / '__init__.py').write_text(f'__version__ = "{APPLY_FIXTURE_VERSION}"\n')
        apply_fixture_command('git', 'init', '-q', deployed)
        apply_fixture_command('git', '-C', deployed, 'add', '.')
        apply_fixture_command('git', '-C', deployed, '-c', f'user.name={APPLY_FIXTURE_GIT_NAME}', '-c',
                              f'user.email={APPLY_FIXTURE_GIT_EMAIL}', 'commit', '-qm', 'fixture')
        sha = apply_fixture_command('git', '-C', deployed, 'rev-parse', 'HEAD').stdout.strip()
        development = root / 'development'
        apply_fixture_command('git', '-C', deployed, 'worktree', 'add', '--detach', development)
        environment = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(home), PYTHONNOUSERSITE='1')
        environment.pop('PYTHONPATH', None)
        dev_venv, consumer_venv = root / 'dev-venv', root / 'consumer-venv'
        for venv, source, editable in ((dev_venv, development, True), (consumer_venv, deployed, False)):
            apply_fixture_command(sys.executable, '-m', 'venv', '--system-site-packages', venv, env=environment)
            python = venv / 'bin' / 'python'
            command = [python, '-m', 'pip', 'install', '--no-index', '--no-deps', '--no-build-isolation']
            if editable:
                command.append('-e')
            apply_fixture_command(*command, source, env=environment)
        wheelhouse = root / 'wheels'
        wheelhouse.mkdir()
        apply_fixture_command(dev_venv / 'bin' / 'python', '-m', 'pip', 'wheel', '--no-index', '--no-deps',
                              '--no-build-isolation', '--wheel-dir', wheelhouse, deployed, env=environment)
        wheel = next(wheelhouse.glob('*.whl'))
        site = next((dev_venv / 'lib').glob('python*/site-packages'))
        apply_fixture_command(dev_venv / 'bin' / 'python', '-c', 'import spendguard', env=environment)
        before = apply_fixture_site_snapshot(site)
        assert any(Path(name).name.startswith('__editable__') and name.endswith('.pth') for name in before[0])
        assert any(Path(name).name == 'direct_url.json' for name in before[0])
        def apply_fixture_git(*arguments):
            return apply_fixture_command('git', '-C', deployed, *arguments).stdout.strip()

        policy = {'probe_timeout_s': APPLY_FIXTURE_TIMEOUT, 'install_timeout_s': APPLY_FIXTURE_TIMEOUT}
        audit = {'consumers': [], 'pruned_at_depth': []}
        with patch.dict(os.environ, environment, clear=True), patch.object(distribution.config, 'HOME', home), \
             patch('spendguard.platform.host_scheduler_boundary.require_host_installation_consistency'), \
             patch.object(distribution.release, '_git_src', side_effect=apply_fixture_git), \
             patch.object(distribution, 'distribution_policy', return_value=policy), \
             patch.object(distribution.consumer_audit, 'audit_consumer_workspaces', return_value=audit), \
             patch.object(distribution.setup._platform_accessors, 'resolve_discover_host_spendguard_installations', return_value=[]), \
             patch.object(distribution, 'prepare_distribution_checkout', return_value=deployed), \
             patch.object(distribution, 'ensure_distribution_wheel', return_value=wheel), \
             patch.object(distribution, 'distribution_wheel_cache_path', return_value=wheelhouse), \
             patch.object(distribution, 'attest_distribution_api_consumers', return_value=[]), \
             patch.object(distribution, 'attest_distribution_daemons', return_value=[]), \
             patch.object(distribution, 'attest_distribution_host', return_value=distribution.distribution_surface_row('host', 'host', True, True)):
            distribution.release.promote_release(sha, allow_dirty=True)
            for venv in (dev_venv, consumer_venv):
                with patch.object(sys, 'executable', str(venv / 'bin' / 'python')), patch.object(sys, 'prefix', str(venv)):
                    assert fleet.register_enforcing_interpreter(), fleet._registration_failure
            with patch.object(sys, 'executable', str(dev_venv / 'bin' / 'python')), patch.object(sys, 'prefix', str(dev_venv)):
                result = distribution.distribute_fleet(settings={}, roots=[])
        after = apply_fixture_site_snapshot(site)
        assert before == after, 'development venv site-packages changed during apply'
        assert not (site / 'spendguard_gate_hook.pth').exists()
        assert not (site / 'sitecustomize.py').exists()
        rows = {row['surface']: row for row in result['surfaces']}
        dev_python = str(dev_venv / 'bin' / 'python')
        consumer_python = str(consumer_venv / 'bin' / 'python')
        assert rows[dev_python]['kind'] == 'development_checkout', rows
        assert dev_python not in result['summary']['stragglers'], result
        assert rows[consumer_python]['action_taken'] in {'wheel-installed', 'wheel-already-converged'}, rows
        assert (next((consumer_venv / 'lib').glob('python*/site-packages')) / 'sitecustomize.py').exists()
    print('PASS isolated distribution apply spares development checkout')


if __name__ == '__main__':
    verify_distribution_apply_spares_development_checkout()
