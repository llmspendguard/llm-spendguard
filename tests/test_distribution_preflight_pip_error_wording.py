"""Captured pip resolver diagnostics retain the missing transitive requirement."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-preflight-pip-error-wording-")
from subprocess import CompletedProcess
from unittest.mock import patch

from spendguard.platform import distribution

PREFLIGHT_PIP_262_STDERR = '''ERROR: Could not find a version that satisfies the requirement preflight-missing-child-fixture (from preflight-cached-parent-fixture) (from versions: none)
ERROR: No matching distribution found for preflight-missing-child-fixture
'''
PREFLIGHT_PIP_263_STDERR = '''ERROR: Could not find a version that satisfies the requirement preflight-missing-child-fixture (from preflight-cached-parent-fixture) (from versions: none)
ERROR: No matching distribution found for preflight-missing-child-fixture (from preflight-cached-parent-fixture)
'''
PREFLIGHT_PIP_PARENT = 'preflight-cached-parent-fixture'
PREFLIGHT_PIP_CHILD = 'preflight-missing-child-fixture'
PREFLIGHT_PIP_TIMEOUT = 30
PREFLIGHT_PIP_PLAIN_LINE = 'ERROR: No matching distribution found for preflight-missing-child-fixture'
PREFLIGHT_PIP_PARENT_LINE = 'ERROR: No matching distribution found for preflight-missing-child-fixture (from preflight-cached-parent-fixture)'
PREFLIGHT_PIP_MARKER_LINE = 'ERROR: No matching distribution found for preflight-missing-child-fixture>=1.0; python_version < "99"'
PREFLIGHT_PIP_MARKER_PARENT_LINE = 'ERROR: No matching distribution found for preflight-missing-child-fixture>=1.0; python_version < "99" (from preflight-cached-parent-fixture)'


def test_distribution_preflight_captured_pip_error_wording():
    for stderr in (PREFLIGHT_PIP_262_STDERR, PREFLIGHT_PIP_263_STDERR):
        responses = [CompletedProcess([], 0, stdout='', stderr=''),
                     CompletedProcess([], 1, stdout='', stderr=stderr),
                     CompletedProcess([], 1, stdout='', stderr=stderr)]
        with patch.object(distribution.subprocess, 'run', side_effect=responses):
            result = distribution.distribution_preflight_consumer(
                'fixture-python', {'install_timeout_s': PREFLIGHT_PIP_TIMEOUT},
                [(PREFLIGHT_PIP_PARENT, PREFLIGHT_PIP_PARENT)], [], host_pip_prefix=['fixture-pip'])
        assert set(result['unprovidable_requirements']) == {PREFLIGHT_PIP_PARENT, PREFLIGHT_PIP_CHILD}, result


def verify_distribution_preflight_final_line(line):
    responses = [CompletedProcess([], 0, stdout='', stderr=''),
                 CompletedProcess([], 1, stdout='', stderr=line),
                 CompletedProcess([], 1, stdout='', stderr=line)]
    with patch.object(distribution.subprocess, 'run', side_effect=responses):
        result = distribution.distribution_preflight_consumer(
            'fixture-python', {'install_timeout_s': PREFLIGHT_PIP_TIMEOUT},
            [(PREFLIGHT_PIP_PARENT, PREFLIGHT_PIP_PARENT)], [], host_pip_prefix=['fixture-pip'])
    assert PREFLIGHT_PIP_CHILD in result['unprovidable_requirements'], (line, result)


def test_distribution_preflight_complete_pip_requirements():
    for line in (PREFLIGHT_PIP_PLAIN_LINE, PREFLIGHT_PIP_PARENT_LINE,
                 PREFLIGHT_PIP_MARKER_LINE, PREFLIGHT_PIP_MARKER_PARENT_LINE):
        verify_distribution_preflight_final_line(line)


if __name__ == '__main__':
    test_distribution_preflight_captured_pip_error_wording()
    test_distribution_preflight_complete_pip_requirements()
