"""Clock steps must not distort vendor-call deadlines or elapsed measurements."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-vendor-call-deadline-uses-monotonic-clock-")

import time
from types import SimpleNamespace
import threading
from unittest.mock import patch

from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.generate.execution import execution_accessors, vendor_call
from spendguard.generate.execution.execution_accessors import DEADLINE_EXCEEDED, TRANSPORT_ERROR

_DEADLINE_SECONDS = 2.0
_CLOCK_STEP_MULTIPLIER = 10
_CLOCK_STEP_SECONDS = _DEADLINE_SECONDS * _CLOCK_STEP_MULTIPLIER
_ATTEMPT_COUNT = 3
_FIRST_ATTEMPT = 1
_NO_BACKOFF_SECONDS = 0.0
_VENDOR = "offline"
_MODEL = "clock-test"
_PROMPT = "clock test"
_FAILURE = {"text": None, "error": "connection failed", "error_type": "APIConnectionError"}


def _clock_test_proxy(*, wall_clock, monotonic_clock):
    return SimpleNamespace(time=wall_clock, monotonic=monotonic_clock, sleep=time.sleep)


def test_vendor_wall_step_preserves_retry_deadline(monkeypatch):
    attempts = []
    wall_start = time.time()

    def wall_step_adapter_failure(*args, **kwargs):
        attempts.append(True)
        return dict(_FAILURE)

    monkeypatch.setattr(execution_accessors, "resolve_call", wall_step_adapter_failure)
    monkeypatch.setattr(vendor_call, "time", _clock_test_proxy(
        wall_clock=lambda: wall_start + (_CLOCK_STEP_SECONDS if attempts else _NO_BACKOFF_SECONDS),
        monotonic_clock=lambda: wall_start))
    result = vendor_call.call(_VENDOR, _MODEL, _PROMPT, deadline_s=_DEADLINE_SECONDS,
                              attempts=_ATTEMPT_COUNT, backoff_s=_NO_BACKOFF_SECONDS)
    assert result.kind == TRANSPORT_ERROR
    assert len(attempts) == _ATTEMPT_COUNT
    assert result.latency == _NO_BACKOFF_SECONDS


def test_vendor_monotonic_step_enforces_retry_deadline(monkeypatch):
    attempts = []
    monotonic_start = time.monotonic()

    def monotonic_step_adapter_failure(*args, **kwargs):
        attempts.append(True)
        return dict(_FAILURE)

    monkeypatch.setattr(execution_accessors, "resolve_call", monotonic_step_adapter_failure)
    monkeypatch.setattr(vendor_call, "time", _clock_test_proxy(
        wall_clock=time.time,
        monotonic_clock=lambda: monotonic_start + (_CLOCK_STEP_SECONDS if attempts else _NO_BACKOFF_SECONDS)))
    result = vendor_call.call(_VENDOR, _MODEL, _PROMPT, deadline_s=_DEADLINE_SECONDS,
                              attempts=_ATTEMPT_COUNT, backoff_s=_NO_BACKOFF_SECONDS)
    assert result.kind == DEADLINE_EXCEEDED
    assert len(attempts) == _FIRST_ATTEMPT
    assert result.attempts == _FIRST_ATTEMPT


def test_vendor_fanout_wall_step_preserves_waited_for(monkeypatch):
    wall_reads = []
    wall_start = time.time()
    worker_completed = threading.Event()

    def stepped_wall_clock():
        wall_reads.append(True)
        return wall_start + (_CLOCK_STEP_SECONDS if len(wall_reads) > _FIRST_ATTEMPT else _NO_BACKOFF_SECONDS)

    monkeypatch.setattr(vendor_call, "time", _clock_test_proxy(
        wall_clock=stepped_wall_clock, monotonic_clock=lambda: wall_start))

    def completed_vendor_call(*args, **kwargs):
        worker_completed.set()
        return vendor_call.Result(TRANSPORT_ERROR, _VENDOR, _MODEL, error=_FAILURE["error"])

    original_as_completed = vendor_call.cf.as_completed

    def collect_after_worker_completion(futures, timeout=None):
        assert worker_completed.wait(scaled_test_hang_guard_seconds())
        return original_as_completed(futures, timeout=timeout)

    monkeypatch.setattr(vendor_call, "call", completed_vendor_call)
    with patch.object(vendor_call.cf, "as_completed", side_effect=collect_after_worker_completion):
        result = vendor_call.first_ok([(_VENDOR, _MODEL)], _PROMPT, deadline_s=_DEADLINE_SECONDS)
    assert result["waited_for"] == _NO_BACKOFF_SECONDS


if __name__ == "__main__":
    import sys
    from pytest import MonkeyPatch

    clock_cases = (test_vendor_wall_step_preserves_retry_deadline,
                   test_vendor_monotonic_step_enforces_retry_deadline,
                   test_vendor_fanout_wall_step_preserves_waited_for)
    for clock_case in clock_cases:
        if len(sys.argv) > 1 and clock_case.__name__ not in sys.argv[1:]:
            continue
        with MonkeyPatch.context() as clock_patch:
            clock_case(clock_patch)
        print(f"PASS {clock_case.__name__}")
