"""Lease reclaim boundaries use the stored UTC timestamp shape."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-queue-now-lease-timestamp-")
import datetime
import sqlite3

import pytest

from spendguard.manage.token_operations import lane_queue
from spendguard.store.spend_search.ledger_read import LedgerTimeBoundError

U05_NOW = datetime.datetime(2026, 12, 10, 12, tzinfo=datetime.timezone.utc)
U05_CANONICAL = U05_NOW.isoformat(timespec="seconds")


def lane_queue_lease_reclaim_states(bound):
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE TABLE lane_queue (state TEXT, lease_until TEXT, attempts INTEGER, "
                           "max_attempts INTEGER, terminal_reason TEXT, terminal_ts TEXT, "
                           "updated_ts TEXT, worker TEXT, gate_sig TEXT DEFAULT 'signed-work')")
        for delta, attempts in ((-1, 1), (-1, 2), (1, 1)):
            expiry = (U05_NOW + datetime.timedelta(seconds=delta)).isoformat(timespec="seconds")
            connection.execute("INSERT INTO lane_queue (state, lease_until, attempts, max_attempts) "
                               "VALUES (?, ?, ?, ?)", ("leased", expiry, attempts, 2))
        result = lane_queue.reclaim_expired_leases(connection=connection, now=bound)
        states = connection.execute("SELECT state FROM lane_queue ORDER BY rowid").fetchall()
        return result, states
    finally:
        connection.close()


def test_lane_queue_now_lease_canonical_reclaims_only_expired():
    assert lane_queue_lease_reclaim_states(U05_CANONICAL) == (
        {"reclaimed_to_pending": 1, "failed_exhausted": 1},
        [("pending",), ("failed",), ("leased",)],
    )


def test_lane_queue_now_lease_fractional_clock_reclaims_boundary_second():
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE TABLE lane_queue (state TEXT, lease_until TEXT, attempts INTEGER, "
                           "max_attempts INTEGER, terminal_reason TEXT, terminal_ts TEXT, "
                           "updated_ts TEXT, worker TEXT, gate_sig TEXT DEFAULT 'signed-work')")
        connection.execute("INSERT INTO lane_queue (state, lease_until, attempts, max_attempts) "
                           "VALUES (?, ?, ?, ?)", ("leased", U05_CANONICAL, 1, 2))
        result = lane_queue.reclaim_expired_leases(connection, U05_NOW.replace(microsecond=500000))
        assert result["reclaimed_to_pending"] == 1
    finally:
        connection.close()


@pytest.mark.parametrize("bound", [U05_NOW.timestamp(),
                                   U05_NOW.astimezone(datetime.timezone(datetime.timedelta(hours=2))),
                                   U05_NOW.replace(microsecond=1)])
def test_lane_queue_now_lease_normalizes_nonstring_clock(bound):
    """reclaim_expired_leases normalizes caller clocks for lane_queue.lease_until."""
    assert lane_queue_lease_reclaim_states(bound) == lane_queue_lease_reclaim_states(U05_CANONICAL)


@pytest.mark.parametrize("bound", ["not-a-u05-time", datetime.datetime(2026, 12, 10), True, object()])
def test_lane_queue_now_lease_refuses_invalid_clock(bound):
    """reclaim_expired_leases refuses invalid lane_queue.lease_until cutoffs."""
    with pytest.raises(LedgerTimeBoundError):
        lane_queue_lease_reclaim_states(bound)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "--noconftest", "-o", "addopts=", "-q", "--tb=short"]))
