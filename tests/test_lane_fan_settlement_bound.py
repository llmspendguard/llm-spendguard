"""A stalled settlement callback cannot stall the bulk fan."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-fan-settlement-")

import threading
from unittest.mock import patch

from spendguard.manage.routing import lane_balance

CALLBACK_BOUND_S = 0.05
TEST_INTENT = "fan-settlement-bound"
SETTLEMENT_CAPACITY = 4


def test_late_settlement_exception_preserves_timeout():
    release = threading.Event()
    exited = threading.Event()
    row = {}

    def late_failing_settlement(index, result):
        release.wait()
        try:
            raise ValueError("late failure")
        finally:
            exited.set()

    try:
        lane_balance._settle_callback_with_bound(late_failing_settlement, 0, row, CALLBACK_BOUND_S)
        assert row["settlement_failure"] == "callback_timeout"
    finally:
        release.set()
    assert exited.wait(CALLBACK_BOUND_S * 10)
    # The executor removes the pending callback only after its exception boundary has run.
    executor = lane_balance._shared_settlement_callback_executor()
    with executor._condition:
        assert executor._condition.wait_for(lambda: not executor._pending, CALLBACK_BOUND_S * 10)
    assert row["settlement_failure"] == "callback_timeout"
    assert row["settlement_exception"] == "ValueError"


def test_stalled_settlement_callback_is_named_failure():
    release = threading.Event()
    entered = threading.Event()
    exited = threading.Event()

    def stalled_callback(index, row):
        entered.set()
        release.wait(CALLBACK_BOUND_S * 10)
        exited.set()

    def serve(model, prompt, **kwargs):
        return {"text": prompt, "provider": "fake", "model": model, "executor": "fake"}

    try:
        with (patch.object(lane_balance, "_bulk_arms", return_value=[("fake", "fake-model")]),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
              patch.object(lane_balance._execution_accessors, "resolve_call", side_effect=serve),
              patch.object(lane_balance, "_bulk_task_coordinator_bound_s", return_value=CALLBACK_BOUND_S)):
            signature = lane_balance.lane_bulk_work_signature(TEST_INTENT, effective_arms=[("fake", "fake-model")])
            rows = lane_balance.bulk_delegate(["task"], TEST_INTENT, gate_sig=signature,
                                              settled_result_callback=stalled_callback)
        assert entered.is_set()
        assert rows[0]["settlement_failure"] == "callback_timeout"
    finally:
        release.set()
        assert exited.wait(CALLBACK_BOUND_S * 10)


def test_raising_settlement_callback_does_not_drop_next_row():
    callbacks = []

    def raising_first_callback(index, row):
        callbacks.append(index)
        if len(callbacks) == 1:
            raise ValueError("settlement failed")

    def serve_settlement_row(model, prompt, **kwargs):
        return {"text": prompt, "provider": "fake", "model": model, "executor": "fake"}

    with (patch.object(lane_balance, "_bulk_arms", return_value=[("fake", "fake-model")]),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
          patch.object(lane_balance._execution_accessors, "resolve_call", side_effect=serve_settlement_row)):
        signature = lane_balance.lane_bulk_work_signature(TEST_INTENT, effective_arms=[("fake", "fake-model")])
        rows = lane_balance.bulk_delegate(["first", "second"], TEST_INTENT, gate_sig=signature,
                                          settled_result_callback=raising_first_callback)
    assert len(callbacks) == 2 and set(callbacks) == {0, 1}
    assert rows[callbacks[0]]["settlement_failure"] == "callback_exception: ValueError"
    assert "settlement_failure" not in rows[callbacks[1]]


def test_settlement_backlog_preserves_callbacks_and_reports_health():
    release = threading.Event()
    entered = []
    completed = threading.Event()

    def stalled_callback(index, row):
        entered.append(index)
        release.wait()
        if index == SETTLEMENT_CAPACITY:
            completed.set()

    try:
        for index in range(SETTLEMENT_CAPACITY):
            lane_balance._settle_callback_with_bound(stalled_callback, index, {}, CALLBACK_BOUND_S)
        assert len(entered) == SETTLEMENT_CAPACITY

        def serve(model, prompt, **kwargs):
            return {"text": prompt, "provider": "fake", "model": model, "executor": "fake"}

        with (patch.object(lane_balance, "_bulk_arms", return_value=[("fake", "fake-model")]),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
              patch.object(lane_balance._execution_accessors, "resolve_call", side_effect=serve),
              patch.object(lane_balance, "_bulk_task_coordinator_bound_s", return_value=CALLBACK_BOUND_S)):
            signature = lane_balance.lane_bulk_work_signature(TEST_INTENT, effective_arms=[("fake", "fake-model")])
            rows = lane_balance.bulk_delegate(["task"], TEST_INTENT, gate_sig=signature,
                                              settled_result_callback=lambda index, row: stalled_callback(SETTLEMENT_CAPACITY, row))
        assert rows[-1]["settlement_backlog"]["count"] == SETTLEMENT_CAPACITY + 1
        assert rows[-1]["settlement_backlog"]["oldest_age_s"] >= 0
        from spendguard.manage.routing import tier_config
        with patch.object(lane_balance, "idle_lanes", return_value=[]):
            health = tier_config.tier_config_report()
        assert health["settlement_backlog"]["count"] == SETTLEMENT_CAPACITY + 1
        from spendguard.interface import mcp_server
        with patch.object(mcp_server, "_health_operation_until_deadline", return_value={}):
            mcp_health = mcp_server.capability_health_operation({})
        assert mcp_health["settlement_backlog"]["count"] == SETTLEMENT_CAPACITY + 1
        assert mcp_health["settlement_backlog"]["oldest_age_s"] >= 0
    finally:
        release.set()
    assert completed.wait(CALLBACK_BOUND_S * 10)
    assert set(entered[:SETTLEMENT_CAPACITY]) == set(range(SETTLEMENT_CAPACITY))
    assert entered[-1] == SETTLEMENT_CAPACITY



def test_settlement_waiting_callbacks_start_fifo():
    executor = lane_balance._SettlementCallbackExecutor()
    releases = [threading.Event() for _ in range(SETTLEMENT_CAPACITY)]
    started = [threading.Event() for _ in releases]
    queued_started = [threading.Event(), threading.Event()]
    queued_release = threading.Event()
    order = []

    def occupy(index):
        started[index].set()
        releases[index].wait()

    def queued(index):
        order.append(index)
        queued_started[index].set()
        if index == 0:
            queued_release.wait()

    try:
        for index in range(SETTLEMENT_CAPACITY):
            executor.submit_settlement(lambda index=index: occupy(index))
        assert all(event.wait(CALLBACK_BOUND_S * 10) for event in started)
        for index in range(len(queued_started)):
            executor.submit_settlement(lambda index=index: queued(index))
        releases[0].set()
        assert queued_started[0].wait(CALLBACK_BOUND_S * 10)
        assert not queued_started[1].is_set()
        queued_release.set()
        assert queued_started[1].wait(CALLBACK_BOUND_S * 10)
        assert order == list(range(len(queued_started)))
    finally:
        queued_release.set()
        for event in releases:
            event.set()



def test_mcp_health_reports_settlement_backlog():
    from spendguard.interface import mcp_server
    from spendguard.manage import routing

    snapshot = {"count": SETTLEMENT_CAPACITY, "oldest_age_s": CALLBACK_BOUND_S}
    with (patch.object(routing, "settlement_backlog_health", return_value=snapshot, create=True),
          patch.object(mcp_server, "_health_operation_until_deadline", return_value={})):
        health = mcp_server.capability_health_operation({})
    assert health["settlement_backlog"] == snapshot


def test_zero_deadline_refuses_unpinned_and_pinned_work():
    observed = []

    def serve(model, prompt, **kwargs):
        observed.append(kwargs["timeout_s"])
        return {"text": prompt, "provider": "fake", "model": model, "executor": "fake"}

    with (patch.object(lane_balance, "_bulk_arms", return_value=[("fake", "fake-model")]),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
          patch.object(lane_balance._execution_accessors, "resolve_call", side_effect=serve)):
        signature = lane_balance.lane_bulk_work_signature(TEST_INTENT, effective_arms=[("fake", "fake-model")])
        unpinned = lane_balance.bulk_delegate(["task"], TEST_INTENT, deadline_s=0, gate_sig=signature)
        pinned = lane_balance.bulk_delegate(["task"], TEST_INTENT, deadline_s=0,
                                            model_for=lambda task: "fake:fake-model", force=True)
    assert observed == []
    assert unpinned[0]["reason"] == "dispatch_saturated"
    assert pinned[0]["reason"] == "dispatch_saturated"


if __name__ == "__main__":
    test_late_settlement_exception_preserves_timeout()
    test_stalled_settlement_callback_is_named_failure()
    test_raising_settlement_callback_does_not_drop_next_row()
    test_settlement_backlog_preserves_callbacks_and_reports_health()
    test_settlement_waiting_callbacks_start_fifo()
    test_mcp_health_reports_settlement_backlog()
    test_zero_deadline_refuses_unpinned_and_pinned_work()
