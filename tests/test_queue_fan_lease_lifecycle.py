"""Fan-owned queue leases stay live and finish without retrying abandoned work."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-queue-fan-lease-")
import datetime
import time

import pytest

from spendguard.manage.token_operations import lane_queue
from spendguard.manage.token_operations import lane_queue_collection

LEASE_SECONDS = 20
CLOCK_ADVANCE_SECONDS = 15
TEST_START = datetime.datetime(2026, 12, 18, tzinfo=datetime.timezone.utc)
TEST_INTENT = "queue-fan-lifecycle"


def test_queue_fan_heartbeat_keeps_lease_until_settlement(monkeypatch):
    clock = [TEST_START]
    monkeypatch.setattr(lane_queue, "_utcnow", lambda: clock[0])
    claims = lane_queue._enqueue_leased(TEST_INTENT, ["heartbeat"], bookkeeping=True,
                                        return_claims=True, lease_s=LEASE_SECONDS)
    class StopAfterHeartbeat:
        waits = 0

        def wait(self, _interval):
            self.waits += 1
            clock[0] += datetime.timedelta(seconds=CLOCK_ADVANCE_SECONDS)
            return self.waits > 1

    lane_queue_collection.heartbeat_submission_queue_claims(lane_queue, claims, LEASE_SECONDS, StopAfterHeartbeat())
    reclaimed = lane_queue.reclaim_expired_leases(now=clock[0])
    assert reclaimed["reclaimed_to_pending"] == 0
    assert lane_queue.settle(claims[0]["id"], {"text": "finished"}, worker=claims[0]["worker"],
                             lease_until=claims[0]["lease_until"])
    assert lane_queue.row_results([claims[0]["id"]])[claims[0]["id"]]["state"] == "done"


def test_queue_fan_timeout_releases_every_open_row():
    claims = lane_queue._enqueue_leased(TEST_INTENT, ["complete", "timeout", "missing"],
                                        bookkeeping=True, return_claims=True)
    lane_queue_collection.release_submission_queue_claims(
        lane_queue, claims, [{"text": "complete"}, {"error": "fan timed out"}])
    states = [lane_queue.row_results([claim["id"]])[claim["id"]]["state"] for claim in claims]
    assert states == ["done", "failed", "failed"]


def test_queue_fan_timeout_submission_leaves_no_pending(monkeypatch):
    original_enqueue = lane_queue._enqueue_leased
    opened = []

    def enqueue_bookkeeping(*args, **kwargs):
        kwargs["bookkeeping"] = True
        claims = original_enqueue(*args, **kwargs)
        opened.extend(claims)
        return claims

    monkeypatch.setattr(lane_queue, "_enqueue_leased", enqueue_bookkeeping)
    monkeypatch.setattr(lane_queue.routing_accessors, "resolve_bulk_delegate",
                        lambda tasks, intent, **kwargs: [{"text": "done"}, {"error": "fan timed out"}])
    ids, results, durable, _ = lane_queue_collection.submit_coalesced_queue_results(
        lane_queue, TEST_INTENT, ["done", "timeout"], None, None, lane_queue.PRIORITY_INTERACTIVE,
        "realtime", None, time.monotonic() + LEASE_SECONDS, {}, lambda: None)
    assert durable and len(ids) == len(opened) == len(results) == 2
    assert results == [{"text": "done"}, {"error": "fan timed out"}]
    with lane_queue._queue_op() as connection:
        rows = connection.execute("SELECT state FROM lane_queue WHERE id IN (?,?)", ids).fetchall()
        outcomes = connection.execute("SELECT disposition FROM lane_queue_outcome WHERE id IN (?,?) ORDER BY id", ids).fetchall()
    assert not any(row[0] == "pending" for row in rows)
    assert outcomes == [("done",), ("failed",)]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "--noconftest", "-o", "addopts=", "-q", "--tb=short"]))
