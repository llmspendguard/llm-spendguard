"""Distribution runtime dependency cases."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-runtime-dependency-")
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from spendguard.platform import distribution
import _distribution_runtime_dependency_fixture as dependency_fixture
from _distribution_runtime_dependency_fixture import (
    DISTRIBUTION_PIN_NEW_VERSION, DISTRIBUTION_PIN_OLD_VERSION, distribution_fleet_real_venv_case,
)

DISTRIBUTION_FRAMEWORK_EXCLUSION_PROOF_NAMES = {
    'test', 'tests', 'idlelib', 'tkinter', 'turtledemo',
    'doc', 'docs', 'man', '.idea', '.vscode',
}
DISTRIBUTION_FRAMEWORK_RETAINED_PROOF_FILE = 'os.py'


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



def test_distribution_shared_framework_target_proof():
    original_copytree = dependency_fixture.shutil.copytree
    framework_copies = []

    def observe_framework_copy(source, destination, *arguments, **options):
        if not arguments:
            framework_copies.append((Path(source), options.get('ignore')))
        return original_copytree(source, destination, *arguments, **options)

    with patch.object(dependency_fixture.shutil, 'copytree', side_effect=observe_framework_copy):
        result, rows, pythons, versions, before, after = distribution_fleet_real_venv_case(
            [{0, 1}, {0}], shared_framework_site=True)
    assert len(framework_copies) == len(pythons)
    assert framework_copies[0][0] == Path(dependency_fixture.sys.base_prefix)
    assert framework_copies[1][0] == Path(pythons[0]).parent.parent
    for _, ignore in framework_copies:
        assert ignore is not None
        assert DISTRIBUTION_FRAMEWORK_EXCLUSION_PROOF_NAMES <= ignore(
            dependency_fixture.sys.base_prefix,
            DISTRIBUTION_FRAMEWORK_EXCLUSION_PROOF_NAMES | {DISTRIBUTION_FRAMEWORK_RETAINED_PROOF_FILE})
        assert DISTRIBUTION_FRAMEWORK_RETAINED_PROOF_FILE not in ignore(
            dependency_fixture.sys.base_prefix, {DISTRIBUTION_FRAMEWORK_RETAINED_PROOF_FILE})
    assert result['exit_code'] != 0 and not result['preflight']['passed'], result
    assert {failure['surface'] for failure in result['preflight']['failures']} == set(pythons)
    assert versions == [DISTRIBUTION_PIN_OLD_VERSION, DISTRIBUTION_PIN_OLD_VERSION]
    assert before == after
    assert rows[pythons[0]]['action_taken'] == 'preflight-refused', rows[pythons[0]]
    assert rows[pythons[1]]['action_taken'] == 'preflight-refused'



def test_copied_interpreter_site_stays_inside_fixture():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        consumer = root / 'consumer'
        consumer.mkdir()
        python = consumer / 'bin' / 'python'
        for site, permitted in ((consumer / 'lib' / 'site-packages', True),
                                (root / 'original' / 'site-packages', False)):
            with patch.object(dependency_fixture, 'apply_fixture_command',
                              return_value=SimpleNamespace(stdout=str(site))):
                if permitted:
                    dependency_fixture.require_fixture_site_inside_copy(python, consumer, {})
                else:
                    with pytest.raises(AssertionError, match='outside its fixture'):
                        dependency_fixture.require_fixture_site_inside_copy(python, consumer, {})


def test_distribution_shared_venv_site_preflight_proof():
    result, rows, pythons, versions, before, after = distribution_fleet_real_venv_case(
        [{0, 1}, {0}], shared_venv_site=True)
    assert [failure['surface'] for failure in result['preflight']['failures']] == [pythons[1]], result
    assert versions == [DISTRIBUTION_PIN_NEW_VERSION, DISTRIBUTION_PIN_NEW_VERSION]
    assert before == after
    assert rows[pythons[0]]['action_taken'] == 'preflight-held', rows[pythons[0]]
    assert pythons[1] in rows[pythons[0]]['straggler_reason']
    assert result['exit_code'] != 0



if __name__ == '__main__':
    test_distribution_unproved_alias_holds_shared_target()
    test_distribution_missing_interpreter_holds_no_target()
    test_distribution_alias_installs_shared_target_once()
    test_distribution_shared_framework_target_proof()
    test_copied_interpreter_site_stays_inside_fixture()
    test_distribution_shared_venv_site_preflight_proof()
