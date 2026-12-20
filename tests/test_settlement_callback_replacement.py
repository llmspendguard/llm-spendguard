"""Settlement callback deadlines preserve progress and cap abandoned threads."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-settlement-replacement-")

import threading
from unittest.mock import patch

from spendguard.manage.routing import lane_balance

CALLBACK_DEADLINE_S = 0.05
WAIT_BOUND_S = 2.0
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
            lane_balance._settle_callback_with_bound(lambda index, row: later_started.set(), 0, {}, WAIT_BOUND_S)
            assert later_started.is_set()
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
            assert event.wait(WAIT_BOUND_S)
        executor.submit_settlement(later_started.set, CALLBACK_DEADLINE_S)
        with executor._condition:
            assert executor._condition.wait_for(lambda: executor.settlement_backlog()["abandoned"] == ABANDONED_CAP,
                                                WAIT_BOUND_S)
        health = executor.settlement_backlog()
        assert health["callback_timeout_count"] == ABANDONED_CAP
        assert health["status"] == "RED"
        assert health["reason"] == "settlement_callback_abandoned_cap"
        assert not later_started.wait(CALLBACK_DEADLINE_S)
    finally:
        release.set()
    assert later_started.wait(WAIT_BOUND_S)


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
        assert stalled.wait(WAIT_BOUND_S)
        with executor._condition:
            assert executor._condition.wait_for(lambda: executor.settlement_backlog()["abandoned"] == 1,
                                                WAIT_BOUND_S)
        executor.submit_settlement(lambda: (active.set(), release.wait()), WAIT_BOUND_S)
        assert active.wait(WAIT_BOUND_S)
        executor.submit_settlement(later.set, WAIT_BOUND_S)
        assert later.wait(WAIT_BOUND_S)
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
    try:
        executor.submit_settlement(lambda: (first_started.set(), release_first.wait()), CALLBACK_DEADLINE_S)
        assert first_started.wait(WAIT_BOUND_S)
        with executor._condition:
            assert executor._condition.wait_for(lambda: executor.settlement_backlog()["abandoned"] == 1,
                                                WAIT_BOUND_S)
        executor.submit_settlement(lambda: (queued_started.set(), release_queued.wait()), CALLBACK_DEADLINE_S)
        assert not queued_started.wait(CALLBACK_DEADLINE_S * 2)
        release_first.set()
        assert queued_started.wait(WAIT_BOUND_S)
        with executor._condition:
            assert executor._condition.wait_for(lambda: executor.settlement_backlog()["callback_timeout_count"] == 2,
                                                CALLBACK_DEADLINE_S)
    finally:
        release_first.set()
        release_queued.set()


if __name__ == "__main__":
    test_settlement_replacement_after_all_workers_stall()
    test_settlement_replacement_stops_at_abandoned_cap()
    test_settlement_active_callbacks_do_not_consume_abandoned_cap()
    test_settlement_queued_deadline_is_not_restarted()
