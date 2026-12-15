"""A timed-out storm poll cannot acknowledge a result completed after its final read."""
import os

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-storm-timeout-ack-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")

from _queue_gated_fixture import install_queue_fixture_gates  # noqa: E402
from spendguard.manage.token_operations import lane_queue, lane_queue_collection  # noqa: E402

install_queue_fixture_gates(lane_queue)


def prove_storm_models_do_not_share_inflight_work():
    offloads = []
    def submit_batch(intent, rows, model):
        offloads.append((model, rows[0]["id"]))
        return {"batch_id": model}
    for model in ("model-a", "model-b"):
        lane_queue_collection.run_coalesced_storm_batch(
            lane_queue, [("request", "task")], "storm-model-isolation", model, 0, 0,
            submit_batch, lambda unused: None)
    assert len(offloads) == 2 and offloads[0][1] != offloads[1][1], offloads


def prove_storm_timeout_keeps_late_result():
    original_poll = lane_queue_collection.poll_coalesced_storm_rows
    row_ids = []

    def finish_after_storm_poll(queue, pending, resolved, model, poll_interval, max_poll, poll_batch):
        original_poll(queue, pending, resolved, model, poll_interval, max_poll, poll_batch)
        row_ids.extend(pending)
        for row_id in pending:
            assert queue.settle(row_id, {"text": "late result", "lane": "offline"})

    def submit_batch(intent, rows, model):
        return {"batch_id": "offline batch"}

    def poll_batch(model):
        return None
    lane_queue_collection.poll_coalesced_storm_rows = finish_after_storm_poll
    try:
        results = lane_queue_collection.run_coalesced_storm_batch(
            lane_queue, [("request", "task")], "storm-timeout-race", "offline", 0, 0, submit_batch, poll_batch)
    finally:
        lane_queue_collection.poll_coalesced_storm_rows = original_poll
    assert results["request"]["served_via"] == "batch_pending"
    assert len(row_ids) == 1
    assert lane_queue.row_results(row_ids)[row_ids[0]]["result"]["text"] == "late result"
    with lane_queue._queue_op() as connection:
        assert not connection.execute("SELECT id FROM lane_queue_outcome WHERE id=?", (row_ids[0],)).fetchone()
    print("OK storm timeout leaves late result unacknowledged")


if __name__ == "__main__":
    prove_storm_models_do_not_share_inflight_work()
    prove_storm_timeout_keeps_late_result()
