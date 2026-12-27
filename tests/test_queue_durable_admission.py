"""An admitted lease cannot be reclaimed into another provider call."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-queue-durable-admission-")
import contextlib
import datetime
import sqlite3
from unittest.mock import patch

from _private_module_time import private_module_time

import pytest
from spendguard.manage.token_operations import lane_queue
from _queue_gated_fixture import install_queue_fixture_gates
install_queue_fixture_gates(lane_queue)

SATURATION_FIXTURE_DELAY_S = 1.0


def test_queue_admitted_lease_reclaims_to_named_failure():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE lane_queue (state TEXT, lease_until TEXT, attempts INTEGER, "
                       "max_attempts INTEGER, terminal_reason TEXT, terminal_ts TEXT, "
                       "updated_ts TEXT, worker TEXT, gate_sig TEXT)")
    connection.execute("INSERT INTO lane_queue VALUES (?, ?, ?, ?, NULL, NULL, NULL, ?, NULL)",
                       ("admitted", "2026-01-01T00:00:00+00:00", 1, 3, "worker"))
    lane_queue.reclaim_expired_leases(connection, datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc))
    assert connection.execute("SELECT state, terminal_reason FROM lane_queue").fetchone() == (
        "failed", lane_queue.QUEUE_AMBIGUOUS_ADMISSION)
    connection.close()


def test_queue_admission_cas_prevents_readmission_and_retry():
    row_id = lane_queue.enqueue("durable-admission", "admission fixture", dedup=False)
    row = lane_queue.lease(1, row_ids=[row_id])[0]
    assert lane_queue.admit_queue_owned_row(row)
    assert not lane_queue.admit_queue_owned_row(row)
    assert lane_queue.settle(row_id, {"error": "connection lost", "outcome": "transport_error"},
                             worker=row["worker"], lease_until=row["lease_until"])
    assert lane_queue.row_results([row_id])[row_id]["state"] == "failed"
    assert not lane_queue.lease(1, row_ids=[row_id])


def test_queue_settlement_retries_transient_write_failure():
    row_id = lane_queue.enqueue("durable-admission", "retry fixture", dedup=False)
    row = lane_queue.lease(1, row_ids=[row_id])[0]
    assert lane_queue.admit_queue_owned_row(row)
    original = lane_queue._queue_op
    calls = []
    @contextlib.contextmanager
    def fail_one_settlement_write():
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("fixture settlement write failure")
        with original() as connection:
            yield connection
    with patch.object(lane_queue, "_queue_op", side_effect=fail_one_settlement_write):
        assert lane_queue.settle(row_id, {"error": "lost", "reason": lane_queue.QUEUE_AMBIGUOUS_ADMISSION},
                                 worker=row["worker"], lease_until=row["lease_until"])
    assert len(calls) == 2
    assert lane_queue.row_results([row_id])[row_id]["state"] == "failed"


def test_queue_record_open_prevents_reclaim_before_close():
    row_id = lane_queue.record_open("durable-record-open", "synchronous fixture")
    assert lane_queue.row_results([row_id])[row_id]["state"] == "leased"
    assert lane_queue.admit_queue_owned_row({"id": row_id, "worker": row_id.worker,
                                             "lease_until": row_id.lease_until})
    with lane_queue._queue_op() as connection:
        connection.execute("UPDATE lane_queue SET lease_until=? WHERE id=?", ("2000-01-01T00:00:00+00:00", row_id))
        connection.commit()
    lane_queue.reclaim_expired_leases()
    result = lane_queue.row_results([row_id])[row_id]
    assert result["state"] == "failed"
    assert result["result"]["reason"] == lane_queue.QUEUE_AMBIGUOUS_ADMISSION
    assert not lane_queue.lease(1, row_ids=[row_id])


def test_queue_batch_offload_refuses_previously_admitted_rows():
    row_id = lane_queue.enqueue("durable-offload", "batch fixture", dedup=False)
    row = lane_queue.lease(1, row_ids=[row_id])[0]
    assert lane_queue.admit_queue_offload_rows([row])
    assert not lane_queue.admit_queue_offload_rows([row])
    assert lane_queue.row_results([row_id])[row_id]["state"] == "admitted"


def test_queue_batch_failure_never_requeues_admitted_work():
    row_id = lane_queue.enqueue("durable-batch-failure", "failed batch fixture", dedup=False)
    row = lane_queue.lease(1, row_ids=[row_id])[0]
    assert lane_queue.mark_batched([row_id], "batch-fixture", lease_rows=[row]) == 1
    assert lane_queue.requeue_from_batch([row_id], "batch failed") == 1
    assert lane_queue.row_results([row_id])[row_id]["state"] == "failed"
    assert not lane_queue.lease(1, row_ids=[row_id])


def test_queue_missing_owned_row_refuses_batch_admission():
    row_id = lane_queue.enqueue("durable-missing", "removed fixture", dedup=False)
    row = lane_queue.lease(1, row_ids=[row_id])[0]
    with lane_queue._queue_op() as connection:
        connection.execute("DELETE FROM lane_queue WHERE id=?", (row_id,))
        connection.commit()
    assert not lane_queue.admit_queue_offload_rows([row])
    accepted, refused = lane_queue.recheck_queue_offload_rows(row["intent"], [row])
    assert not accepted and refused[0]["reason"] == "lost_lease"


def test_queue_hold_only_admits_at_provider_boundary():
    import time
    from spendguard.generate.execution import execution_accessors
    from spendguard.manage.admission import SpendGateRefused
    clock = {"now": time.monotonic()}
    observed, provider_calls = [], []
    def invoke():
        with lane_queue._queue_op() as connection:
            observed.append(connection.execute("SELECT state FROM lane_queue WHERE intent=?", ("hold-boundary",)).fetchone()[0])
        execution_accessors.admit_prepared_provider_call(lambda: provider_calls.append(True))
        with pytest.raises(SpendGateRefused):
            execution_accessors.admit_prepared_provider_call(lambda: provider_calls.append(True))
        return {"text": "ok"}
    with patch.object(lane_queue, "time", private_module_time(lane_queue, monotonic=lambda: clock["now"])):
        result = lane_queue.hold_free_recovery("hold-boundary", "fixture", invoke, deadline_s=5, poll_s=1)
    assert observed == ["leased"]
    assert provider_calls == [True]
    assert result["text"] == "ok"


def test_queue_hold_retries_saturation_but_stops_after_admission():
    """A held row retries while dispatch is saturated, and neither waits nor retries once it is admitted.

    Time moves only when the hold waits, by a fixed delay, so host load and backoff jitter cannot end the hold."""
    import time
    from spendguard.generate.execution import execution_accessors
    from spendguard.manage.token_operations import lane_recovery
    attempts, provider_calls, waits = [], [], []
    clock = {"now": time.monotonic()}
    def advance_clock(delay, _end, _sleep):
        waits.append(delay)
        clock["now"] += delay
    def invoke():
        attempts.append(True)
        if len(attempts) <= 2:
            return {"error": "busy", "reason": "dispatch_saturated"}
        execution_accessors.admit_prepared_provider_call(lambda: provider_calls.append(True))
        return {"error": "connection lost", "reason": "broker_connection_lost_after_admission"}
    with patch.object(lane_queue, "time", private_module_time(lane_queue, monotonic=lambda: clock["now"])), \
         patch.object(lane_recovery, "lane_retry_delay", return_value=SATURATION_FIXTURE_DELAY_S):
        result = lane_queue.hold_free_recovery("hold-poll-admission", "fixture", invoke, deadline_s=5, poll_s=0,
                                               wait_for_poll=advance_clock)
    assert len(attempts) == 3
    assert waits == [SATURATION_FIXTURE_DELAY_S] * 2
    assert provider_calls == [True]
    assert result["reason"] == "broker_connection_lost_after_admission"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "--noconftest", "-o", "addopts=", "-q", "--tb=short"]))
