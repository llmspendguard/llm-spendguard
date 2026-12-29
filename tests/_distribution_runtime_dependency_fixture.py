"""Shared real-venv fixtures for distribution dependency tests."""

import contextlib
import hashlib
import json
import os
import shutil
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
DISTRIBUTION_PROOF_BASE_DIRECTORY = 'base'
DISTRIBUTION_PROOF_STATE_DIRECTORY_PREFIX = 'state-'
DISTRIBUTION_PROOF_PYTHON_PATH = Path('bin') / 'python'
DISTRIBUTION_PROOF_PACKAGE_GLOB = 'lib/python*/site-packages/spendguard/__init__.py'
DISTRIBUTION_PROOF_BUILD_REQUIREMENT = 'setuptools>=64'
DISTRIBUTION_FLEET_CONSUMER_DIRECTORY_PREFIX = 'consumer-'
DISTRIBUTION_FRAMEWORK_UNUSED_SUBTREE_NAMES = (
    'test', 'tests', 'idlelib', 'tkinter', 'turtledemo',
    'doc', 'docs', 'man', '.idea', '.vscode',
)
DISTRIBUTION_FRAMEWORK_COPY_IGNORE = shutil.ignore_patterns(*DISTRIBUTION_FRAMEWORK_UNUSED_SUBTREE_NAMES)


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
    requirements = dependency if isinstance(dependency, list) else [dependency] if dependency else []
    (path / 'setup.py').write_text(
        'from setuptools import setup\n'
        f'setup(name={name!r}, version={version!r}, packages={[package]!r}, '
        f'package_dir={{"": "src"}}, install_requires={requirements!r})\n')
    (path / 'pyproject.toml').write_text(
        '[build-system]\nrequires = ["setuptools>=64"]\nbuild-backend = "setuptools.build_meta"\n')


# Templates are private to this process; consumers always receive independent copies.
DISTRIBUTION_PROOF_TEMPLATE_DIRECTORY = None
DISTRIBUTION_PROOF_TEMPLATE_STATES = {}


def distribution_proof_copy_interpreter(consumer, environment, old, dependency_projects, available, *, include_old=True):
    global DISTRIBUTION_PROOF_TEMPLATE_DIRECTORY
    if DISTRIBUTION_PROOF_TEMPLATE_DIRECTORY is None:
        DISTRIBUTION_PROOF_TEMPLATE_DIRECTORY = tempfile.TemporaryDirectory()
    root = Path(DISTRIBUTION_PROOF_TEMPLATE_DIRECTORY.name)
    base = root / DISTRIBUTION_PROOF_BASE_DIRECTORY
    if not base.exists():
        apply_fixture_command(sys.executable, '-m', 'venv', base, env=environment)
        build_wheels = Path(offline_python_build.__file__).with_name(
            offline_python_build.PYTHON_BUILD_WHEELHOUSE_DIRECTORY)
        apply_fixture_command(base / DISTRIBUTION_PROOF_PYTHON_PATH, '-m', 'pip', 'install', '--no-index',
                              '--find-links', build_wheels, DISTRIBUTION_PROOF_BUILD_REQUIREMENT, env=environment)
    key = (include_old, tuple(sorted(available)))
    if key not in DISTRIBUTION_PROOF_TEMPLATE_STATES:
        template = root / f'{DISTRIBUTION_PROOF_STATE_DIRECTORY_PREFIX}{len(DISTRIBUTION_PROOF_TEMPLATE_STATES)}'
        shutil.copytree(base, template, symlinks=True)
        projects = ([old] if include_old else []) + [dependency_projects[index] for index in key[1]]
        if projects:
            apply_fixture_command(template / DISTRIBUTION_PROOF_PYTHON_PATH, '-m', 'pip', 'install', '--no-index', '--no-deps',
                                  '--no-build-isolation', *projects, env=environment)
        DISTRIBUTION_PROOF_TEMPLATE_STATES[key] = template
    shutil.copytree(DISTRIBUTION_PROOF_TEMPLATE_STATES[key], consumer, symlinks=True)


DISTRIBUTION_FLEET_SECOND_DEPENDENCY = 'spendguard-pin-second-dependency'
DISTRIBUTION_FLEET_SECOND_MODULE = 'spendguard_pin_second_dependency'
DISTRIBUTION_SHARED_VENV_REPLACED_SITE_INDEX = 0
DISTRIBUTION_FLEET_WHEEL_DIRECTORY = None
DISTRIBUTION_FLEET_RELEASE_WHEELS = {}


