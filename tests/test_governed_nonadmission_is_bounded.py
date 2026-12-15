"""Offline bounded repro: governed non-admission returns a typed deadline result without dispatching."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-governed-nonadmission-is-bounded-")
import os
import sys
import threading
import tempfile
import time
from unittest.mock import MagicMock, Mock, patch

os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp(prefix="sg-governed-bound-"))
os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
os.environ["SPENDGUARD_NO_AUTOINSTALL"] = "1"
os.environ["OPENAI_API_KEY"] = "test-key-not-real"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard import adapters, dispatch

GOVERNED_NONADMISSION_DEADLINE_SECONDS = 0.05
GOVERNED_HARNESS_WATCHDOG_SECONDS = 10.0
GOVERNED_CLOCK_OVERRUN_SECONDS = 0.01

failures = []


def assert_governed_bound(label, condition):
    print(f"  [{'OK' if condition else 'FAIL'}] {label}")
    if not condition:
        failures.append(label)


original_guarded = adapters._call_guarded
dispatched = []
try:
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0.0
    admission_budgets = []
    waits_after_deadline = []
    bucket = dispatch._Bucket("offline", limit=1, rpm=0, max_waiters=1)
    condition, queue = bucket._bounded_fifo
    condition_proxy = MagicMock(wraps=condition)
    condition_proxy.__enter__ = Mock(side_effect=condition.__enter__)
    condition_proxy.__exit__ = Mock(side_effect=condition.__exit__)
    bucket._bounded_fifo = (condition_proxy, queue)
    bucket._sem = Mock()
    bucket._sem.acquire.return_value = False

    def exhaust_governed_wait(timeout):
        if clock.monotonic() >= GOVERNED_NONADMISSION_DEADLINE_SECONDS:
            waits_after_deadline.append(timeout)
        admission_budgets.append(timeout)
        clock.monotonic.return_value = GOVERNED_NONADMISSION_DEADLINE_SECONDS + GOVERNED_CLOCK_OVERRUN_SECONDS

    condition_proxy.wait.side_effect = exhaust_governed_wait
    adapters._call_guarded = lambda *args, **kwargs: dispatched.append(True)
    outcome = []

    def invoke_governed_with_watchdog():
        try:
            adapters._resolve_guard.on = True
            outcome.append(adapters.call("openai:test-model", "offline", intent="governed-bound", governed=True,
                                         timeout_s=GOVERNED_NONADMISSION_DEADLINE_SECONDS))
        except BaseException as exc:
            outcome.append(exc)

    with (patch.object(dispatch, "time", clock), patch.object(adapters, "time", clock),
          patch.object(dispatch, "_off", return_value=False),
          patch.object(dispatch, "_cooldown_left", return_value=0),
          patch.object(dispatch._GOV, "_key_and_limit", return_value=("offline", 1, 0, False)),
          patch.object(dispatch._GOV, "_bucket", return_value=bucket)):
        worker = threading.Thread(target=invoke_governed_with_watchdog, daemon=True)
        worker.start()
        worker.join(GOVERNED_HARNESS_WATCHDOG_SECONDS)
        assert_governed_bound("GOVERNED_HARNESS_WATCHDOG_SECONDS did not expire", not worker.is_alive())
    if outcome and not isinstance(outcome[0], BaseException):
        result = outcome[0]
        assert_governed_bound("result is the documented typed deadline dictionary",
                              result.get("text") is None and "deadline_exceeded (governed)" in result.get("error", ""))
    else:
        assert_governed_bound(f"governed call returned without exception: {outcome!r}", False)
    assert_governed_bound("provider dispatch never runs after refusal", not dispatched)
    assert_governed_bound("product requested a positive bounded wait", bool(admission_budgets)
                          and all(0 < budget <= GOVERNED_NONADMISSION_DEADLINE_SECONDS for budget in admission_budgets))
    assert_governed_bound("total requested wait stays within the declared bound",
                          sum(admission_budgets) <= GOVERNED_NONADMISSION_DEADLINE_SECONDS)
    assert_governed_bound("product made no wait request after the controlled deadline", not waits_after_deadline)
    assert_governed_bound("controlled clock passed the deadline", clock.monotonic() > GOVERNED_NONADMISSION_DEADLINE_SECONDS)
finally:
    adapters._call_guarded = original_guarded

print(f"\n{'OK' if not failures else 'FAIL'} test_governed_nonadmission_is_bounded: {len(failures)} failure(s)")
sys.exit(1 if failures else 0)
