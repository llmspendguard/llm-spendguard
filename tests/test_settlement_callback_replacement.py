"""Settlement callback deadlines preserve progress and cap abandoned threads."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-settlement-replacement-")

import threading
import time
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.manage.routing import lane_balance

CALLBACK_DEADLINE_S = 0.05
ABANDONED_CAP = 2


def test_settlement_replacement_after_all_workers_stall():
    release = threading.Event()
    later_started = threading.Event()
    executor = lane_balance._SettlementCallbackExecutor()

    def stalled_settlement(index, row):
        release.wait()

    try:
        with patch.object(lane_balance, "_shared_settlement_callback_executor", return_value=executor):
            for index in range(lane_balance.SETTLEMENT_CALLBACK_WORKERS):
                row = {}
                lane_balance._settle_callback_with_bound(stalled_settlement, index, row, CALLBACK_DEADLINE_S)
                assert row["settlement_failure"] == "callback_timeout"
            with executor._condition:
                assert executor._condition.wait_for(
                    lambda: executor.settlement_backlog()["abandoned"] >= lane_balance.SETTLEMENT_CALLBACK_WORKERS,
                    scaled_test_hang_guard_seconds())
            replacement_row = {}
            lane_balance._settle_callback_with_bound(
                lambda index, row: later_started.set(), 0, replacement_row,
                scaled_test_hang_guard_seconds())
            assert later_started.wait(scaled_test_hang_guard_seconds())
            assert "settlement_failure" not in replacement_row, replacement_row
    finally:
        release.set()


def test_settlement_replacement_stops_at_abandoned_cap():
    release = threading.Event()
    started = [threading.Event() for _ in range(ABANDONED_CAP)]
    later_started = threading.Event()
    with patch.object(lane_balance, "SETTLEMENT_CALLBACK_WORKERS", 1), \
         patch.object(lane_balance.config, "_cfg_get", return_value=ABANDONED_CAP):
        executor = lane_balance._SettlementCallbackExecutor()
    try:
        for event in started:
            executor.submit_settlement(lambda event=event: (event.set(), release.wait()), CALLBACK_DEADLINE_S)
            assert event.wait(scaled_test_hang_guard_seconds())
        cap_wait_observed = threading.Event()
        original_wait = executor._condition.wait

        def observe_cap_wait(*args, **kwargs):
            if (threading.current_thread() in executor._workers
                    and executor._tasks and len(executor._abandoned) >= ABANDONED_CAP):
                cap_wait_observed.set()
            return original_wait(*args, **kwargs)

        with patch.object(executor._condition, "wait", side_effect=observe_cap_wait):
            executor.submit_settlement(later_started.set, CALLBACK_DEADLINE_S)
            with executor._condition:
                assert executor._condition.wait_for(lambda: executor.settlement_backlog()["abandoned"] == ABANDONED_CAP,
                                                    scaled_test_hang_guard_seconds())
            assert cap_wait_observed.wait(scaled_test_hang_guard_seconds())
        health = executor.settlement_backlog()
        assert health["callback_timeout_count"] == ABANDONED_CAP
        assert health["status"] == "RED"
        assert health["reason"] == "settlement_callback_abandoned_cap"
        assert not later_started.is_set()
    finally:
        release.set()
    assert later_started.wait(scaled_test_hang_guard_seconds())


def test_settlement_active_callbacks_do_not_consume_abandoned_cap():
    release = threading.Event()
    stalled = threading.Event()
    active = threading.Event()
    later = threading.Event()
    with patch.object(lane_balance, "SETTLEMENT_CALLBACK_WORKERS", ABANDONED_CAP), \
         patch.object(lane_balance.config, "_cfg_get", return_value=ABANDONED_CAP):
        executor = lane_balance._SettlementCallbackExecutor()
    try:
        executor.submit_settlement(lambda: (stalled.set(), release.wait()), CALLBACK_DEADLINE_S)
        assert stalled.wait(scaled_test_hang_guard_seconds())
        with executor._condition:
            assert executor._condition.wait_for(lambda: executor.settlement_backlog()["abandoned"] == 1,
                                                scaled_test_hang_guard_seconds())
        executor.submit_settlement(lambda: (active.set(), release.wait()))
        assert active.wait(scaled_test_hang_guard_seconds())
        executor.submit_settlement(later.set)
        assert later.wait(scaled_test_hang_guard_seconds())
    finally:
        release.set()


def test_settlement_queued_deadline_is_not_restarted():
    release_first = threading.Event()
    release_queued = threading.Event()
    first_started = threading.Event()
    queued_started = threading.Event()
    with patch.object(lane_balance, "SETTLEMENT_CALLBACK_WORKERS", 1), \
         patch.object(lane_balance.config, "_cfg_get", return_value=1):
        executor = lane_balance._SettlementCallbackExecutor()
    original_event_wait = threading.Event.wait
    settlement_worker_waits = []

    def observe_settlement_worker_wait(event, timeout=None):
        if threading.current_thread() in executor._workers:
            settlement_worker_waits.append(timeout)
        return original_event_wait(event, timeout)

    try:
        with patch.object(threading.Event, "wait", observe_settlement_worker_wait):
            executor.submit_settlement(lambda: (first_started.set(), release_first.wait()), CALLBACK_DEADLINE_S)
            assert first_started.wait(scaled_test_hang_guard_seconds())
            with executor._condition:
                assert executor._condition.wait_for(lambda: executor.settlement_backlog()["abandoned"] == 1,
                                                    scaled_test_hang_guard_seconds())
            executor.submit_settlement(lambda: (queued_started.set(), release_queued.wait()), CALLBACK_DEADLINE_S)
            with executor._condition:
                assert len(executor._tasks) == 1
                queued_deadline = executor._tasks[0][2]
            queued_expiry_signal = threading.Event()
            assert not queued_expiry_signal.wait(max(0.0, queued_deadline - time.monotonic()))
            assert time.monotonic() >= queued_deadline
            assert not queued_started.is_set()
            release_first.set()
            assert queued_started.wait(scaled_test_hang_guard_seconds())
            with executor._condition:
                assert executor._condition.wait_for(lambda: executor.settlement_backlog()["callback_timeout_count"] == 2,
                                                    scaled_test_hang_guard_seconds())
            assert settlement_worker_waits[-1] == 0.0, settlement_worker_waits
    finally:
        release_first.set()
        release_queued.set()


if __name__ == "__main__":
    test_settlement_replacement_after_all_workers_stall()
    test_settlement_replacement_stops_at_abandoned_cap()
    test_settlement_active_callbacks_do_not_consume_abandoned_cap()
    test_settlement_queued_deadline_is_not_restarted()
