"""A real offline apply must leave an editable sibling checkout untouched."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-apply-spares-development-checkout-", enabled=__name__ == "__main__")
import os
import contextlib
import hashlib
from pathlib import Path
import site
import subprocess
import sys
import sysconfig
import tempfile
from unittest.mock import patch

from spendguard.platform import distribution, fleet, offline_python_build

APPLY_FIXTURE_VERSION = "1.0.0"
APPLY_FIXTURE_GIT_NAME = "fixture"
APPLY_FIXTURE_GIT_EMAIL = "fixture@example.invalid"
APPLY_FIXTURE_TIMEOUT = 120
INTERPRETER_BYTECODE_CACHE_DIRECTORY = '__pycache__'
INTERPRETER_BYTECODE_SUFFIX = '.pyc'


def apply_fixture_command(*args, env=None):
    return subprocess.run([str(arg) for arg in args], check=True, capture_output=True, text=True, env=env)


def apply_fixture_site_snapshot(site):
    files = sorted(path.relative_to(site).as_posix() for path in site.rglob('*') if path.is_file())
    contents = {name: (site / name).read_bytes() for name in files
                if name.endswith('.pth') or Path(name).name in {'sitecustomize.py', 'direct_url.json'}}
    return files, contents


@contextlib.contextmanager
def guard_distribution_running_interpreter_site():
    """Fail even when the fixture raises after mutating the test interpreter."""
    paths = (*site.getsitepackages(), sysconfig.get_path('scripts'))
    roots = tuple(Path(path) for path in paths if path and Path(path).is_dir())
    def inventory():
        result = {}
        for root in roots:
            entries = {}
            for directory, names, files in os.walk(root, followlinks=False):
                for name in (*names, *files):
                    path = Path(directory) / name
                    relative = path.relative_to(root).as_posix()
                    if (name == INTERPRETER_BYTECODE_CACHE_DIRECTORY and path.is_dir()
                            and not path.is_symlink()):
                        continue
                    if (INTERPRETER_BYTECODE_CACHE_DIRECTORY in path.relative_to(root).parts[:-1]
                            and path.suffix == INTERPRETER_BYTECODE_SUFFIX and not path.is_symlink()):
                        continue
                    if path.is_symlink():
                        entries[relative] = ('link', os.readlink(path))
                    elif path.is_file():
                        with path.open('rb') as stream:
                            entries[relative] = ('file', hashlib.file_digest(stream, 'sha256').hexdigest())
                    else:
                        entries[relative] = ('directory',)
            result[root] = entries
        return result
    before = inventory()
    try:
        yield
    finally:
        after = inventory()
        if after != before:
            differences = []
            for root in before.keys() | after.keys():
                old, new = before.get(root, {}), after.get(root, {})
                differences.extend(f'{kind}: {root / path}' for kind, paths in (
                    ('added', new.keys() - old.keys()), ('removed', old.keys() - new.keys()),
                    ('changed', {path for path in old.keys() & new.keys() if old[path] != new[path]}),
                ) for path in sorted(paths))
            raise AssertionError('running interpreter site-packages or scripts changed during distribution fixture:\n'
                                 + '\n'.join(sorted(differences)))


def exercise_distribution_apply_spares_development_checkout():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        home = root / 'home'
        home.mkdir()
        deployed = root / 'deployed'
        deployed.mkdir()
        (deployed / 'setup.py').write_text(
            'from setuptools import setup\n'
            f'setup(name="llm-spendguard", version="{APPLY_FIXTURE_VERSION}", packages=["spendguard"], package_dir={{"": "src"}})\n')
        (deployed / 'pyproject.toml').write_text(
            '[build-system]\nrequires = ["setuptools>=64"]\nbuild-backend = "setuptools.build_meta"\n')
        package = deployed / 'src' / 'spendguard'
        package.mkdir(parents=True)
        (package / '__init__.py').write_text(
            f'__version__ = {APPLY_FIXTURE_VERSION!r}\ndef install(): pass\ndef require(): pass\n')
        (package / 'release.py').write_text('def served_sha(): return {}\n')
        (package / 'platform').mkdir()
        (package / 'platform' / '__init__.py').write_text(f'__version__ = "{APPLY_FIXTURE_VERSION}"\n')
        apply_fixture_command('git', 'init', '-q', deployed)
        apply_fixture_command('git', '-C', deployed, 'add', '.')
        apply_fixture_command('git', '-C', deployed, '-c', f'user.name={APPLY_FIXTURE_GIT_NAME}', '-c',
                              f'user.email={APPLY_FIXTURE_GIT_EMAIL}', 'commit', '-qm', 'fixture')
        sha = apply_fixture_command('git', '-C', deployed, 'rev-parse', 'HEAD').stdout.strip()
        development = root / 'development'
        apply_fixture_command('git', '-C', deployed, 'worktree', 'add', '--detach', development)
        environment = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(home), PYTHONNOUSERSITE='1',
                           GATE_DISABLE='1')
        environment.pop('PYTHONPATH', None)
        dev_venv, consumer_venv = root / 'dev-venv', root / 'consumer-venv'
        for venv, source, editable in ((dev_venv, development, True), (consumer_venv, deployed, False)):
            apply_fixture_command(sys.executable, '-m', 'venv', venv, env=environment)
            python = venv / 'bin' / 'python'
            build_wheels = Path(offline_python_build.__file__).with_name(
                offline_python_build.PYTHON_BUILD_WHEELHOUSE_DIRECTORY)
            apply_fixture_command(python, '-m', 'pip', 'install', '--no-index', '--find-links', build_wheels,
                                  'setuptools>=64', env=environment)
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
             patch.object(fleet, 'interpreter_registration_refusal', return_value=None), \
             patch('spendguard.platform.host_scheduler_boundary.require_host_installation_consistency'), \
             patch.object(distribution.release, '_git_src', side_effect=apply_fixture_git), \
             patch.object(distribution, 'distribution_policy', return_value=policy), \
             patch.object(distribution.setup, 'discover_distribution_interpreters', return_value={
                 'interpreters': [{'python': str(venv / 'bin' / 'python'), 'venv': str(venv), 'kind': 'venv'}
                                  for venv in (dev_venv, consumer_venv)], 'gaps': []}), \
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
        assert rows[dev_python]['kind'] == 'venv', rows
        assert 'foreign_source:' in rows[dev_python]['straggler_reason'], rows
        assert dev_python in result['summary']['stragglers'], result
        assert rows[consumer_python]['action_taken'] in {'wheel-installed', 'wheel-already-converged'}, rows
        assert rows[consumer_python]['straggler_reason'] == 'gate not enforcing; gate arm exited 1', rows
        assert not (next((consumer_venv / 'lib').glob('python*/site-packages')) / 'sitecustomize.py').exists()
    print('PASS isolated distribution apply spares development checkout')


def verify_distribution_apply_spares_development_checkout():
    with guard_distribution_running_interpreter_site():
        exercise_distribution_apply_spares_development_checkout()



def verify_distribution_consumer_refusal_containment():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repo = root / "consumer"
        repo.mkdir()
        venvs = [repo / f".venv-{index}" for index in range(3)]
        for venv in venvs:
            (venv / "lib" / "site-packages").mkdir(parents=True)
        target = root / "outside" / "spendguard"
        target.mkdir(parents=True)
        (venvs[1] / "lib" / "site-packages" / "spendguard").symlink_to(target)
        rows = []
        armed = []
        def inspect_fixture(python, policy):
            return {"install_kind": "editable", "editable_origin": None} if Path(python).parent.parent == venvs[1] else {"install_kind": "wheel"}
        def audit_fixture(repository, venv, facts, llm, sha, allowed, dry_run, exempt):
            if allowed:
                armed.append(venv)
            return {"repo": str(repository), "venv": str(venv), "final_verdict": "GATED+LATEST", "action": "armed" if allowed else "none"}
        def probe_fixture(python, policy):
            venv = Path(python).parent.parent
            site = venv / "lib" / "site-packages"
            return {"confirmed": True, "import_path": str(site / "package.py"), "site_packages": [str(site)]}
        settings = {"workspace_roots": (root,), "workspace_extra_venv_dirs": (), "workspace_scan_depth": 1, "consumer_audit_exempt": ()}
        with patch.object(fleet, "interpreter_registration_refusal", return_value=None), \
             patch.object(distribution.consumer_audit, "enumerate_consumer_repositories", return_value={"repositories": [repo], "pruned_at_depth": []}), \
             patch.object(distribution.consumer_audit, "enumerate_consumer_venvs", return_value=venvs), \
             patch.object(distribution.consumer_audit, "repository_import_facts", return_value={"sdk": (), "spendguard_import": True}), \
             patch.object(distribution.consumer_audit, "_audit_consumer_venv", side_effect=audit_fixture), \
             patch.object(distribution.setup, "classify_distribution_interpreter_structure", side_effect=lambda executable, venv: {"python": executable}), \
             patch.object(distribution, "probe_distribution_interpreter", side_effect=probe_fixture), \
             patch.object(distribution, "inspect_distribution_install", side_effect=inspect_fixture):
            distribution.consumer_audit.audit_consumer_workspaces("fixture", settings=settings, arm_allowed=lambda venv: distribution.distribution_contain_consumer_arm_refusal(venv, {"checkout": root}, {}, rows))
            assert armed == [venvs[0], venvs[2]], armed
            assert len(rows) == 1 and rows[0]["surface"] == str(venvs[1]), rows
            assert f"spendguard -> {target.resolve()}" in rows[0]["straggler_reason"], rows
            armed.clear()
            rows.clear()
            def foreign_probe_fixture(python, policy):
                probe = probe_fixture(python, policy)
                if Path(python).parent.parent == venvs[1]:
                    probe["import_path"] = str(target / "package.py")
                return probe
            with patch.object(distribution, "probe_distribution_interpreter", side_effect=foreign_probe_fixture):
                distribution.consumer_audit.audit_consumer_workspaces("fixture", settings=settings, arm_allowed=lambda venv: distribution.distribution_contain_consumer_arm_refusal(venv, {"checkout": repo}, {}, rows))
        assert armed == [venvs[0], venvs[2]], armed
        assert len(rows) == 1 and rows[0]["surface"] == str(venvs[1]), rows
        assert "foreign_source:" in rows[0]["straggler_reason"], rows
    print("PASS consumer provenance refusal contained")

if __name__ == '__main__':
    verify_distribution_consumer_refusal_containment()
    verify_distribution_apply_spares_development_checkout()
