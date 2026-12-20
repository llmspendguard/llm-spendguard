"""A stalled settlement callback cannot stall the bulk fan."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-fan-settlement-")

import threading
from unittest.mock import patch

from spendguard.manage.routing import lane_balance

CALLBACK_BOUND_S = 0.05
TEST_INTENT = "fan-settlement-bound"
SETTLEMENT_CAPACITY = 4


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


def test_settlement_capacity_rejects_excess_hung_callbacks():
    release = threading.Event()
    entered = []

    def stalled_callback(index, row):
        entered.append(index)
        release.wait()

    try:
        rows = [{} for _ in range(SETTLEMENT_CAPACITY + 1)]
        for index, row in enumerate(rows):
            lane_balance._settle_callback_with_bound(stalled_callback, index, row, CALLBACK_BOUND_S)
        assert len(entered) == SETTLEMENT_CAPACITY
        assert rows[-1]["settlement_failure"] == "callback_capacity_exhausted"
    finally:
        release.set()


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
    test_stalled_settlement_callback_is_named_failure()
    test_settlement_capacity_rejects_excess_hung_callbacks()
    test_zero_deadline_refuses_unpinned_and_pinned_work()
