"""Offline preflight uses the host resolver against each consumer interpreter."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-preflight-review-")
from pathlib import Path
from unittest.mock import patch
import subprocess
import sys
import venv
import zipfile

from spendguard.platform import distribution, setup

PREFLIGHT_REVIEW_TIMEOUT = 30
PREFLIGHT_REVIEW_TARGET = {'version': '1.0', 'sha': 'fixture'}
PREFLIGHT_REVIEW_POLICY = {'install_timeout_s': PREFLIGHT_REVIEW_TIMEOUT}
PREFLIGHT_REVIEW_VERSION = '1.0'


def preflight_review_runtime(tmp_path, *, with_pip=True):
    runtime = tmp_path / 'runtime'
    venv.EnvBuilder(with_pip=with_pip).create(runtime)
    python = runtime / 'bin' / 'python'
    site = subprocess.run([str(python), '-c', 'import sysconfig; print(sysconfig.get_path("purelib"))'],
                          env=distribution.distribution_clean_environment(), check=True,
                          capture_output=True, text=True).stdout.strip()
    return python, Path(site)


def preflight_review_installed(site, name, version=PREFLIGHT_REVIEW_VERSION):
    record = site / f'{name.replace("-", "_")}-{version}.dist-info'
    record.mkdir()
    (record / 'METADATA').write_text(f'Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n')


def preflight_review_wheel(directory, name, requirements=(), version=PREFLIGHT_REVIEW_VERSION):
    stem = f'{name.replace("-", "_")}-{version}'
    wheel = directory / f'{stem}-py3-none-any.whl'
    with zipfile.ZipFile(wheel, 'w') as archive:
        archive.writestr(f'{stem}.dist-info/METADATA',
                         f'Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n' +
                         ''.join(f'Requires-Dist: {item}\n' for item in requirements))
        archive.writestr(f'{stem}.dist-info/WHEEL',
                         'Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n')
        archive.writestr(f'{stem}.dist-info/RECORD', '')
    return wheel


def preflight_review_evaluate(wheel, python, cache, *, external=False):
    candidate = (str(python), {'kind': 'system' if external else 'venv'}, None)
    plans = {str(python): {'externally_managed': True}} if external else None
    with patch.object(distribution, 'distribution_wheel_cache_path', return_value=cache), \
         patch.object(distribution, 'probe_distribution_interpreter', return_value={}), \
         patch.object(distribution, 'distribution_wheel_interpreter_on_target', return_value=False):
        return distribution.evaluate_distribution_preflight(
            wheel, True, False, PREFLIGHT_REVIEW_TARGET, PREFLIGHT_REVIEW_POLICY,
            [candidate], user_site_plans=plans)[1]


def test_preflight_review_consumer_pip_and_prerelease_installed(tmp_path):
    python, site = preflight_review_runtime(tmp_path)
    dependency = 'preflight-prerelease-fixture'
    preflight_review_installed(site, dependency, '1.0rc1')
    wheel = preflight_review_wheel(tmp_path, 'llm-spendguard', [dependency])
    result = preflight_review_evaluate(wheel, python, tmp_path)
    assert result['passed'], result
    command = result['surfaces'][0]['pip']['command']
    prefix, error = distribution.distribution_host_pip_capability()
    assert error is None and command[:len(prefix) + 1] == [*prefix, '--python']
    assert str(python) in command and '--dry-run' in command and '--no-index' in command
    options = setup.consumer_wheel_install_options(wheel.parent)
    assert command[len(prefix) + 3:] == [*options, '--dry-run', str(wheel), dependency], command


def test_preflight_review_missing_consumer_pip_refuses_wheel(tmp_path):
    python, _ = preflight_review_runtime(tmp_path, with_pip=False)
    wheel = preflight_review_wheel(tmp_path, 'llm-spendguard')
    result = preflight_review_evaluate(wheel, python, tmp_path)
    assert result['evaluated'] and not result['passed']
    assert result['failures'][0]['error'] == distribution.DISTRIBUTION_CONSUMER_PIP_MISSING_REASON


def test_preflight_review_options_match_install_commands(tmp_path):
    python = sys.executable
    cache = tmp_path / 'wheels'
    wheel_options = setup.consumer_wheel_install_options(cache)
    wheel_command = setup.consumer_wheel_install_command(python, cache, PREFLIGHT_REVIEW_VERSION)
    assert wheel_command == [python, '-m', 'pip', 'install', *wheel_options, wheel_command[-1]]
    with patch.object(setup, '_declared_setuptools_build_requirement'), \
         patch.object(setup, '_consumer_has_satisfying_setuptools', return_value=True):
        options = setup.consumer_editable_install_options(True, wheel_cache=cache)
        command = setup._consumer_editable_install_command(python, tmp_path, PREFLIGHT_REVIEW_TIMEOUT, {}, wheel_cache=cache)
    assert command == [python, '-m', 'pip', 'install', '-e', str(tmp_path), *options]


def test_preflight_review_wheel_refresh_cleans_pythonpath(monkeypatch):
    monkeypatch.setenv('PYTHONPATH', 'parent-path')
    with patch.object(setup, 'run_consumer_pip_with_timeout_retry') as run:
        run.return_value.returncode = 0
        setup.refresh_consumer_wheel_package(sys.executable, 'cache', PREFLIGHT_REVIEW_VERSION, PREFLIGHT_REVIEW_TIMEOUT)
    assert 'PYTHONPATH' not in run.call_args.kwargs['environment']


def test_preflight_review_cached_wheel_missing_own_dependency(tmp_path):
    python, _ = preflight_review_runtime(tmp_path)
    parent = 'preflight-cached-parent-fixture'
    missing = 'preflight-missing-child-fixture'
    preflight_review_wheel(tmp_path, parent, [missing])
    wheel = preflight_review_wheel(tmp_path, 'llm-spendguard', [parent])
    result = preflight_review_evaluate(wheel, python, tmp_path)
    assert result['evaluated'] and not result['passed']
    failure = result['failures'][0]
    assert missing in failure['pip']['stderr']
    assert failure['probes'] and failure['probes'][0]['returncode'] != 0
    assert parent in failure['unprovidable_requirements']
    assert missing in failure['unprovidable_requirements']


def test_preflight_review_external_uses_cache_and_ignores_installed(tmp_path):
    python, site = preflight_review_runtime(tmp_path)
    installed = 'preflight-installed-fixture'
    cached = 'preflight-cached-fixture'
    preflight_review_installed(site, installed)
    preflight_review_wheel(tmp_path, cached)
    wheel = preflight_review_wheel(tmp_path, 'llm-spendguard', [installed, cached])
    refused = preflight_review_evaluate(wheel, python, tmp_path, external=True)
    assert refused['evaluated'] and not refused['passed']
    assert refused['failures'][0]['unprovidable_requirements'] == [installed]
    for evidence in [refused['surfaces'][0]['pip'], *refused['surfaces'][0]['probes']]:
        assert '--break-system-packages' not in evidence['command']
        assert '--no-index' in evidence['command']
        assert '--find-links' in evidence['command']
        assert '--ignore-installed' in evidence['command']
        assert {'command', 'returncode', 'stdout', 'stderr'} <= evidence.keys()
    preflight_review_wheel(tmp_path, installed)
    passed = preflight_review_evaluate(wheel, python, tmp_path, external=True)
    assert passed['evaluated'] and passed['passed'], passed


def test_preflight_review_target_skipped_and_missing_wheel_status():
    candidate = ('/fixture/python', {'kind': 'venv'}, None)
    with patch.object(distribution, 'probe_distribution_interpreter', return_value={}), \
         patch.object(distribution, 'distribution_wheel_interpreter_on_target', return_value=True), \
         patch.object(distribution, 'compare_distribution_wheel_record', return_value=(True, '')):
        _, skipped = distribution.evaluate_distribution_preflight(
            None, True, False, PREFLIGHT_REVIEW_TARGET, PREFLIGHT_REVIEW_POLICY, [candidate])
    assert skipped['passed']
    assert skipped['surfaces'][0]['status'] == 'skipped (already on target)'
    with patch.object(distribution, 'probe_distribution_interpreter', return_value={}), \
         patch.object(distribution, 'distribution_wheel_interpreter_on_target', return_value=True), \
         patch.object(distribution, 'cached_distribution_wheels', return_value=[]):
        _, unproved = distribution.evaluate_distribution_preflight(
            None, True, False, PREFLIGHT_REVIEW_TARGET, PREFLIGHT_REVIEW_POLICY, [candidate])
    assert not unproved['passed']
    with patch.object(distribution, 'probe_distribution_interpreter', return_value={}), \
         patch.object(distribution, 'distribution_wheel_interpreter_on_target', return_value=False), \
         patch.object(distribution, 'cached_distribution_wheels', return_value=[]):
        _, preview = distribution.evaluate_distribution_preflight(
            None, True, False, PREFLIGHT_REVIEW_TARGET, PREFLIGHT_REVIEW_POLICY, [candidate])
        _, real = distribution.evaluate_distribution_preflight(
            None, False, False, PREFLIGHT_REVIEW_TARGET, PREFLIGHT_REVIEW_POLICY, [candidate])
    assert not preview['failures'] and preview['surfaces'][0]['status'] == 'not_evaluated'
    assert real['failures'] and not real['passed']


def test_preflight_review_undriveable_interpreter_is_not_evaluated(tmp_path):
    wheel = preflight_review_wheel(tmp_path, 'llm-spendguard', ['missing-fixture'])
    result = preflight_review_evaluate(wheel, tmp_path / 'absent-python', tmp_path)
    assert not result['evaluated'] and not result['failures']
    evidence = result['surfaces'][0]
    assert evidence['status'] == 'not_evaluated' and evidence['drive']['returncode'] != 0
    assert evidence['drive']['stderr']


def test_preflight_review_old_host_pip_has_named_remedy():
    from subprocess import CompletedProcess
    old_pip = CompletedProcess([], 0, stdout="pip 1.0 from fixture", stderr="")
    with patch.object(distribution.subprocess, 'run', return_value=old_pip):
        prefix, reason = distribution.distribution_host_pip_capability()
        assert prefix is None and 'host pip 1.0' in reason and 'upgrade host pip' in reason
        result = distribution.distribute_fleet(check=True)
    assert result['exit_code'] == 1 and reason in distribution.render_distribution_table(result)


def test_preflight_review_editable_uses_target_manifest(tmp_path):
    (tmp_path / 'pyproject.toml').write_text('[project]\ndependencies = ["working-tree-only"]\n')
    manifest = '[project]\ndependencies = ["target-only"]\n[build-system]\nrequires = ["setuptools"]\n'
    candidate = ('/fixture/python', {'kind': 'venv'}, None)
    result = {'surface': candidate[0], 'evaluated': True, 'unprovidable_requirements': [], 'probes': []}
    with patch.object(distribution.release, '_git_src', return_value=manifest) as git, \
         patch.object(distribution, 'probe_distribution_interpreter', return_value={}), \
         patch.object(distribution, 'distribution_editable_install_already_on_target', return_value=False), \
         patch.object(distribution, 'cached_distribution_wheels', return_value=[]), \
         patch.object(setup, '_consumer_has_satisfying_setuptools', return_value=True), \
         patch.object(distribution, 'distribution_preflight_consumer', side_effect=lambda *a, **k: dict(result)) as consumer:
        _, outcome = distribution.evaluate_distribution_preflight(
            None, True, False, PREFLIGHT_REVIEW_TARGET, PREFLIGHT_REVIEW_POLICY, [], [candidate], tmp_path)
    assert outcome['passed'], outcome
    git.assert_called_once_with('show', 'fixture:pyproject.toml')
    assert consumer.call_args_list[0].args[2] == [('target-only', 'target-only')]
    with patch.object(setup, '_declared_setuptools_build_requirement'), \
         patch.object(setup, '_consumer_has_satisfying_setuptools', return_value=True), \
         patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, 'false', '')):
        command = setup._consumer_editable_install_command(
            candidate[0], tmp_path, PREFLIGHT_REVIEW_TIMEOUT, distribution.distribution_clean_environment(),
            wheel_cache=distribution.distribution_wheel_cache_path())
    assert consumer.call_args_list[0].args[3] == command[6:]


if __name__ == '__main__':
    import tempfile
    for test in (test_preflight_review_consumer_pip_and_prerelease_installed,
                 test_preflight_review_missing_consumer_pip_refuses_wheel,
                 test_preflight_review_options_match_install_commands,
                 test_preflight_review_cached_wheel_missing_own_dependency,
                 test_preflight_review_external_uses_cache_and_ignores_installed,
                 test_preflight_review_editable_uses_target_manifest,
                 test_preflight_review_undriveable_interpreter_is_not_evaluated):
        with tempfile.TemporaryDirectory() as directory:
            test(Path(directory))
    test_preflight_review_target_skipped_and_missing_wheel_status()
    test_preflight_review_old_host_pip_has_named_remedy()
    from pytest import MonkeyPatch
    with MonkeyPatch.context() as monkeypatch:
        test_preflight_review_wheel_refresh_cleans_pythonpath(monkeypatch)
