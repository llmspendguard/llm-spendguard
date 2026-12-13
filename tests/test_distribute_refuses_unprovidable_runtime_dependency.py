"""Distribution must resolve all runtime dependencies before changing consumers."""
import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from spendguard.platform import distribution, fleet, offline_python_build
from test_distribution_apply_spares_development_checkout import (
    apply_fixture_command, guard_distribution_running_interpreter_site,
)

DISTRIBUTION_PIN_OLD_VERSION = '1.0.0'
DISTRIBUTION_PIN_NEW_VERSION = '2.0.0'
DISTRIBUTION_PIN_DEPENDENCY_VERSION = '1.0.0'
DISTRIBUTION_PIN_DEPENDENCY = 'spendguard-pin-local-dependency'
DISTRIBUTION_PIN_DEPENDENCY_MODULE = 'spendguard_pin_local_dependency'
DISTRIBUTION_PIN_GIT_NAME = 'fixture'
DISTRIBUTION_PIN_GIT_EMAIL = 'fixture@example.invalid'
DISTRIBUTION_PIN_TIMEOUT = 120
DISTRIBUTION_PIN_PACKAGE = 'llm-spendguard'


def distribution_pin_project(path, name, version, package, dependency=None):
    path.mkdir()
    package_path = path / 'src' / package
    package_path.mkdir(parents=True)
    (package_path / '__init__.py').write_text(
        f'__version__ = {version!r}\ndef install(): pass\ndef require(): pass\n')
    if package == 'spendguard':
        (package_path / 'release.py').write_text('def served_sha(): return {}\n')
        (package_path / 'platform').mkdir()
        (package_path / 'platform' / '__init__.py').write_text(f'__version__ = {version!r}\n')
    requirements = [dependency] if dependency else []
    (path / 'setup.py').write_text(
        'from setuptools import setup\n'
        f'setup(name={name!r}, version={version!r}, packages={[package]!r}, '
        f'package_dir={{"": "src"}}, install_requires={requirements!r})\n')
    (path / 'pyproject.toml').write_text(
        '[build-system]\nrequires = ["setuptools>=64"]\nbuild-backend = "setuptools.build_meta"\n')


