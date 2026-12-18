"""Receipt queue summaries must read existing queue state without taking a writer lease."""
import json
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest import mock

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-queue-readonly-")
sys.dont_write_bytecode = True

from spendguard import config  # noqa: E402
from spendguard.manage.admission import admission_accessors  # noqa: E402
from spendguard.manage.admission import bulkgate  # noqa: E402
from spendguard.manage.token_operations import lane_queue  # noqa: E402
from spendguard.store.spend_search import LedgerReadError  # noqa: E402

QUEUE_FIXTURE_INTENT = "receipt-queue-readonly-fixture"
QUEUE_FIXTURE_TIMESTAMP = "2026-01-01T00:00:00+00:00"
QUEUE_FIXTURE_SKIP_COUNT = 7
QUEUE_FIXTURE_SIGNATURE = "receipt-queue-readonly-gate"
QUEUE_FIXTURE_UNBOUND_INTENT = "receipt-queue-readonly-unbound"


def test_receipt_queue_summaries_do_not_acquire_writer_or_mutate():
    connection = lane_queue._queue_db()
    try:
        connection.execute("INSERT INTO lane_queue(intent,task,state,created_ts,updated_ts) VALUES(?,?,?,?,?)",
                           (QUEUE_FIXTURE_INTENT, "{}", "gate_blocked", QUEUE_FIXTURE_TIMESTAMP, QUEUE_FIXTURE_TIMESTAMP))
        connection.execute("INSERT OR REPLACE INTO lane_queue_meta(key,value) VALUES(?,?)",
                           (lane_queue.OVERLOAD_HISTORY_KEY, json.dumps({"count": QUEUE_FIXTURE_SKIP_COUNT})))
        connection.commit()
    finally:
        connection.close()
    database_path = Path(config.lane_queue_db_path())
    contents_before = database_path.read_bytes()
    with (mock.patch.object(lane_queue, "_queue_op", side_effect=AssertionError("writer lease acquired")),
          mock.patch.object(lane_queue, "_ensure_queue_schema", side_effect=AssertionError("schema changed"))):
        depth = lane_queue.queue_depth()
        blocked = lane_queue.queue_gate_blocked_summary()
        overload = lane_queue.read_overload_skip()
    assert depth["gate_blocked"] == 1, depth
    assert any(row["intent"] == QUEUE_FIXTURE_INTENT and row["count"] == 1 for row in blocked), blocked
    assert overload["count"] == QUEUE_FIXTURE_SKIP_COUNT, overload
    assert database_path.read_bytes() == contents_before


def test_receipt_queue_fresh_gate_bindings_do_not_acquire_writer():
    with mock.patch.object(admission_accessors, "resolve_gate_status", return_value={"fresh": True}):
        lane_queue.bind_queue_intent_gate(QUEUE_FIXTURE_INTENT, QUEUE_FIXTURE_SIGNATURE)
    connection = lane_queue._queue_db()
    try:
        for intent in (QUEUE_FIXTURE_INTENT, QUEUE_FIXTURE_UNBOUND_INTENT):
            connection.execute("INSERT INTO lane_queue(intent,task,state,created_ts,updated_ts,gate_sig) VALUES(?,?,?,?,?,?)",
                               (intent, "{}", "pending", QUEUE_FIXTURE_TIMESTAMP, QUEUE_FIXTURE_TIMESTAMP,
                                QUEUE_FIXTURE_SIGNATURE))
        connection.commit()
    finally:
        connection.close()
    with (mock.patch.object(lane_queue, "_queue_op", side_effect=AssertionError("writer lease acquired")),
          mock.patch.object(admission_accessors, "resolve_gate_status", return_value={"fresh": True})):
        blocked = lane_queue.queue_gate_blocked_summary()
    assert any(row["intent"] == QUEUE_FIXTURE_UNBOUND_INTENT for row in blocked), blocked
    assert all(row["intent"] != QUEUE_FIXTURE_INTENT or row.get("pending", 0) == 0 for row in blocked), blocked


def test_receipt_queue_actual_gate_status_does_not_acquire_ledger_writer():
    with config.ledger_op("bulkgate", bulkgate._ensure_gate_schema):
        pass
    with mock.patch.object(config, "ledger_op", side_effect=AssertionError("ledger writer acquired")):
        blocked = lane_queue.queue_gate_blocked_summary()
    assert any(row["intent"] == QUEUE_FIXTURE_UNBOUND_INTENT for row in blocked), blocked


def test_receipt_gate_missing_or_old_schema_stays_unavailable():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "uninitialized.db"
        with mock.patch.object(config, "db_path", return_value=str(path)):
            try:
                bulkgate.gate_status(QUEUE_FIXTURE_SIGNATURE, readonly=True)
            except (sqlite3.OperationalError, LedgerReadError):
                pass
            else:
                raise AssertionError("missing ledger was reported as available")
            assert not path.exists()
            sqlite3.connect(path).close()
            before = path.read_bytes()
            try:
                bulkgate.gate_status(QUEUE_FIXTURE_SIGNATURE, readonly=True)
            except (sqlite3.OperationalError, LedgerReadError):
                pass
            else:
                raise AssertionError("old schema was reported as available")
            assert path.read_bytes() == before


def test_receipt_queue_missing_or_old_schema_is_not_initialized():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "uninitialized-queue.db"
        with mock.patch.object(config, "lane_queue_db_path", return_value=str(path)):
            assert "unavailable" in lane_queue.queue_receipt_segment()
            assert not path.exists()
            sqlite3.connect(path).close()
            before = path.read_bytes()
            assert "unavailable" in lane_queue.queue_receipt_segment()
            assert path.read_bytes() == before
            assert {entry.name for entry in path.parent.iterdir()} == {path.name}


def test_queue_depth_missing_store_exposes_empty_counts_without_creating_it():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "uninitialized-queue.db"
        with mock.patch.object(config, "lane_queue_db_path", return_value=str(path)):
            depth = lane_queue.queue_depth()
        assert depth["parked"] == 0 and depth["pending"] == 0
        assert not path.exists()


if __name__ == "__main__":
    test_receipt_queue_summaries_do_not_acquire_writer_or_mutate()
    test_receipt_queue_fresh_gate_bindings_do_not_acquire_writer()
    test_receipt_queue_actual_gate_status_does_not_acquire_ledger_writer()
    test_receipt_gate_missing_or_old_schema_stays_unavailable()
    test_receipt_queue_missing_or_old_schema_is_not_initialized()
    test_queue_depth_missing_store_exposes_empty_counts_without_creating_it()
