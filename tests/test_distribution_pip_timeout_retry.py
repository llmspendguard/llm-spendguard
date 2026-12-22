"""A timed-out consumer pip install is retried and remains a named failure."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-pip-timeout-retry-")
import subprocess
from unittest import mock

from spendguard.platform import setup

PIP_TIMEOUT_SECONDS = 0.5
EXPECTED_ATTEMPTS = 2
EXPECTED_SUCCESSFUL_REFRESH_CALLS_AFTER_RETRY = EXPECTED_ATTEMPTS + 1
FIXTURE_VERSION = '1.0'
FIXTURE_PYTHON = 'fixture-python'
FIXTURE_WHEEL_DIRECTORY = 'fixture-wheel-directory'


def guard_distribution_pip_timeout_retry():
    timeout = subprocess.TimeoutExpired(FIXTURE_PYTHON, PIP_TIMEOUT_SECONDS)
    success = subprocess.CompletedProcess([], 0, '', '')
    with mock.patch.object(subprocess, 'run', side_effect=[timeout, success, success]) as run:
        setup.refresh_consumer_wheel_package(
            FIXTURE_PYTHON, FIXTURE_WHEEL_DIRECTORY, FIXTURE_VERSION, PIP_TIMEOUT_SECONDS)
        assert run.call_count == EXPECTED_SUCCESSFUL_REFRESH_CALLS_AFTER_RETRY
        assert run.call_args_list[0].args[0] == run.call_args_list[1].args[0]
        assert run.call_args_list[1].args[0] != run.call_args_list[2].args[0]
    with mock.patch.object(subprocess, 'run', side_effect=timeout) as run:
        try:
            setup.refresh_consumer_wheel_package(
                FIXTURE_PYTHON, FIXTURE_WHEEL_DIRECTORY, FIXTURE_VERSION, PIP_TIMEOUT_SECONDS)
        except RuntimeError as exc:
            assert 'retryable' in str(exc) and isinstance(exc.__cause__, subprocess.TimeoutExpired)
        else:
            raise AssertionError('exhausted timeout should be named retryable')
        assert run.call_count == EXPECTED_ATTEMPTS


if __name__ == '__main__':
    guard_distribution_pip_timeout_retry()
    print('distribution pip timeout retry: PASS')
