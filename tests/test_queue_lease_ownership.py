"""A reclaimed queue lease must reject every write by its former worker."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-queue-lease-")
from contextlib import redirect_stderr
import datetime
from io import StringIO
from unittest.mock import patch

from spendguard import lane_queue

OWNERSHIP_TEST_INTENT = "lease-ownership-proof"
OWNERSHIP_TEST_TASK = "lease-ownership-task"
OWNERSHIP_TEST_SIGNATURE = "lease-ownership-signature"      # queued work is always signed
OWNERSHIP_EXPIRED_SECONDS = -10
OWNERSHIP_CURRENT_SECONDS = 60
OWNERSHIP_OLD_DAYS = 30
OWNERSHIP_BATCH = "ownership-batch"


def make_reclaimed_queue_lease():
    with patch.object(lane_queue, "_require_queue_gate"):
        row_id = lane_queue.enqueue_many(OWNERSHIP_TEST_INTENT, [OWNERSHIP_TEST_TASK],
                                         gate_sig=OWNERSHIP_TEST_SIGNATURE, dedup=False)[0]
    stale = lane_queue.lease(1, worker="former", lease_s=OWNERSHIP_EXPIRED_SECONDS, row_ids=[row_id])[0]
    current = lane_queue.lease(1, worker="current", lease_s=OWNERSHIP_CURRENT_SECONDS, row_ids=[row_id])[0]
    return stale, current


def test_reclaimed_queue_lease_rejects_stale_block():
    stale, current = make_reclaimed_queue_lease()
    log = StringIO()
    with redirect_stderr(log):
        assert lane_queue._record_blocked_queue_rows([stale]) == 0
    assert "lost lease" in log.getvalue()
    assert lane_queue.row_results([current["id"]])[current["id"]]["state"] == "leased"


def assert_reclaimed_lease_rejects_result(result):
    stale, current = make_reclaimed_queue_lease()
    log = StringIO()
    with redirect_stderr(log):
        assert not lane_queue.settle(stale["id"], result, worker=stale["worker"], lease_until=stale["lease_until"])
    assert "lost lease" in log.getvalue()
    assert lane_queue.row_results([current["id"]])[current["id"]]["state"] == "leased"


def test_reclaimed_queue_lease_rejects_stale_done():
    assert_reclaimed_lease_rejects_result({"text": "late"})


def test_reclaimed_queue_lease_rejects_stale_failed():
    assert_reclaimed_lease_rejects_result({"error": "late", "outcome": "payload_rejected"})


def test_reclaimed_queue_lease_rejects_stale_batch_mark():
    stale, current = make_reclaimed_queue_lease()
    log = StringIO()
    with redirect_stderr(log):
        assert lane_queue.mark_batched([stale["id"]], "late-batch", lease_rows=[stale]) == 0
    assert "lost lease" in log.getvalue()
    assert lane_queue.row_results([current["id"]])[current["id"]]["state"] == "leased"


def test_same_worker_reacquisition_has_distinct_ownership():
    with patch.object(lane_queue, "_require_queue_gate"):
        row_id = lane_queue.enqueue_many(OWNERSHIP_TEST_INTENT, [OWNERSHIP_TEST_TASK],
                                         gate_sig=OWNERSHIP_TEST_SIGNATURE, dedup=False)[0]
    now = lane_queue._utcnow()
    with patch.object(lane_queue, "_utcnow", return_value=now):
        stale = lane_queue.lease(1, worker=OWNERSHIP_TEST_INTENT, lease_s=OWNERSHIP_EXPIRED_SECONDS, row_ids=[row_id])[0]
        current = lane_queue.lease(1, worker=OWNERSHIP_TEST_INTENT, lease_s=OWNERSHIP_EXPIRED_SECONDS, row_ids=[row_id])[0]
    assert stale["lease_until"] == current["lease_until"]
    assert stale["worker"] != current["worker"]
    with redirect_stderr(StringIO()):
        assert not lane_queue.settle(stale["id"], {"text": "late"},
                                     worker=stale["worker"], lease_until=stale["lease_until"])
    assert lane_queue.row_results([current["id"]])[current["id"]]["state"] == "leased"


def test_submitting_owner_cannot_be_blocked_and_expired_by_stale_drain():
    from spendguard import batch_tracker, submit
    from spendguard.generate.execution import execution_accessors

    stale, current = make_reclaimed_queue_lease()
    old = lane_queue._iso(lane_queue._utcnow() - datetime.timedelta(days=OWNERSHIP_OLD_DAYS))
    with lane_queue._queue_op() as connection:
        connection.execute("UPDATE lane_queue SET updated_ts=? WHERE id=?", (old, current["id"]))

    def submit_during_stale_block(tasks, *_args, **_kwargs):
        with redirect_stderr(StringIO()):
            blocked = lane_queue._record_blocked_queue_rows([stale])
        future = lane_queue._utcnow() + datetime.timedelta(days=OWNERSHIP_OLD_DAYS)
        with patch.object(lane_queue, "_utcnow", return_value=future):
            lane_queue._expire_blocked_queue_prompts(1)
        assert lane_queue.row_results([current["id"]])[current["id"]]["state"] == "admitted"
        assert blocked == 0
        assert tasks[0]["content"] == OWNERSHIP_TEST_TASK
        return {"batch_id": OWNERSHIP_BATCH}

    with patch.object(execution_accessors, "resolve_provider_for", return_value="openai"), \
         patch.object(batch_tracker, "_existing_offload_batch", return_value=None), \
         patch.object(batch_tracker, "register_batch"), \
         patch.object(submit, "submit_chat_tasks", side_effect=submit_during_stale_block):
        outcome = batch_tracker.submit_offload(OWNERSHIP_TEST_INTENT, [current], OWNERSHIP_BATCH, force=True)
    assert outcome["marked"] == 1
    assert lane_queue.row_results([current["id"]])[current["id"]]["state"] == "queued_batch"


def test_queue_batch_reoffer_requires_original_owner():
    from spendguard import batch_tracker, submit
    from spendguard.generate.execution import execution_accessors

    stale, current = make_reclaimed_queue_lease()
    assert lane_queue.mark_batched([current["id"]], OWNERSHIP_BATCH, lease_rows=[current]) == 1
    with patch.object(execution_accessors, "resolve_provider_for", return_value="openai"), \
         patch.object(batch_tracker, "_existing_offload_batch", return_value=None), \
         patch.object(batch_tracker, "register_batch"), \
         patch.object(submit, "submit_chat_tasks", return_value={"batch_id": OWNERSHIP_BATCH}) as provider:
        rejected = batch_tracker.submit_offload(OWNERSHIP_TEST_INTENT, [stale], OWNERSHIP_BATCH, force=True)
        assert rejected["error"] and not provider.called
        accepted = batch_tracker.submit_offload(OWNERSHIP_TEST_INTENT, [current], OWNERSHIP_BATCH, force=True)
    assert accepted["error"] == "queue admission refused"
    assert provider.call_count == 0


def test_queued_batch_rejects_stale_owner_mark():
    stale, current = make_reclaimed_queue_lease()
    assert lane_queue.mark_batched([current["id"]], OWNERSHIP_BATCH, lease_rows=[current]) == 1
    log = StringIO()
    with redirect_stderr(log):
        assert lane_queue.mark_batched([stale["id"]], "stale-batch", lease_rows=[stale]) == 0
    assert "lost lease" in log.getvalue()
    with lane_queue._queue_op() as connection:
        handle = connection.execute("SELECT batch_handle FROM lane_queue WHERE id=?", (current["id"],)).fetchone()[0]
    assert handle == OWNERSHIP_BATCH


def test_queue_offload_recheck_refuses_empty_body():
    _, current = make_reclaimed_queue_lease()
    with lane_queue._queue_op() as connection:
        connection.execute("UPDATE lane_queue SET task='' WHERE id=?", (current["id"],))
    accepted, refused = lane_queue.recheck_queue_offload_rows(OWNERSHIP_TEST_INTENT, [current])
    assert not accepted and refused[0]["reason"] == "empty_body"


def test_queue_offload_recheck_refuses_non_sendable_state():
    _, current = make_reclaimed_queue_lease()
    with lane_queue._queue_op() as connection:
        connection.execute("UPDATE lane_queue SET state='gate_blocked' WHERE id=?", (current["id"],))
    accepted, refused = lane_queue.recheck_queue_offload_rows(OWNERSHIP_TEST_INTENT, [current])
    assert not accepted and refused[0]["reason"] == "gate_blocked"


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    raise SystemExit(run_pytest_style(globals()))
