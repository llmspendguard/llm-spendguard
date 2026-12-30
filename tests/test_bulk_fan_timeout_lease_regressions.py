"""Offline proofs for fan cutoff preservation and live queue ownership."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-bulk-cutoff-lease-")

import concurrent.futures
import json
import tempfile
from collections import Counter
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from spendguard.generate.execution import adapters
from spendguard.manage.routing import lane_balance
from spendguard.manage.token_operations import lane_queue
from spendguard.store import configuration

FAN_SIZE = 50
TEST_INTENT = "bulk-cutoff-lease-proof"
ATTEMPT_TIMEOUT_S = lane_queue.LEASE_S_DEFAULT * 2


def test_fan_cutoff_preserves_finished_once_and_cancels_unstarted():
    futures = []

    class CutoffExecutor:
        def __init__(self, max_workers):
            self.max_workers = max_workers

        def submit(self, _run, _task_runner, index, task, _fan_clock):
            future = concurrent.futures.Future()
            if index < FAN_SIZE - 1:
                future.set_result((index, {"text": task, "lane": "fake", "billed": False}))
            futures.append(future)
            return future

        def shutdown(self, wait=True, **kwargs):
            pass

    with tempfile.TemporaryDirectory() as directory:
        checkpoint = Path(directory) / "checkpoint"
        callbacks = []
        with (patch.object(lane_balance, "_bulk_arms", return_value=[("fake", "fake-model")]),
              # The fan pool comes from the one package pool factory, so the stand-in goes in there.
              patch.object(configuration, "new_package_exit_bounded_executor", CutoffExecutor),
              patch.object(lane_balance.FanAdmissionClock, "expired", return_value="dispatch_saturated"),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True})):
            signature = lane_balance.lane_bulk_work_signature(
                TEST_INTENT, effective_arms=[("fake", "fake-model")],
                eval_model=lane_balance.resolve_lane_gate_judge(None)[0])
            rows = lane_balance.bulk_delegate(
                [str(i) for i in range(FAN_SIZE)], TEST_INTENT, checkpoint=str(checkpoint),
                max_workers=FAN_SIZE, chunk_size=FAN_SIZE, gate_sig=signature,
                settled_result_callback=lambda index, row: callbacks.append(index))
        completed = [row for row in rows if row.get("text")]
        journal = [json.loads(line) for line in checkpoint.read_text().splitlines()]
        assert len(completed) == FAN_SIZE - 1
        assert len([entry for entry in journal if entry["r"].get("text")]) == FAN_SIZE - 1
        assert Counter(callbacks) == Counter(range(FAN_SIZE))
        assert futures[-1].cancelled()


def test_expired_admitted_fan_is_persisted_as_past_grace():
    class PendingExecutor:
        def __init__(self, max_workers):
            pass

        def submit(self, *args):
            return concurrent.futures.Future()

        def shutdown(self, wait=True, **kwargs):
            pass

    def expire_admitted(clock, index):
        clock.begin_worker_admission()
        clock.record_fan_admission(index)
        return "fan_coordinator_timeout"

    with tempfile.TemporaryDirectory() as directory:
        checkpoint = Path(directory) / "checkpoint"
        with (patch.object(lane_balance, "_bulk_arms", return_value=[("fake", "fake-model")]),
              patch.object(configuration, "new_package_exit_bounded_executor", PendingExecutor),
              patch.object(lane_balance.FanAdmissionClock, "expired", autospec=True, side_effect=expire_admitted),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True})):
            signature = lane_balance.lane_bulk_work_signature(
                TEST_INTENT, effective_arms=[("fake", "fake-model")],
                eval_model=lane_balance.resolve_lane_gate_judge(None)[0])
            rows = lane_balance.bulk_delegate([TEST_INTENT], TEST_INTENT, checkpoint=str(checkpoint),
                                              gate_sig=signature)
        saved = json.loads(checkpoint.read_text().strip())["r"]
        assert rows[0]["reason"] == "past_grace"
        assert rows[0]["outcome"] == "deadline_exceeded"
        assert saved["deadline_timing"] == "past_grace"
        assert "elapsed_observed_s" in saved and "elapsed_s" not in saved


def test_live_adapter_attempt_survives_queue_reclaim():
    clock = [lane_queue._utcnow()]
    before = lane_queue.queue_depth()
    reclaim = []

    def serve_after_default_lease(model, prompt, **kwargs):
        assert kwargs["timeout_s"] == ATTEMPT_TIMEOUT_S
        clock[0] += timedelta(seconds=lane_queue.LEASE_S_DEFAULT + 1)
        reclaim.append(lane_queue.reclaim_expired_leases())
        return {"text": prompt, "provider": "fake", "model": model, "cost": 0.0,
                "in_tok": 0, "out_tok": 0, "error": None, "executor": "api"}

    with (patch.object(lane_queue, "_utcnow", side_effect=lambda: clock[0]),
          patch.object(adapters, "_route_through_queue_enabled", return_value=True),
          patch.object(adapters, "_call_guarded", side_effect=serve_after_default_lease)):
        result = adapters.call("fake:model", TEST_INTENT, intent=TEST_INTENT, timeout_s=ATTEMPT_TIMEOUT_S)
    after = lane_queue.queue_depth()
    assert result["text"] == TEST_INTENT
    assert reclaim[0]["reclaimed_to_pending"] == 0
    assert after.get("done", 0) - before.get("done", 0) == 1
    assert after.get("pending", 0) == before.get("pending", 0)



if __name__ == "__main__":
    test_fan_cutoff_preserves_finished_once_and_cancels_unstarted()
    test_expired_admitted_fan_is_persisted_as_past_grace()
    test_live_adapter_attempt_survives_queue_reclaim()
