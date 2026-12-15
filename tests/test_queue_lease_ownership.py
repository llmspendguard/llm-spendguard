"""A reclaimed queue lease must reject every write by its former worker."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-queue-lease-")
from contextlib import redirect_stderr
from io import StringIO
from unittest.mock import patch

from spendguard import lane_queue

OWNERSHIP_TEST_INTENT = "lease-ownership-proof"
OWNERSHIP_TEST_TASK = "lease-ownership-task"
OWNERSHIP_EXPIRED_SECONDS = -10
OWNERSHIP_CURRENT_SECONDS = 60


def make_reclaimed_queue_lease():
    with patch.object(lane_queue, "_require_queue_gate"):
        row_id = lane_queue.enqueue_many(OWNERSHIP_TEST_INTENT, [OWNERSHIP_TEST_TASK])[0]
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


def test_reclaimed_queue_lease_rejects_stale_settlement():
    for result in ({"text": "late"}, {"error": "late", "outcome": "payload_rejected"}):
        stale, current = make_reclaimed_queue_lease()
        log = StringIO()
        with redirect_stderr(log):
            assert not lane_queue.settle(stale["id"], result, worker=stale["worker"], lease_until=stale["lease_until"])
        assert "lost lease" in log.getvalue()
        assert lane_queue.row_results([current["id"]])[current["id"]]["state"] == "leased"


def test_reclaimed_queue_lease_rejects_stale_batch_mark():
    stale, current = make_reclaimed_queue_lease()
    log = StringIO()
    with redirect_stderr(log):
        assert lane_queue.mark_batched([stale["id"]], "late-batch", lease_rows=[stale]) == 0
    assert "lost lease" in log.getvalue()
    assert lane_queue.row_results([current["id"]])[current["id"]]["state"] == "leased"


def test_same_worker_reacquisition_has_distinct_ownership():
    with patch.object(lane_queue, "_require_queue_gate"):
        row_id = lane_queue.enqueue_many(OWNERSHIP_TEST_INTENT, [OWNERSHIP_TEST_TASK])[0]
    now = lane_queue._utcnow()
    with patch.object(lane_queue, "_utcnow", return_value=now):
        stale = lane_queue.lease(1, worker=OWNERSHIP_TEST_INTENT, lease_s=OWNERSHIP_EXPIRED_SECONDS, row_ids=[row_id])[0]
        current = lane_queue.lease(1, worker=OWNERSHIP_TEST_INTENT, lease_s=OWNERSHIP_EXPIRED_SECONDS, row_ids=[row_id])[0]
    assert stale["lease_until"] == current["lease_until"]
    assert stale["worker"] != current["worker"]
    with redirect_stderr(StringIO()):
        assert not lane_queue.settle(stale["id"], {"text": "late"})
    assert lane_queue.row_results([current["id"]])[current["id"]]["state"] == "leased"


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    raise SystemExit(run_pytest_style(globals()))
