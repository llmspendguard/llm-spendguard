"""Distribution must resolve all runtime dependencies before changing consumers."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribute-refuses-unprovidable-runtime-dependency-")
import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from spendguard.platform import distribution, fleet
from test_distribution_apply_spares_development_checkout import (
    apply_fixture_command, guard_distribution_running_interpreter_site,
)

import _distribution_runtime_dependency_fixture as distribution_fixture
from _distribution_runtime_dependency_fixture import (
    DISTRIBUTION_FLEET_SECOND_DEPENDENCY, DISTRIBUTION_PIN_DEPENDENCY,
    DISTRIBUTION_PIN_DEPENDENCY_MODULE, DISTRIBUTION_PIN_DEPENDENCY_VERSION,
    DISTRIBUTION_PIN_GIT_EMAIL, DISTRIBUTION_PIN_GIT_NAME, DISTRIBUTION_PIN_NEW_VERSION,
    DISTRIBUTION_PIN_OLD_VERSION, DISTRIBUTION_PIN_PACKAGE, DISTRIBUTION_PIN_TIMEOUT,
    DISTRIBUTION_PROOF_PACKAGE_GLOB, DISTRIBUTION_PROOF_PYTHON_PATH,
    distribution_fleet_real_venv_case, distribution_pin_project, distribution_proof_copy_interpreter,
)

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


def test_distribution_proof_template_copy_isolation():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        old = root / 'old'
        distribution_pin_project(old, DISTRIBUTION_PIN_PACKAGE, DISTRIBUTION_PIN_OLD_VERSION, 'spendguard')
        environment = dict(os.environ, PYTHONNOUSERSITE='1', GATE_DISABLE='1', PIP_NO_INDEX='1')
        environment.pop('PYTHONPATH', None)
        first, second = root / 'first', root / 'second'
        distribution_proof_copy_interpreter(first, environment, old, [], set())
        with patch.object(distribution_fixture, 'apply_fixture_command', wraps=apply_fixture_command) as commands:
            distribution_proof_copy_interpreter(second, environment, old, [], set())
            assert not commands.called, 'reusing a state must not build or install again'
        for consumer in (first, second):
            result = apply_fixture_command(consumer / DISTRIBUTION_PROOF_PYTHON_PATH, '-c',
                'import spendguard, sys; print(spendguard.__version__); print(sys.prefix)', env=environment)
            assert result.stdout.splitlines() == [DISTRIBUTION_PIN_OLD_VERSION, str(consumer)]
        first_package = next(first.glob(DISTRIBUTION_PROOF_PACKAGE_GLOB))
        second_package = next(second.glob(DISTRIBUTION_PROOF_PACKAGE_GLOB))
        original = second_package.read_bytes()
        first_package.write_text('mutated')
        assert second_package.read_bytes() == original


def test_distribution_refuses_missing_runtime_dependency_before_mutation():
    distribution_pin_run(False)


def test_distribution_installs_available_runtime_dependency():
    distribution_pin_run(True)



def test_distribution_unproved_alias_holds_shared_target():
    result, rows, pythons, versions, before, after, calls = distribution_fleet_real_venv_case(
        [{0, 1}], alias_venv=True, unproved_alias=True)
    assert calls == 0 and before == after, result
    assert versions == [DISTRIBUTION_PIN_OLD_VERSION] * len(pythons)
    assert rows[pythons[0]]['action_taken'] == 'preflight-held', rows
    assert pythons[1] in rows[pythons[0]]['straggler_reason']


def test_distribution_missing_interpreter_holds_no_target():
    with tempfile.TemporaryDirectory() as temporary:
        missing = str(Path(temporary) / 'missing' / 'bin' / 'python')
        item = {'python': missing, 'kind': 'venv', 'venv': str(Path(missing).parent.parent)}
        planned = [(missing, item, {}, None, 'interpreter unavailable')]
        with patch.object(distribution, 'probe_distribution_interpreter', side_effect=FileNotFoundError(missing)):
            assert distribution.distribution_unproved_target_identities(planned, {}, {}, {}) == []


def test_distribution_alias_installs_shared_target_once():
    result, rows, pythons, versions, _, _, calls = distribution_fleet_real_venv_case(
        [{0, 1}], alias_venv=True)
    assert calls == 1, (calls, result)
    assert versions == [DISTRIBUTION_PIN_NEW_VERSION] * len(pythons)
    assert all(rows[python]['on_version'] for python in pythons), rows


def test_distribution_refusal_does_not_block_other_workspace_arming():
    arm_decisions = []
    result, rows, pythons, _, _, _ = distribution_fleet_real_venv_case(
        [{0, 1}, {0}], arm_decisions=arm_decisions)
    assert arm_decisions == [True, False], (arm_decisions, result)
    assert rows[pythons[1]]['straggler_reason']


def test_distribution_refused_consumer_is_not_restarted():
    result, rows, pythons, _, _, _, restarts = distribution_fleet_real_venv_case(
        [{0, 1}, {0}], consumer_restarts=True)
    requested = [call.kwargs['consumer_id'] for call in restarts]
    assert requested == ['1'], (requested, result)
    assert rows['api:2']['straggler_reason'] == rows[pythons[1]]['straggler_reason']
    assert rows[pythons[1]]['straggler_reason']


def test_distribution_mixed_runtime_preflight_proof():
    result, rows, pythons, versions, before, after = distribution_fleet_real_venv_case([{0, 1}, {0}])
    assert versions == [DISTRIBUTION_PIN_NEW_VERSION, DISTRIBUTION_PIN_OLD_VERSION], (versions, result)
    assert before[1] == after[1]
    assert result['exit_code'] != 0 and not result['preflight']['passed']
    assert [failure['surface'] for failure in result['preflight']['failures']] == [pythons[1]]
    assert rows[pythons[1]]['action_taken'] == 'preflight-refused'
    assert DISTRIBUTION_FLEET_SECOND_DEPENDENCY in rows[pythons[1]]['straggler_reason']
    assert DISTRIBUTION_PIN_DEPENDENCY not in rows[pythons[1]]['straggler_reason']
    assert 'preflight' not in (rows[pythons[0]]['straggler_reason'] or '')


def test_distribution_distinct_missing_requirements_proof():
    result, rows, pythons, _, before, after = distribution_fleet_real_venv_case([{0}, {1}])
    assert before == after
    assert result['exit_code'] != 0
    for python, missing, present in zip(pythons, [DISTRIBUTION_FLEET_SECOND_DEPENDENCY, DISTRIBUTION_PIN_DEPENDENCY],
                                         [DISTRIBUTION_PIN_DEPENDENCY, DISTRIBUTION_FLEET_SECOND_DEPENDENCY]):
        assert missing in rows[python]['straggler_reason'] and present not in rows[python]['straggler_reason'], rows[python]


def test_distribution_shared_framework_target_proof():
    result, rows, pythons, versions, before, after = distribution_fleet_real_venv_case(
        [{0, 1}, {0}], shared_framework_site=True)
    assert result['exit_code'] != 0 and not result['preflight']['passed'], result
    assert {failure['surface'] for failure in result['preflight']['failures']} == set(pythons)
    assert versions == [DISTRIBUTION_PIN_OLD_VERSION, DISTRIBUTION_PIN_OLD_VERSION]
    assert before == after
    assert rows[pythons[0]]['action_taken'] == 'preflight-refused', rows[pythons[0]]
    assert rows[pythons[1]]['action_taken'] == 'preflight-refused'


def test_distribution_shared_venv_site_preflight_proof():
    result, rows, pythons, versions, before, after = distribution_fleet_real_venv_case(
        [{0, 1}, {0}], shared_venv_site=True)
    assert [failure['surface'] for failure in result['preflight']['failures']] == [pythons[1]], result
    assert versions == [DISTRIBUTION_PIN_NEW_VERSION, DISTRIBUTION_PIN_NEW_VERSION]
    assert before == after
    assert rows[pythons[0]]['action_taken'] == 'preflight-held', rows[pythons[0]]
    assert pythons[1] in rows[pythons[0]]['straggler_reason']
    assert result['exit_code'] != 0


def test_distribution_systemic_preflight_failure_pin():
    result, _, _, versions, before, after = distribution_fleet_real_venv_case([set(), set()])
    assert result['exit_code'] != 0 and len(result['preflight']['failures']) == len(versions)
    assert all(version == DISTRIBUTION_PIN_OLD_VERSION for version in versions)
    assert before == after


def test_distribution_all_preflights_pass_pin():
    result, rows, pythons, versions, _, _ = distribution_fleet_real_venv_case([{0, 1}, {0, 1}])
    assert result['exit_code'] == 0, result
    assert result['preflight']['passed'] and not result['preflight']['failures']
    assert all(version == DISTRIBUTION_PIN_NEW_VERSION for version in versions)
    assert all(rows[python]['action_taken'] not in ('preflight-refused', 'preflight-held') for python in pythons)


if __name__ == '__main__':
    test_distribution_proof_template_copy_isolation()
    test_distribution_missing_interpreter_holds_no_target()
    test_distribution_refusal_does_not_block_other_workspace_arming()
    test_distribution_refused_consumer_is_not_restarted()
    test_distribution_unproved_alias_holds_shared_target()
    test_distribution_alias_installs_shared_target_once()
    test_distribution_installs_available_runtime_dependency()
    test_distribution_refuses_missing_runtime_dependency_before_mutation()
    test_distribution_mixed_runtime_preflight_proof()
    test_distribution_distinct_missing_requirements_proof()
    test_distribution_shared_framework_target_proof()
    test_distribution_shared_venv_site_preflight_proof()
    test_distribution_systemic_preflight_failure_pin()
    test_distribution_all_preflights_pass_pin()