def require_fixture_site_inside_copy(python, consumer, environment):
    """Keep a copied system interpreter from installing into its original site."""
    site_packages = Path(apply_fixture_command(
        python, '-c', 'import sysconfig; print(sysconfig.get_path("purelib"))', env=environment,
    ).stdout.strip())
    assert site_packages.resolve().is_relative_to(Path(consumer).resolve()), (
        f'copied interpreter site {site_packages} is outside its fixture')


def distribution_fleet_copy_release_wheel(python, environment, release, wheelhouse, shared_venv_site):
    """Build each release manifest once and give each case a private wheel copy."""
    global DISTRIBUTION_FLEET_WHEEL_DIRECTORY
    if DISTRIBUTION_FLEET_WHEEL_DIRECTORY is None:
        DISTRIBUTION_FLEET_WHEEL_DIRECTORY = tempfile.TemporaryDirectory()
    if shared_venv_site not in DISTRIBUTION_FLEET_RELEASE_WHEELS:
        cached_directory = Path(tempfile.mkdtemp(dir=DISTRIBUTION_FLEET_WHEEL_DIRECTORY.name))
        apply_fixture_command(python, '-m', 'pip', 'wheel', '--no-index', '--no-deps',
                              '--no-build-isolation', '--wheel-dir', cached_directory, release, env=environment)
        DISTRIBUTION_FLEET_RELEASE_WHEELS[shared_venv_site] = next(cached_directory.glob('llm_spendguard-*.whl'))
    return Path(shutil.copy2(DISTRIBUTION_FLEET_RELEASE_WHEELS[shared_venv_site], wheelhouse))


