"""Selected-wheel base interpreter hooks run the distributed version at real startup."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-selected-user-runtime-")
import base64
import csv
import contextlib
import hashlib
import io
import importlib.metadata
import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import zipfile
from unittest import mock

import spendguard
from spendguard import setup
from spendguard.platform import distribution, distribution_user_site

SELECTED_RUNTIME_FIXTURE_POST_RELEASE = 1
SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S = 60


def build_selected_runtime_fixture_wheel(root, requirements=()):
    package = Path(spendguard.__file__).parent
    version = f'{spendguard.__version__}.post{SELECTED_RUNTIME_FIXTURE_POST_RELEASE}'
    metadata_root = f'llm_spendguard-{version}.dist-info'
    payload = {str(path.relative_to(package.parent)): path.read_bytes()
               for path in package.rglob('*') if path.is_file() and '__pycache__' not in path.parts}
    initializer = 'spendguard/__init__.py'
    payload[initializer] += f'\n__version__ = {version!r}\n'.encode()
    requires = ''.join(f'Requires-Dist: {requirement}\n' for requirement in requirements)
    payload[f'{metadata_root}/METADATA'] = f'Metadata-Version: 2.1\nName: llm-spendguard\nVersion: {version}\n{requires}'.encode()
    payload[f'{metadata_root}/WHEEL'] = b'Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n'
    record_name = f'{metadata_root}/RECORD'
    record_stream = io.StringIO()
    writer = csv.writer(record_stream)
    for name, content in payload.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b'=').decode()
        writer.writerow((name, f'sha256={digest}', len(content)))
    writer.writerow((record_name, '', ''))
    payload[record_name] = record_stream.getvalue().encode()
    wheel = root / f'llm_spendguard-{version}-py3-none-any.whl'
    with zipfile.ZipFile(wheel, 'w') as archive:
        for name, content in payload.items():
            archive.writestr(name, content)
    return wheel, version


def build_selected_runtime_dependency_wheel(root, name):
    """Repack the installed distribution, including its native ABI-tagged files."""
    installed = importlib.metadata.distribution(name)
    metadata = installed.read_text('WHEEL')
    tag = next(line.split(': ', 1)[1] for line in metadata.splitlines() if line.startswith('Tag: '))
    normalized = name.replace('-', '_')
    wheel = root / f'{normalized}-{installed.version}-{tag}.whl'
    record_name = next(str(entry) for entry in installed.files if str(entry).endswith('.dist-info/RECORD'))
    record_stream = io.StringIO()
    writer = csv.writer(record_stream)
    with zipfile.ZipFile(wheel, 'w') as archive:
        for entry in installed.files:
            path = Path(str(entry))
            source = Path(installed.locate_file(entry))
            if (not path.is_absolute() and '..' not in path.parts and '__pycache__' not in path.parts
                    and source.is_file() and str(path) != record_name):
                content = source.read_bytes()
                archive.writestr(str(path), content)
                digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b'=').decode()
                writer.writerow((str(path), f'sha256={digest}', len(content)))
        writer.writerow((record_name, '', ''))
        archive.writestr(record_name, record_stream.getvalue())
    return wheel


def verify_selected_runtime_carries_isolated_dependencies_and_precedes_host():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        cache = root / 'wheel-cache'
        cache.mkdir()
        dependencies = ('psutil', 'platformdirs')
        for dependency in dependencies:
            build_selected_runtime_dependency_wheel(cache, dependency)
        wheel, version = build_selected_runtime_fixture_wheel(root, dependencies)
        venv = root / 'external'
        environment = dict(os.environ, HOME=str(root / 'home'), SPENDGUARD_HOME=str(root / 'ledger'),
                           PYTHONUSERBASE=str(root / 'user'))
        environment.pop('PYTHONPATH', None)
        environment.pop('PYTHONHOME', None)
        subprocess.run([sys.executable, '-m', 'venv', str(venv)], env=environment, check=True,
                       timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
        python = venv / 'bin' / 'python'
        absent = subprocess.run([str(python), '-I', '-c',
                                 'import importlib.util,sys; sys.exit(any(importlib.util.find_spec(n) for n in sys.argv[1:]))',
                                 *dependencies], env=environment, capture_output=True, text=True,
                                timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
        assert absent.returncode == 0, absent.stderr
        prepare = distribution_user_site.prepare_selected_distribution_user_runtime
        options = ({'python': str(python), 'wheel_cache': cache, 'timeout': SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S}
                   if 'python' in inspect.signature(prepare).parameters else {})
        runtime = prepare(wheel, version, root / 'runtimes', **options)
        isolated = subprocess.run([str(python), '-I', '-s', '-c',
                                   'import sys; sys.path.insert(0, sys.argv[1]); import spendguard,psutil,platformdirs; '
                                   'print(psutil.__file__); print(platformdirs.__file__)', str(runtime)],
                                  env=environment, capture_output=True, text=True,
                                  timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
        assert isolated.returncode == 0, isolated.stderr
        assert all(Path(path).is_relative_to(runtime) for path in isolated.stdout.splitlines()), isolated.stdout
        site = subprocess.run([str(python), '-I', '-c', 'import sysconfig; print(sysconfig.get_path("purelib"))'],
                              env=environment, capture_output=True, text=True, check=True,
                              timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S).stdout.strip()
        site = Path(site)
        (site / 'psutil.py').write_text('raise RuntimeError("host dependency shadowed runtime")\n')
        (site / 'sitecustomize.py').write_text(setup._sitecustomize_hook_source(str(runtime)))
        startup = subprocess.run([str(python), '-c', 'import psutil; print(psutil.__file__)'], env=environment,
                                 capture_output=True, text=True, timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
        assert startup.returncode == 0, startup.stderr
        assert Path(startup.stdout.strip()).is_relative_to(runtime), startup.stdout
    print('selected runtime isolated dependencies and precedence: PASS')


def verify_distribution_external_interpreter_converges_without_host_dependencies():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        cache = root / 'wheel-cache'
        cache.mkdir()
        dependencies = ('psutil', 'platformdirs')
        for dependency in dependencies:
            build_selected_runtime_dependency_wheel(cache, dependency)
        wheel, version = build_selected_runtime_fixture_wheel(cache, dependencies)
        python_home = root / 'python-home'
        stdlib = python_home / 'lib' / f'python{sys.version_info.major}.{sys.version_info.minor}'
        stdlib.mkdir(parents=True)
        for entry in Path(sysconfig.get_path('stdlib')).iterdir():
            if entry.name not in {'site-packages', distribution_user_site.EXTERNALLY_MANAGED_MARKER}:
                (stdlib / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
        interpreter = python_home / 'bin' / 'python'
        interpreter.parent.mkdir()
        shutil.copy2(sys._base_executable, interpreter)
        environment = dict(os.environ, HOME=str(root / 'home'), SPENDGUARD_HOME=str(root / 'ledger'),
                           PYTHONUSERBASE=str(root / 'user'), PYTHONHOME=str(python_home))
        environment.pop('PYTHONPATH', None)
        environment.pop('PYTHONNOUSERSITE', None)
        subprocess.run([str(interpreter), '-m', 'ensurepip'], env=environment, check=True, capture_output=True,
                       timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
        (stdlib / distribution_user_site.EXTERNALLY_MANAGED_MARKER).touch()
        before = subprocess.run([str(interpreter), '-I', '-c',
                                 'import importlib.util,sys; sys.exit(any(importlib.util.find_spec(n) for n in sys.argv[1:]))',
                                 *dependencies], env=environment, capture_output=True, text=True,
                                timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
        assert before.returncode == 0, before.stderr
        target = {'sha': 'fixture', 'version': version, 'green_version': version, 'checkout': str(root)}
        policy = {'probe_timeout_s': SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S,
                  'install_timeout_s': SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S}
        inventory = {'interpreters': [{'python': str(interpreter), 'kind': 'framework-python'}], 'gaps': []}
        audit = {'consumers': [], 'pruned_at_depth': []}
        original_config = distribution.distribution_config_value
        locations = {distribution_user_site.USER_SITE_RUNTIME_SETTING: root / 'runtimes',
                     distribution_user_site.USER_SITE_QUARANTINE_SETTING: root / 'quarantine'}
        def fixture_config(key):
            return str(locations[key]) if key in locations else original_config(key)
        with mock.patch.dict(os.environ, environment, clear=True), \
             mock.patch('spendguard.platform.host_scheduler_boundary.require_host_installation_consistency'), \
             mock.patch.object(distribution, 'resolve_distribution_target', return_value=target), \
             mock.patch.object(distribution, 'distribution_policy', return_value=policy), \
             mock.patch.object(distribution.consumer_audit, 'audit_consumer_workspaces', return_value=audit), \
             mock.patch.object(distribution.setup, 'discover_distribution_interpreters', return_value=inventory), \
             mock.patch.object(distribution, 'prepare_distribution_checkout', return_value=root), \
             mock.patch.object(distribution, 'ensure_distribution_wheel', return_value=wheel), \
             mock.patch.object(distribution, 'distribution_wheel_cache_path', return_value=cache), \
             mock.patch.object(distribution, 'distribution_config_value', side_effect=fixture_config), \
             mock.patch.object(distribution, 'attest_distribution_api_consumers', return_value=[]), \
             mock.patch.object(distribution, 'attest_distribution_daemons', return_value=[]), \
             mock.patch.object(distribution, 'attest_distribution_host', return_value=distribution.distribution_surface_row('host', 'host')):
            result = distribution.distribute_fleet(settings={}, roots=[])
        assert result['preflight']['passed'], result
        row = next((row for row in result['surfaces'] if row['surface'] == str(interpreter)), result)
        assert not row.get('straggler_reason'), row
        assert row.get('action_taken') == 'user-hook-no-pip', row
        startup = subprocess.run([str(interpreter), '-c', 'import spendguard,psutil,platformdirs; spendguard.require(); '
                                  'print(spendguard.__version__)'], env=environment, capture_output=True, text=True,
                                 timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
        assert startup.returncode == 0 and startup.stdout.strip() == version, (startup.stdout, startup.stderr)
        unchanged = subprocess.run([str(interpreter), '-I', '-c',
                                    'import importlib.util,sys; sys.exit(any(importlib.util.find_spec(n) for n in sys.argv[1:]))',
                                    *dependencies], env=environment, capture_output=True, text=True,
                                   timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
        assert unchanged.returncode == 0, unchanged.stderr
    print('external interpreter full distribution convergence: PASS')


def verify_selected_runtime_real_base_startup():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        wheel, version = build_selected_runtime_fixture_wheel(root)
        runtime_root = root / 'runtimes'
        runtime = distribution_user_site.prepare_selected_distribution_user_runtime(wheel, version, runtime_root)
        assert runtime != Path(spendguard.__file__).parent.parent
        runtime.chmod(distribution_user_site.USER_RUNTIME_DIRECTORY_WRITABLE_MODE)
        extra = runtime / 'unexpected.py'
        extra.write_text('unexpected payload')
        try:
            distribution_user_site.prepare_selected_distribution_user_runtime(wheel, version, runtime_root)
        except ValueError as error:
            assert 'RECORD file set mismatch' in str(error)
        else:
            raise AssertionError('extra runtime payload passed RECORD guard')
        extra.unlink()
        runtime.chmod(distribution_user_site.USER_RUNTIME_DIRECTORY_READ_ONLY_MODE)
        damaged = runtime / 'spendguard' / '__init__.py'
        original = damaged.read_bytes()
        damaged.chmod(0o644)
        damaged.write_bytes(original + b'\n# altered\n')
        try:
            distribution_user_site.prepare_selected_distribution_user_runtime(wheel, version, runtime_root)
        except ValueError as error:
            assert 'RECORD mismatch' in str(error)
        else:
            raise AssertionError('modified selected runtime passed RECORD guard')
        damaged.write_bytes(original)
        damaged.chmod(distribution_user_site.USER_RUNTIME_READ_ONLY_MODE)
        home = root / 'python-home'
        stdlib = home / 'lib' / f'python{sys.version_info.major}.{sys.version_info.minor}'
        stdlib.mkdir(parents=True)
        for entry in Path(sysconfig.get_path('stdlib')).iterdir():
            if entry.name != distribution_user_site.EXTERNALLY_MANAGED_MARKER:
                (stdlib / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
        (stdlib / distribution_user_site.EXTERNALLY_MANAGED_MARKER).touch()
        interpreter = home / 'bin' / 'python'
        interpreter.parent.mkdir()
        shutil.copy2(sys._base_executable, interpreter)
        dependencies = root / 'dependencies'
        dependencies.mkdir()
        for entry in Path(sysconfig.get_path('purelib')).iterdir():
            if entry.suffix == '.pth' or entry.name in {'sitecustomize.py', 'usercustomize.py', 'spendguard'}:
                continue
            (dependencies / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
        environment = dict(os.environ, PYTHONHOME=str(home), PYTHONUSERBASE=str(root / 'user'),
                           PYTHONPATH=str(dependencies), SPENDGUARD_HOME=str(root / 'ledger'))
        environment.pop('PYTHONNOUSERSITE', None)
        old_environment = os.environ.copy()
        try:
            os.environ.update(environment)
            paths = distribution_user_site.probe_distribution_user_site(
                str(interpreter), SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
            assert paths['externally_managed'] is True
            assert distribution_user_site.install_selected_distribution_user_hook(
                str(interpreter), wheel, version, runtime_root, setup._install_hook_source_path, SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S) == 0
            # Exercise the real apply rollback after an editable install fails.
            site = Path(paths['site'])
            site.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(wheel) as archive:
                archive.extractall(site)
            assert setup._install_hook_source_path(str(site), user=True, python=str(interpreter), install_pkg=False) == 0
            target = {'sha': 'fixture', 'version': version, 'green_version': version, 'checkout': str(root)}
            inventory = {'interpreters': [{'python': str(interpreter), 'kind': 'framework-python'}], 'gaps': []}
            audit = {'consumers': [], 'pruned_at_depth': []}
            original_distribution_config_value = distribution.distribution_config_value
            with mock.patch.object(distribution, 'resolve_distribution_target', return_value=target), \
                 mock.patch.object(distribution, 'distribution_policy', return_value={
                     'probe_timeout_s': SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S,
                     'install_timeout_s': SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S}), \
                 mock.patch.object(distribution.consumer_audit, 'audit_consumer_workspaces', return_value=audit), \
                 mock.patch.object(distribution.setup, 'discover_distribution_interpreters', return_value=inventory), \
                 mock.patch.object(distribution, 'inspect_distribution_install', return_value={}), \
                 mock.patch.object(distribution, 'probe_distribution_interpreter', return_value={}), \
                 mock.patch.object(distribution, 'attest_distribution_api_consumers', return_value=[]), \
                 mock.patch.object(distribution, 'attest_distribution_daemons', return_value=[]), \
                 mock.patch.object(distribution, 'attest_distribution_host', return_value=distribution.distribution_surface_row('host', 'host')), \
                 mock.patch.object(distribution, 'prepare_distribution_checkout', return_value=root), \
                 mock.patch.object(distribution, 'ensure_distribution_wheel', return_value=wheel), \
                 mock.patch.object(distribution, 'evaluate_distribution_preflight', return_value=(wheel, {
                     'evaluated': True, 'passed': True, 'failures': [], 'surfaces': []})), \
                 mock.patch.object(distribution.fleet, '_refresh_editable_install', side_effect=RuntimeError('injected install failure')), \
                 mock.patch('spendguard.platform.host_scheduler_boundary.require_host_installation_consistency'), \
                 mock.patch.object(distribution, 'distribution_config_value', side_effect=lambda key: str(root / 'state') if key == distribution_user_site.USER_SITE_QUARANTINE_SETTING else original_distribution_config_value(key)), \
                 mock.patch.object(distribution_user_site, 'probe_distribution_user_site', return_value={
                     'site': str(site), 'externally_managed': False}):
                result = distribution.distribute_fleet(settings={})
            row = next((row for row in result['surfaces'] if row['surface'] == str(interpreter)), result)
            restored = subprocess.run([str(interpreter), '-c', 'import spendguard; spendguard.require()'],
                                      env=environment, capture_output=True, text=True,
                                      timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)
            assert restored.returncode == 0, restored.stderr
            assert 'prior installation restored' in row.get('straggler_reason', ''), row
        finally:
            os.environ.clear()
            os.environ.update(old_environment)
        probe = "import sys,json;preloaded='spendguard' in sys.modules;import spendguard;spendguard.require();print(json.dumps({'armed':preloaded,'version':spendguard.__version__,'file':spendguard.__file__}))"
        completed = subprocess.run([str(interpreter), '-c', probe], env=environment, capture_output=True,
                                   text=True, timeout=SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S, check=True)
        report = json.loads(completed.stdout)
        assert report['armed'] is True
        assert report['version'] == version, report
        assert Path(report['file']).is_relative_to(site), report
    print('selected distribution user runtime: PASS (real externally-managed startup; RECORD tamper refused)')


def verify_install_user_site_probe_has_deadline():
    with contextlib.redirect_stdout(io.StringIO()), \
            mock.patch('subprocess.run', side_effect=subprocess.TimeoutExpired('probe', SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S)) as probe:
        assert setup._install_hook_source_path(None, user=True) == 1
    assert probe.call_args.kwargs['timeout'] == setup._USER_SITE_INSTALL_PROBE_TIMEOUT_SECONDS
    print('user-site install probe deadline: PASS')


def verify_selected_runtime_threads_probe_timeout():
    timeout = SELECTED_RUNTIME_FIXTURE_PROBE_TIMEOUT_S
    with mock.patch.object(distribution_user_site, 'prepare_selected_distribution_user_runtime', return_value=Path.cwd()), \
            mock.patch.object(setup, '_install_hook_source_path', return_value=1) as installer:
        assert distribution_user_site.install_selected_distribution_user_hook(
            sys.executable, None, None, None, installer, timeout) == 1
    assert installer.call_args.kwargs['probe_timeout'] == timeout
    with mock.patch('subprocess.run') as probe, \
            mock.patch.object(setup, 'lock_distribution_user_site_processes') as lock, \
            mock.patch.object(setup, '_install_hook_source_path_locked', return_value=0) as locked:
        probe.return_value.stdout = str(Path.cwd())
        lock.return_value.__enter__.return_value = None
        assert setup._install_hook_source_path(None, user=True, probe_timeout=timeout) == 0
    assert probe.call_args.kwargs['timeout'] == timeout
    assert locked.call_args.args[-1] == timeout
    with mock.patch('spendguard.manage.token_operations.run_owned_lane_subprocess') as owned:
        setup._run_user_site_locked_probe([sys.executable], probe_timeout=timeout)
    assert owned.call_args.kwargs['timeout'] == timeout
    print('selected runtime probe timeout propagation: PASS')


if __name__ == '__main__':
    verify_distribution_external_interpreter_converges_without_host_dependencies()
    verify_selected_runtime_carries_isolated_dependencies_and_precedes_host()
    verify_install_user_site_probe_has_deadline()
    verify_selected_runtime_threads_probe_timeout()
    verify_selected_runtime_real_base_startup()
