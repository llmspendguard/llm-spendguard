"""Offline regressions for free-arm health, hedging, and fallback deadlines."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-bulk-free-arm-regression-")

from contextlib import ExitStack
import concurrent.futures
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard import adapters, dispatch, lane_bandit, lane_catalog, lane_economics, reliability, guard
from spendguard.manage.routing import lane_balance

FREE_FAN_ARMS = [("slow-lane", "slow-model"), ("fast-lane", "fast-model"), ("third-lane", "third-model")]
FREE_FAN_INTENT = "offline-free-fan-regression"
FREE_FAN_DEADLINE = 0.1
FREE_FAN_HEDGE_MS = 10
FREE_FAN_PRIMARY_SLOTS = 50
FREE_FAN_OTHER_SLOTS = 8


def free_fan_patches(stack, call, arms=FREE_FAN_ARMS, primary_started=None):
    current_time = [time.monotonic()]
    hedge_advanced = Event()

    def wait_for_free_fan_hedge(*args, **kwargs):
        if primary_started is not None and not hedge_advanced.is_set():
            assert primary_started.wait(scaled_test_hang_guard_seconds())
            current_time[0] += FREE_FAN_HEDGE_MS / 1000
            hedge_advanced.set()
        return concurrent.futures.wait(*args, **kwargs)

    fan_time = SimpleNamespace(monotonic=lambda: current_time[0])
    fan_futures = SimpleNamespace(ThreadPoolExecutor=concurrent.futures.ThreadPoolExecutor,
                                  FIRST_COMPLETED=concurrent.futures.FIRST_COMPLETED,
                                  wait=wait_for_free_fan_hedge)
    stack.enter_context(patch.object(lane_balance, "_fan_runtime_dependencies", return_value=(fan_time, fan_futures)))
    stack.enter_context(patch.object(lane_catalog, "arms", return_value=arms))
    stack.enter_context(patch.object(lane_catalog, "lane_provider", side_effect=lambda lane: lane))
    stack.enter_context(patch.object(lane_bandit, "arm_stats", return_value={}))
    stack.enter_context(patch.object(lane_bandit, "_arm_cooling", return_value=False))
    stack.enter_context(patch.object(lane_economics, "prompt_lane_reserved", return_value=False))
    stack.enter_context(patch.object(adapters, "_lane_cooling", return_value=False))
    stack.enter_context(patch.object(adapters, "call", side_effect=call))
    stack.enter_context(patch.object(dispatch, "lane_free", side_effect=lambda lane: FREE_FAN_PRIMARY_SLOTS if lane == arms[0][0] else FREE_FAN_OTHER_SLOTS))
    stack.enter_context(patch.object(dispatch, "acquire_or_none", return_value=0))
    stack.enter_context(patch.object(dispatch, "release"))


def test_free_fan_health_outweighs_free_slots():
    calls = []
    def call(model, prompt, **kwargs):
        calls.append(model)
        return {"text": "served", "cost": 0, "model": model}

    try:
        with ExitStack() as stack:
            free_fan_patches(stack, call)
            reliability.note_lane_down(FREE_FAN_ARMS[0][0], "broker startup failed")
            rows = lane_balance.bulk_delegate(["task"], FREE_FAN_INTENT, refuse_billed=True, hedge_ms=0)
        assert rows[0]["text"] == "served"
        assert calls and not calls[0].startswith(FREE_FAN_ARMS[0][0] + ":")
    finally:
        reliability.note_lane_ok(FREE_FAN_ARMS[0][0])


def test_free_fan_hedges_without_metered_fallback():
    release = Event()
    primary_done = Event()
    primary_started = Event()
    calls = []
    def call(model, prompt, **kwargs):
        calls.append((model, kwargs.get("no_metered_fallback")))
        if model.startswith(FREE_FAN_ARMS[0][0] + ":"):
            primary_started.set()
            assert release.wait(scaled_test_hang_guard_seconds())
            primary_done.set()
            return {"text": None, "error": "failed", "cost": 0, "model": model}
        return {"text": "served", "cost": 0, "model": model}

    try:
        before = len([row for row in guard.decisions_since() if row.get("intent") == FREE_FAN_INTENT])
        with ExitStack() as stack:
            free_fan_patches(stack, call, primary_started=primary_started)
            rows = lane_balance.bulk_delegate(["task"], FREE_FAN_INTENT, refuse_billed=True,
                                              hedge_ms=FREE_FAN_HEDGE_MS, deadline_s=FREE_FAN_DEADLINE)
        assert rows[0]["text"] == "served"
        assert not primary_done.is_set()
        assert len(calls) >= 2 and all(no_fallback for _, no_fallback in calls)
        assert rows[0].get("hedged")
        after = [row for row in guard.decisions_since() if row.get("intent") == FREE_FAN_INTENT]
        assert len(after) > before, "hedge was not recorded in decisions ledger"
    finally:
        release.set()
        assert primary_done.wait(scaled_test_hang_guard_seconds())


def test_free_fan_serial_ceiling_covers_all_arms():
    attempt_estimates = []

    def call(model, prompt, **kwargs):
        attempt_estimates.append(kwargs["timeout_s"])
        assert lane_balance._execution_accessors.bulk_fan_admission_context.get()[1]()
        return {"text": "served", "cost": 0, "model": model}

    clocks = []
    clock_type = lane_balance.FanAdmissionClock

    def capture_free_fan_clock(*args, **kwargs):
        clock = clock_type(*args, **kwargs)
        clocks.append(clock)
        return clock

    with ExitStack() as stack:
        free_fan_patches(stack, call)
        stack.enter_context(patch.object(lane_balance, "FanAdmissionClock", side_effect=capture_free_fan_clock))
        rows = lane_balance.bulk_delegate(["task"], FREE_FAN_INTENT, refuse_billed=True,
                                          hedge_ms=0, deadline_s=FREE_FAN_DEADLINE)
    assert rows[0]["text"] == "served", rows
    expected_estimate = len(FREE_FAN_ARMS) * FREE_FAN_DEADLINE
    assert clocks[0].execution_bound == expected_estimate
    task_clock = clocks[0].task_deadlines(0)
    assert task_clock.execution_deadline == task_clock.task_admitted_at + attempt_estimates[0] * (1 + task_clock.grace)



if __name__ == "__main__":
    test_free_fan_health_outweighs_free_slots()
    test_free_fan_hedges_without_metered_fallback()
    test_free_fan_serial_ceiling_covers_all_arms()
    print("OK test_bulk_fan_free_arm_regressions")