def distribution_pin_run(dependency_available):
    with guard_distribution_running_interpreter_site(), tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        home = root / 'home'
        home.mkdir()
        # The isolated runner owns the parent scratch directory, including its fleet database.
        environment = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(home), TMPDIR=str(root.parent),
                           PYTHONNOUSERSITE='1', GATE_DISABLE='1', PIP_NO_INDEX='1')
        environment.pop('PYTHONPATH', None)
        old, release, dependency = root / 'old', root / 'release', root / 'dependency'
        distribution_pin_project(old, DISTRIBUTION_PIN_PACKAGE, DISTRIBUTION_PIN_OLD_VERSION, 'spendguard')
        distribution_pin_project(release, DISTRIBUTION_PIN_PACKAGE, DISTRIBUTION_PIN_NEW_VERSION,
                                 'spendguard', DISTRIBUTION_PIN_DEPENDENCY)
        distribution_pin_project(dependency, DISTRIBUTION_PIN_DEPENDENCY, DISTRIBUTION_PIN_DEPENDENCY_VERSION,
                                 DISTRIBUTION_PIN_DEPENDENCY_MODULE)
        apply_fixture_command('git', 'init', '-q', release, env=environment)
        apply_fixture_command('git', '-C', release, 'add', '.', env=environment)
        apply_fixture_command('git', '-C', release, '-c', f'user.name={DISTRIBUTION_PIN_GIT_NAME}', '-c',
                              f'user.email={DISTRIBUTION_PIN_GIT_EMAIL}', 'commit', '-qm', 'fixture', env=environment)
        sha = apply_fixture_command('git', '-C', release, 'rev-parse', 'HEAD', env=environment).stdout.strip()
        consumer = root / 'consumer'
        apply_fixture_command(sys.executable, '-m', 'venv', consumer, env=environment)
        python = consumer / 'bin' / 'python'
        build_wheels = Path(offline_python_build.__file__).with_name(
            offline_python_build.PYTHON_BUILD_WHEELHOUSE_DIRECTORY)
        apply_fixture_command(python, '-m', 'pip', 'install', '--no-index', '--find-links', build_wheels,
                              'setuptools>=64', env=environment)
        apply_fixture_command(python, '-m', 'pip', 'install', '--no-index', '--no-deps',
                              '--no-build-isolation', old, env=environment)
        wheelhouse = root / 'wheels'
        wheelhouse.mkdir()
        for project in ([release, dependency] if dependency_available else [release]):
            apply_fixture_command(python, '-m', 'pip', 'wheel', '--no-index', '--no-deps',
                                  '--no-build-isolation', '--wheel-dir', wheelhouse, project, env=environment)
        wheel = next(wheelhouse.glob('llm_spendguard-*.whl'))
        def distribution_pin_git(*arguments):
            return apply_fixture_command('git', '-C', release, *arguments, env=environment).stdout.strip()
        def distribution_pin_version(name):
            return apply_fixture_command(python, '-c',
                'import importlib.metadata, sys; print(importlib.metadata.version(sys.argv[1]))',
                name, env=environment).stdout.strip()
        policy = {'probe_timeout_s': DISTRIBUTION_PIN_TIMEOUT, 'install_timeout_s': DISTRIBUTION_PIN_TIMEOUT}
        audit = {'consumers': [], 'pruned_at_depth': []}
        original_refresh = distribution.setup.refresh_consumer_wheel_package
        original_probe = distribution.probe_distribution_interpreter
        def distribution_pin_probe(python_path, probe_policy):
            probe = original_probe(python_path, probe_policy)
            # The fixture wheel is a minimal package, not the real gate implementation.
            probe['gate_enforcing'] = True
            return probe
        patches = [patch.dict(os.environ, environment, clear=True), patch.object(distribution.config, 'HOME', home),
             patch('spendguard.platform.host_scheduler_boundary.require_host_installation_consistency'),
             patch.object(distribution.release, '_git_src', side_effect=distribution_pin_git),
             patch.object(distribution, 'distribution_policy', return_value=policy),
             patch.object(distribution.setup, 'discover_distribution_interpreters', return_value={
                 'interpreters': [{'python': str(python), 'venv': str(consumer), 'kind': 'venv'}], 'gaps': []}),
             patch.object(distribution.consumer_audit, 'audit_consumer_workspaces', return_value=audit),
             patch.object(distribution.setup._platform_accessors, 'resolve_discover_host_spendguard_installations', return_value=[]),
             patch.object(distribution, 'prepare_distribution_checkout', return_value=release),
             patch.object(distribution, 'ensure_distribution_wheel', return_value=wheel),
             patch.object(distribution, 'distribution_wheel_cache_path', return_value=wheelhouse),
             patch.object(distribution, 'attest_distribution_api_consumers', return_value=[]),
             patch.object(distribution, 'attest_distribution_daemons', return_value=[]),
             patch.object(distribution, 'attest_distribution_host', return_value=distribution.distribution_surface_row('host', 'host', True, True)),
             patch.object(distribution, 'probe_distribution_interpreter', side_effect=distribution_pin_probe),
             patch.object(distribution.setup, 'install_hook', return_value=0)]
        with contextlib.ExitStack() as stack:
            for fixture_patch in patches:
                stack.enter_context(fixture_patch)
            refresh = stack.enter_context(patch.object(distribution.setup, 'refresh_consumer_wheel_package', wraps=original_refresh))
            distribution.release.promote_release(sha, allow_dirty=True)
            with patch.object(sys, 'executable', str(python)), patch.object(sys, 'prefix', str(consumer)):
                assert fleet.register_enforcing_interpreter(), fleet._registration_failure
                result = distribution.distribute_fleet(settings={}, roots=[])
        if dependency_available:
            assert result['exit_code'] == 0, result
            assert distribution_pin_version(DISTRIBUTION_PIN_PACKAGE) == DISTRIBUTION_PIN_NEW_VERSION
            assert distribution_pin_version(DISTRIBUTION_PIN_DEPENDENCY) == DISTRIBUTION_PIN_DEPENDENCY_VERSION
        else:
            assert result['exit_code'] != 0, result
            assert distribution_pin_version(DISTRIBUTION_PIN_PACKAGE) == DISTRIBUTION_PIN_OLD_VERSION
            assert not refresh.called, 'distribution attempted a mutating consumer install before dependency preflight'
            structured = json.dumps(result.get('preflight', result.get('surfaces', [])))
            assert f'"{DISTRIBUTION_PIN_DEPENDENCY}"' in structured, result
            assert 'No matching distribution' in json.dumps(result), result
            def distribution_pin_has_pip_error_field(value):
                if isinstance(value, dict):
                    return any(('error' in key.lower() or 'stderr' in key.lower()) and isinstance(item, str)
                               and 'No matching distribution' in item or distribution_pin_has_pip_error_field(item)
                               for key, item in value.items())
                if isinstance(value, list):
                    return any(distribution_pin_has_pip_error_field(item) for item in value)
                return False
            assert distribution_pin_has_pip_error_field(result), result


def test_distribution_refuses_missing_runtime_dependency_before_mutation():
    distribution_pin_run(False)


def test_distribution_installs_available_runtime_dependency():
    distribution_pin_run(True)


if __name__ == '__main__':
    test_distribution_installs_available_runtime_dependency()
    test_distribution_refuses_missing_runtime_dependency_before_mutation()