def write_distribution_fixture_wheel_provenance(wheel, sha):
    provenance = {"sha": sha, "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}
    wheel.with_name(wheel.name + distribution.DISTRIBUTION_WHEEL_PROVENANCE_SUFFIX).write_text(json.dumps(provenance))


def distribution_fleet_copy_framework_consumers(root, available_by_runtime, old, dependency_projects,
                                                build_wheels, environment):
    common = (set.intersection(*(set(available) for available in available_by_runtime))
              if available_by_runtime else set())
    consumers = []
    for index, _ in enumerate(available_by_runtime):
        consumer = root / f'{DISTRIBUTION_FLEET_CONSUMER_DIRECTORY_PREFIX}{index}'
        source = consumers[0][0] if consumers else sys.base_prefix
        shutil.copytree(source, consumer, symlinks=True, ignore=DISTRIBUTION_FRAMEWORK_COPY_IGNORE)
        python = consumer / DISTRIBUTION_PROOF_PYTHON_PATH.parent / Path(sys._base_executable).name
        require_fixture_site_inside_copy(python, consumer, environment)
        if not consumers:
            apply_fixture_command(python, '-m', 'pip', 'install', '--break-system-packages', '--no-index',
                                  '--find-links', build_wheels, DISTRIBUTION_PROOF_BUILD_REQUIREMENT, env=environment)
            common_projects = [old] + [dependency_projects[index] for index in sorted(common)]
            apply_fixture_command(python, '-m', 'pip', 'install', '--break-system-packages', '--no-index',
                                  '--no-deps', '--no-build-isolation', *common_projects, env=environment)
        consumers.append((consumer, python))
    for (_, python), available in zip(consumers, available_by_runtime):
        extra_projects = [dependency_projects[index] for index in sorted(set(available) - common)]
        if extra_projects:
            apply_fixture_command(python, '-m', 'pip', 'install', '--break-system-packages', '--no-index',
                                  '--no-deps', '--no-build-isolation', *extra_projects, env=environment)
        stdlib = apply_fixture_command(python, '-c', 'import sysconfig; print(sysconfig.get_path("stdlib"))',
                                       env=environment).stdout.strip()
        (Path(stdlib) / distribution.distribution_user_site.EXTERNALLY_MANAGED_MARKER).write_text('')
    return consumers


def distribution_fleet_real_venv_case(available_by_runtime, *, shared_framework_site=False, shared_venv_site=False,
                                      alias_venv=False, unproved_alias=False, consumer_restarts=False,
                                      broken_import=False, broken_shared_site=False, cannot_start=False, arm_decisions=None):
    """Exercise real pip resolution and installation in independently provisioned venvs."""
    with guard_distribution_running_interpreter_site(), tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        home = root / 'home'
        home.mkdir()
        environment = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(home), TMPDIR=str(root.parent),
                           PYTHONNOUSERSITE='1', GATE_DISABLE='1', PIP_NO_INDEX='1')
        environment.pop('PYTHONPATH', None)
        if shared_framework_site:
            environment.pop('PYTHONNOUSERSITE', None)
            environment['PYTHONUSERBASE'] = str(home / 'user-base')
        old, release = root / 'old', root / 'release'
        dependencies = [DISTRIBUTION_PIN_DEPENDENCY, DISTRIBUTION_FLEET_SECOND_DEPENDENCY]
        modules = [DISTRIBUTION_PIN_DEPENDENCY_MODULE, DISTRIBUTION_FLEET_SECOND_MODULE]
        distribution_pin_project(old, DISTRIBUTION_PIN_PACKAGE, DISTRIBUTION_PIN_OLD_VERSION, 'spendguard')
        distribution_pin_project(release, DISTRIBUTION_PIN_PACKAGE, DISTRIBUTION_PIN_NEW_VERSION, 'spendguard', dependencies)
        if shared_venv_site:
            with (release / 'pyproject.toml').open('a') as manifest:
                manifest.write(f'\n[project]\nname = {DISTRIBUTION_PIN_PACKAGE!r}\n'
                               f'version = {DISTRIBUTION_PIN_NEW_VERSION!r}\n'
                               f'dependencies = {dependencies!r}\n')
        dependency_projects = []
        for index, (dependency, module) in enumerate(zip(dependencies, modules)):
            project = root / f'dependency-{index}'
            distribution_pin_project(project, dependency, DISTRIBUTION_PIN_DEPENDENCY_VERSION, module)
            dependency_projects.append(project)
        apply_fixture_command('git', 'init', '-q', release, env=environment)
        apply_fixture_command('git', '-C', release, 'add', '.', env=environment)
        apply_fixture_command('git', '-C', release, '-c', f'user.name={DISTRIBUTION_PIN_GIT_NAME}', '-c',
                              f'user.email={DISTRIBUTION_PIN_GIT_EMAIL}', 'commit', '-qm', 'fixture', env=environment)
        sha = apply_fixture_command('git', '-C', release, 'rev-parse', 'HEAD', env=environment).stdout.strip()
        wheelhouse = root / 'wheels'
        wheelhouse.mkdir()
        build_wheels = Path(offline_python_build.__file__).with_name(offline_python_build.PYTHON_BUILD_WHEELHOUSE_DIRECTORY)
        if shared_framework_site:
            consumers = distribution_fleet_copy_framework_consumers(
                root, available_by_runtime, old, dependency_projects, build_wheels, environment)
        else:
            consumers = []
            for index, available in enumerate(available_by_runtime):
                consumer = ((release if shared_venv_site else root)
                            / f'{DISTRIBUTION_FLEET_CONSUMER_DIRECTORY_PREFIX}{index}')
                distribution_proof_copy_interpreter(consumer, environment, old, dependency_projects, available,
                                                     include_old=not shared_venv_site)
                python = consumer / 'bin' / 'python'
                if shared_venv_site and index != DISTRIBUTION_SHARED_VENV_REPLACED_SITE_INDEX:
                    apply_fixture_command(python, '-m', 'pip', 'install', '--no-index', '--no-deps',
                                          '--no-build-isolation', '-e', release, env=environment)
                consumers.append((consumer, python))
        if alias_venv:
            consumer, python = consumers[0]
            alias = next(path for path in (consumer / 'bin').glob('python*')
                         if path != python and path.is_file())
            consumers.append((consumer, alias))
        if shared_venv_site:
            sites = [Path(apply_fixture_command(python, '-c', 'import site; print(site.getsitepackages()[0])',
                                                env=environment).stdout.strip()) for _, python in consumers]
            extra_site = root / 'extra-site'
            extra_site.mkdir()
            for path in sites[0].iterdir():
                if path.name.startswith(DISTRIBUTION_FLEET_SECOND_MODULE):
                    if path.is_dir():
                        shutil.copytree(path, extra_site / path.name)
                    else:
                        shutil.copy2(path, extra_site / path.name)
            shutil.rmtree(sites[0])
            sites[0].symlink_to(sites[1], target_is_directory=True)
            (sites[1] / 'fixture_extra.pth').write_text(
                f'import sys; sys.path.append({str(extra_site)!r}) if sys.prefix == {str(consumers[0][0])!r} else None\n')
        wheel = distribution_fleet_copy_release_wheel(consumers[0][1], environment, release, wheelhouse,
                                                      shared_venv_site)
        wheel_directory = wheelhouse / sha
        wheel_directory.mkdir()
        wheel = Path(shutil.move(str(wheel), str(wheel_directory / wheel.name)))
        write_distribution_fixture_wheel_provenance(wheel, sha)
        if broken_import:
            broken, broken_python = consumers[-1]
            broken_site = Path(apply_fixture_command(broken_python, '-c', 'import site; print(site.getsitepackages()[0])',
                                                     env=environment).stdout.strip())
            if broken_shared_site:
                healthy, healthy_python = consumers[0]
                healthy_site = Path(apply_fixture_command(healthy_python, '-c', 'import site; print(site.getsitepackages()[0])',
                                                          env=environment).stdout.strip())
                shutil.rmtree(broken_site)
                broken_site.symlink_to(healthy_site, target_is_directory=True)
                broken_site = healthy_site
                (healthy_site / 'fixture_conditional_source.pth').write_text(
                    f'import sys; sys.path.append({str(release / "src")!r}) if sys.prefix == {str(healthy)!r} else None\n')
            shutil.rmtree(broken_site / 'spendguard')
            (broken_site / 'spendguard_gate_hook.pth').write_text('import spendguard\n')
        if cannot_start:
            broken_python = consumers[-1][1]
            broken_python.unlink()
            broken_python.write_text('not an executable interpreter')
            broken_python.chmod(0o755)
        snapshots = [{str(path.relative_to(consumer)): path.read_bytes() for path in consumer.rglob('*') if path.is_file()}
                     for consumer, _ in consumers]
        if shared_framework_site:
            shared_site = home / 'user-base'
            snapshots.append({str(path.relative_to(shared_site)): path.read_bytes()
                              for path in shared_site.rglob('*') if path.is_file()})
        def distribution_fleet_fixture_git(*arguments):
            return apply_fixture_command('git', '-C', release, *arguments, env=environment).stdout.strip()
        policy = {'probe_timeout_s': DISTRIBUTION_PIN_TIMEOUT, 'install_timeout_s': DISTRIBUTION_PIN_TIMEOUT}
        audit = {'consumers': [], 'pruned_at_depth': []}
        original_probe = distribution.probe_distribution_interpreter
        original_inspect = distribution.inspect_distribution_install
        original_refresh = distribution.setup.refresh_consumer_wheel_package
        def distribution_fleet_unproved_inspection(python_path, probe_policy):
            install = original_inspect(python_path, probe_policy)
            if unproved_alias and str(python_path) == str(consumers[-1][1]):
                install['install_kind'] = 'editable'
                install['editable_provenance_error'] = 'fixture inspection unavailable'
            return install
        def distribution_fleet_fixture_probe(python_path, probe_policy):
            probe = original_probe(python_path, probe_policy)
            probe['gate_enforcing'] = True
            return probe
        def distribution_fleet_audit(*args, **kwargs):
            if kwargs.get('auto_arm') and arm_decisions is not None:
                arm_decisions.extend(kwargs['arm_allowed'](consumer) for consumer, _ in consumers)
            return audit
        patches = [patch.dict(os.environ, environment, clear=True), patch.object(distribution.config, 'HOME', home),
             # These disposable venvs stand in for persistent deployment targets.
             patch.object(fleet, 'interpreter_registration_refusal', return_value=None),
             patch('spendguard.platform.host_scheduler_boundary.require_host_installation_consistency'),
             patch.object(distribution.release, '_git_src', side_effect=distribution_fleet_fixture_git),
             patch.object(distribution, 'distribution_policy', return_value=policy),
             patch.object(distribution.setup, 'discover_distribution_interpreters', return_value={
                 'interpreters': [{'python': str(python), 'venv': None if shared_framework_site else str(consumer),
                                   'kind': 'framework-python' if shared_framework_site else 'venv'}
                                  for consumer, python in consumers], 'gaps': []}),
             patch.object(distribution.consumer_audit, 'audit_consumer_workspaces', side_effect=distribution_fleet_audit),
             patch.object(distribution, 'distribution_consumer_arm_allowed', return_value=True),
             patch.object(distribution.setup._platform_accessors, 'resolve_discover_host_spendguard_installations', return_value=[]),
             patch.object(distribution, 'prepare_distribution_checkout', return_value=release),
             patch.object(distribution, 'ensure_distribution_wheel', return_value=wheel),
             patch.object(distribution, 'distribution_wheel_cache_path', return_value=wheelhouse),
             patch.object(distribution, 'attest_distribution_daemons', return_value=[]),
             patch.object(distribution, 'attest_distribution_host', return_value=distribution.distribution_surface_row('host', 'host', True, True)),
             patch.object(distribution, 'probe_distribution_interpreter', side_effect=distribution_fleet_fixture_probe),
             patch.object(distribution, 'inspect_distribution_install', side_effect=distribution_fleet_unproved_inspection),
             patch.object(distribution.setup, 'install_hook', return_value=0)]
        registered = [{'pid': index + 1, 'python_executable': str(python), 'classification': 'API',
                       'liveness': fleet._FLEET_PID_VERIFIED_LIVE}
                      for index, (_, python) in enumerate(consumers)]
        if consumer_restarts:
            patches.extend([patch.object(fleet, 'running_consumers', return_value=registered),
                            patch.object(fleet, '_classify_fleet_pid_identity', return_value=fleet._FLEET_PID_VERIFIED_LIVE)])
        else:
            patches.append(patch.object(distribution, 'attest_distribution_api_consumers', return_value=[]))
        with contextlib.ExitStack() as stack:
            for fixture_patch in patches:
                stack.enter_context(fixture_patch)
            refresh = stack.enter_context(patch.object(distribution.setup, 'refresh_consumer_wheel_package', wraps=original_refresh))
            restarts = stack.enter_context(patch.object(
                fleet, 'restart_stale', side_effect=lambda **arguments: {fleet.FLEET_RESTART_REQUESTED_KEY: [
                    {'pid': int(consumer_id)} for consumer_id in arguments['consumer_id']]}))
            distribution.release.promote_release(sha, allow_dirty=True)
            with patch.object(sys, 'executable', str(consumers[0][1])), patch.object(sys, 'prefix', str(consumers[0][0])):
                assert fleet.register_enforcing_interpreter(), fleet._registration_failure
                result = distribution.distribute_fleet(settings={}, roots=[])
        rows = {row['surface']: row for row in result['surfaces']}
        versions = [None if (broken_import or cannot_start) and index == len(consumers) - 1 else
                    apply_fixture_command(python, '-c', 'import spendguard; print(spendguard.__version__)',
                                          env=environment).stdout.strip()
                    for index, (_, python) in enumerate(consumers)]
        after = [{str(path.relative_to(consumer)): path.read_bytes() for path in consumer.rglob('*') if path.is_file()}
                 for consumer, _ in consumers]
        if shared_framework_site:
            after.append({str(path.relative_to(shared_site)): path.read_bytes()
                          for path in shared_site.rglob('*') if path.is_file()})
        outcome = result, rows, [str(python) for _, python in consumers], versions, snapshots, after
        if alias_venv:
            return (*outcome, refresh.call_count)
        return (*outcome, restarts.call_args_list) if consumer_restarts else outcome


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
        distribution_proof_copy_interpreter(consumer, environment, old, [], set())
        python = consumer / 'bin' / 'python'
        wheelhouse = root / 'wheels'
        wheelhouse.mkdir()
        for project in ([release, dependency] if dependency_available else [release]):
            apply_fixture_command(python, '-m', 'pip', 'wheel', '--no-index', '--no-deps',
                                  '--no-build-isolation', '--wheel-dir', wheelhouse, project, env=environment)
        wheel = next(wheelhouse.glob('llm_spendguard-*.whl'))
        wheel_directory = wheelhouse / sha
        wheel_directory.mkdir()
        for candidate in wheelhouse.glob('*.whl'):
            shutil.copy2(candidate, wheel_directory / candidate.name)
        wheel = wheel_directory / wheel.name
        write_distribution_fixture_wheel_provenance(wheel, sha)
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
             # This disposable venv stands in for a persistent deployment target.
             patch.object(fleet, 'interpreter_registration_refusal', return_value=None),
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
