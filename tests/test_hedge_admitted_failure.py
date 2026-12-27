"""An admitted hedge peer's failure wins over another peer's admission refusal."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-hedge-admitted-")

import concurrent.futures
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.manage.routing.lane_fan_coordination import FanAdmissionClock, run_hedged_lane_attempt

HEDGE_DELAY_MS = 1
TEST_BOUND_S = 10
ARMS = [("first-lane", "first-model"), ("second-lane", "second-model")]


def _exercise_hedge_pre_admission_failure(pre_admission_reason):
    clock_instant = [time.monotonic()]
    clock = SimpleNamespace(monotonic=lambda: clock_instant[0])
    admission = FanAdmissionClock([0], admission_bound=TEST_BOUND_S,
                                  execution_bound=TEST_BOUND_S, monotonic=clock.monotonic)
    primary_admitted = threading.Event()
    primary_release = threading.Event()
    refusal_returned = threading.Event()
    original_wait = concurrent.futures.wait

    def attempt(index, task, lane, model, no_fallback, *, _leg_admission=None):
        if lane == ARMS[0][0]:
            assert admission.record_fan_admission(index)
            if _leg_admission is not None:
                _leg_admission.set()
            primary_admitted.set()
            assert primary_release.wait(scaled_test_hang_guard_seconds())
            return index, {"text": None, "reason": "lane_error", "error": "provider failed"}
        assert primary_admitted.wait(scaled_test_hang_guard_seconds())
        refusal_returned.set()
        return index, {"text": None, "reason": pre_admission_reason}

    def ordered_wait(pending, **kwargs):
        if len(pending) == len(ARMS):
            assert refusal_returned.wait(scaled_test_hang_guard_seconds())
            primary_release.set()
        done = original_wait(pending, **kwargs)
        if len(pending) < len(ARMS):
            clock_instant[0] += HEDGE_DELAY_MS / 1000
        return done

    futures = SimpleNamespace(ThreadPoolExecutor=concurrent.futures.ThreadPoolExecutor,
                              FIRST_COMPLETED=concurrent.futures.FIRST_COMPLETED, wait=ordered_wait)
    execution = SimpleNamespace(resolve__lane_cooling=lambda lane: False)
    dispatch = SimpleNamespace(lane_free=lambda lane: 1)
    reference = SimpleNamespace(resolve_lane_provider=lambda lane: lane)
    try:
        with patch("spendguard.analyze.measurement.record_decision"):
            _, row = run_hedged_lane_attempt(
                0, "task", *ARMS[0], arms=ARMS, hedge_ms=HEDGE_DELAY_MS, intent="hedge-test",
                refuse_billed=True, attempt_on_lane=attempt, lane_deadline=lambda *args: TEST_BOUND_S,
            execution=execution, dispatch=dispatch,
                reference_data=reference, futures=futures, clock=clock, admission_bound=TEST_BOUND_S,
                task_deadlines=admission.task_deadlines(0))
    finally:
        primary_release.set()
    assert row["reason"] == "lane_error", row
    assert row["error"] == "provider failed", row


def test_hedge_refusal_does_not_mask_admitted_failure():
    _exercise_hedge_pre_admission_failure("dispatch_saturated")


def test_hedge_dispatch_error_does_not_mask_admitted_failure():
    _exercise_hedge_pre_admission_failure("dispatch")


if __name__ == "__main__":
    test_hedge_refusal_does_not_mask_admitted_failure()
    test_hedge_dispatch_error_does_not_mask_admitted_failure()
    print("OK test_hedge_admitted_failure")
