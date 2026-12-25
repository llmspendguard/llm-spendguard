"""A failed queue write reports the error that broke it, also when SQLite has already ended the transaction."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-queue-original-error-")
import contextlib
import sqlite3
import sys
import tempfile
import traceback
from pathlib import Path

from _queue_gated_fixture import install_queue_fixture_gates
from spendguard.manage.token_operations import lane_queue

install_queue_fixture_gates(lane_queue)

STORAGE_FAILURE = "fixture storage failure"
PAST_INSTANT = "2000-01-01T00:00:00+00:00"


@contextlib.contextmanager
def sqlite_ends_transaction_on(statement_kind):
    """Make SQLite itself roll back and fail the next `statement_kind` on the queue, as a full disk can."""
    with lane_queue._queue_op() as connection:
        connection.execute(f"CREATE TRIGGER end_transaction_fixture BEFORE {statement_kind} ON lane_queue "
                           f"BEGIN SELECT RAISE(ROLLBACK, '{STORAGE_FAILURE}'); END")
        connection.commit()
    try:
        yield
    finally:
        with lane_queue._queue_op() as connection:
            connection.execute("DROP TRIGGER end_transaction_fixture")
            connection.commit()


def read_original_error_fixture_state(row_id):
    return lane_queue.row_results([row_id])[row_id]["state"]


def assert_queue_failure_is_original(operation):
    try:
        operation()
    except sqlite3.Error as error:
        assert str(error) == STORAGE_FAILURE, repr(error)
    else:
        raise AssertionError("the failed queue write was not reported")


def test_failed_lease_reports_its_original_error():
    row_id = lane_queue.enqueue("original-error-lease", "body", dedup=False)
    with sqlite_ends_transaction_on("UPDATE"):
        assert_queue_failure_is_original(lambda: lane_queue.lease(1, row_ids=[row_id]))
    assert read_original_error_fixture_state(row_id) == "pending"
    assert len(lane_queue.lease(1, row_ids=[row_id])) == 1


def test_failed_reclaim_reports_its_original_error():
    row_id = lane_queue.enqueue("original-error-reclaim", "body", dedup=False)
    assert lane_queue.lease(1, row_ids=[row_id])
    with lane_queue._queue_op() as connection:
        connection.execute("UPDATE lane_queue SET lease_until=? WHERE id=?", (PAST_INSTANT, row_id))
        connection.commit()
    with sqlite_ends_transaction_on("UPDATE"):
        assert lane_queue.reclaim_expired_leases()["error"] == STORAGE_FAILURE
    assert read_original_error_fixture_state(row_id) == "leased"
    assert lane_queue.reclaim_expired_leases()["reclaimed_to_pending"] == 1


def test_failed_purge_reports_its_original_error():
    row_id = lane_queue.enqueue("original-error-purge", "body", dedup=False)
    with tempfile.TemporaryDirectory() as folder, sqlite_ends_transaction_on("DELETE"):
        assert_queue_failure_is_original(lambda: lane_queue._archive_then_delete_queue_pass(
            "id=?", (row_id,), str(Path(folder) / "archive.jsonl"), 10))
    assert read_original_error_fixture_state(row_id) == "pending"


def test_failed_stale_retirement_reports_its_original_error():
    row_id = lane_queue.enqueue("original-error-retire", "body", dedup=False)
    with tempfile.TemporaryDirectory() as folder, sqlite_ends_transaction_on("UPDATE"):
        assert_queue_failure_is_original(lambda: lane_queue._archive_then_retire_stale_queue_pass(
            "id=?", (row_id,), str(Path(folder) / "archive.jsonl"), 10, lane_queue._iso(lane_queue._utcnow())))
    assert read_original_error_fixture_state(row_id) == "pending"


def test_failed_rollback_does_not_replace_the_original_error():
    class RollbackRefusingConnection:
        in_transaction = True

        def execute(self, statement):
            raise sqlite3.OperationalError("fixture rollback failure")

    def fail_then_roll_back():
        try:
            raise sqlite3.OperationalError(STORAGE_FAILURE)
        except sqlite3.Error:
            lane_queue._roll_back_open_queue_transaction(RollbackRefusingConnection())
            raise

    assert_queue_failure_is_original(fail_then_roll_back)


if __name__ == "__main__":
    failures = 0
    for case in (test_failed_lease_reports_its_original_error,
                 test_failed_reclaim_reports_its_original_error,
                 test_failed_purge_reports_its_original_error,
                 test_failed_stale_retirement_reports_its_original_error,
                 test_failed_rollback_does_not_replace_the_original_error):
        try:
            case()
            print("PASS", case.__name__)
        except Exception:
            failures += 1
            traceback.print_exc()
            print("FAILED", case.__name__)
    sys.exit(1 if failures else 0)
