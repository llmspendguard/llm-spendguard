"""The report's concurrent provider collector must abort loudly without joining a wedged worker."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-report-collector-deadline-")

import faulthandler
import concurrent.futures
import os
from pathlib import Path
import subprocess
import sys
import threading
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard import report
from spendguard.store import configuration

CHILD_MODE_ARGUMENT = "--collector-deadline-child"
OPENAI_SOURCE_NAME = "OpenAI"
ANTHROPIC_SOURCE_NAME = "Anthropic"
HANG_SOURCE_ARGUMENT_INDEX = 2
INJECTED_COLLECTOR_DEADLINE_S = 0.15
EXPECTED_CHILD_RETURN_CODE = 0
TEST_MONTH_START = "2026-10-01"
HEALTHY_OPENAI_RESULT = ({"2026-10-01": 1.0}, 2)
HEALTHY_ANTHROPIC_RESULT = ({"2026-10-01": 3.0}, {"model": 3.0})
HEALTHY_GPU_RESULT = ({"2026-10-01": 4.0}, None)
REAL_PULL_ERROR_MESSAGE = "real provider failure"
HUNG_SOURCE_ENTERED = threading.Event()


def _hang_forever(*_args, **_kwargs):
    HUNG_SOURCE_ENTERED.set()
    threading.Event().wait()


def _healthy_openai(*_args, **_kwargs):
    return HEALTHY_OPENAI_RESULT


def _healthy_anthropic(*_args, **_kwargs):
    return HEALTHY_ANTHROPIC_RESULT


def _healthy_gpu(*_args, **_kwargs):
    return HEALTHY_GPU_RESULT


def _raise_real_pull_error(*_args, **_kwargs):
    raise ValueError(REAL_PULL_ERROR_MESSAGE)


def _run_hanging_child(hung_source_name):
    report.REPORT_SOURCE_FETCH_DEADLINE_S = INJECTED_COLLECTOR_DEADLINE_S
    report.openai_by_day = _hang_forever if hung_source_name == OPENAI_SOURCE_NAME else _healthy_openai
    report.anth.cost_by_day = _hang_forever if hung_source_name == ANTHROPIC_SOURCE_NAME else _healthy_anthropic
    report.gpu_by_day = _healthy_gpu
    original_executor_factory = configuration.new_package_exit_bounded_executor
    original_future_result = concurrent.futures.Future.result
    hung_futures = set()
    bounded_wait_observed = threading.Event()

    class ReadyReportExecutor:
        def __init__(self, **kwargs):
            self.delegate = original_executor_factory(**kwargs)

        def submit(self, function, *args, **kwargs):
            future = self.delegate.submit(function, *args, **kwargs)
            if function is _hang_forever:
                hung_futures.add(future)
                assert HUNG_SOURCE_ENTERED.wait(scaled_test_hang_guard_seconds())
            return future

        def shutdown(self, **kwargs):
            return self.delegate.shutdown(**kwargs)

    faulthandler.dump_traceback_later(scaled_test_hang_guard_seconds(), exit=True)

    def observe_report_future_result(future, timeout=None):
        if future in hung_futures:
            assert HUNG_SOURCE_ENTERED.is_set() and not future.done()
            assert timeout is not None and 0 <= timeout <= INJECTED_COLLECTOR_DEADLINE_S, timeout
            bounded_wait_observed.set()
            raise concurrent.futures.TimeoutError()
        return original_future_result(future)

    try:
        with patch.object(configuration, "new_package_exit_bounded_executor", side_effect=ReadyReportExecutor), \
             patch.object(concurrent.futures.Future, "result", observe_report_future_result):
            report._fetch_sources_concurrently(TEST_MONTH_START)
    except report._WatchdogFired as watchdog_error:
        assert HUNG_SOURCE_ENTERED.is_set() and bounded_wait_observed.is_set()
        assert hung_source_name in str(watchdog_error), str(watchdog_error)
        faulthandler.cancel_dump_traceback_later()
        print(f"{hung_source_name} collector deadline reported", flush=True)
        # The intentionally wedged executor thread remains alive after non-blocking shutdown, so bypass Python's
        # normal thread join at interpreter teardown. The collector-return assertion above is the behavior at issue.
        os._exit(EXPECTED_CHILD_RETURN_CODE)
    raise AssertionError(f"{hung_source_name} hang did not raise _WatchdogFired")


def _assert_hanging_scenarios_are_self_bounded():
    test_path = Path(__file__).resolve()
    parent_timeout_s = scaled_test_hang_guard_seconds()
    for hung_source_name in (OPENAI_SOURCE_NAME, ANTHROPIC_SOURCE_NAME):
        child_result = subprocess.run(
            [sys.executable, str(test_path), CHILD_MODE_ARGUMENT, hung_source_name],
            capture_output=True,
            text=True,
            timeout=parent_timeout_s,
            check=False,
        )
        assert child_result.returncode == EXPECTED_CHILD_RETURN_CODE, (
            hung_source_name,
            child_result.returncode,
            child_result.stdout,
            child_result.stderr,
        )


def _assert_healthy_contract_and_real_error_propagation():
    original_openai = report.openai_by_day
    original_anthropic = report.anth.cost_by_day
    original_gpu = report.gpu_by_day
    original_deadline_s = report.REPORT_SOURCE_FETCH_DEADLINE_S
    try:
        report.REPORT_SOURCE_FETCH_DEADLINE_S = INJECTED_COLLECTOR_DEADLINE_S
        worker_release = threading.Event()

        def delayed_healthy_openai(*args, **kwargs):
            worker_release.wait()
            return _healthy_openai(*args, **kwargs)

        report.openai_by_day = delayed_healthy_openai
        report.anth.cost_by_day = _healthy_anthropic
        report.gpu_by_day = _healthy_gpu
        expected_result = HEALTHY_OPENAI_RESULT + HEALTHY_ANTHROPIC_RESULT + HEALTHY_GPU_RESULT
        original_result = concurrent.futures.Future.result

        def result_after_worker_finishes(future, timeout=None):
            # Simulate delayed scheduling before exercising the collector's result handling.
            worker_release.set()
            try:
                original_result(future)
            except Exception:
                pass
            return original_result(future, timeout=timeout)

        with patch.object(concurrent.futures.Future, "result", result_after_worker_finishes):
            assert report._fetch_sources_concurrently(TEST_MONTH_START) == expected_result

            report.openai_by_day = _raise_real_pull_error
            try:
                report._fetch_sources_concurrently(TEST_MONTH_START)
            except ValueError as pull_error:
                assert str(pull_error) == REAL_PULL_ERROR_MESSAGE
            else:
                raise AssertionError("real provider exception was not propagated")
    finally:
        report.openai_by_day = original_openai
        report.anth.cost_by_day = original_anthropic
        report.gpu_by_day = original_gpu
        report.REPORT_SOURCE_FETCH_DEADLINE_S = original_deadline_s


if CHILD_MODE_ARGUMENT in sys.argv:
    _run_hanging_child(sys.argv[HANG_SOURCE_ARGUMENT_INDEX])
else:
    _assert_hanging_scenarios_are_self_bounded()
    _assert_healthy_contract_and_real_error_propagation()
    print("OK test_report_collector_deadline")
