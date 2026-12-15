"""Queue owner retention and in-place compaction regression proofs."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-queue-expiry-")
import datetime
import sqlite3
from unittest.mock import patch

from spendguard import config, lane_queue
from spendguard.manage.token_operations import lane_queue_collection

TEST_OLD_DAYS = 30
TEST_PADDING_ROWS = 256
TEST_PADDING_BYTES = 8192
TEST_INTENT = "expiry-proof"
TEST_OFFSET_HOURS = 12
TEST_BOUNDARY_MARGIN_HOURS = 1
TEST_EXPIRY_CHUNK = 10
TEST_CLAIM_TOKEN = "claim"
TEST_SIGNATURE = "signature"
TEST_PROMPT_BODY = "body"
TEST_LEASE_SECONDS = 1


def _expiry_proof_insert(state, days):
    stamp = lane_queue._iso(lane_queue._utcnow() - datetime.timedelta(days=days))
    with lane_queue._queue_op() as connection:
        return connection.execute(
            "INSERT INTO lane_queue(intent,task,system,state,fingerprint,gate_sig,terminal_reason,"
            "terminal_ts,created_ts,updated_ts,result_migrated) VALUES(?,?,?,?,?,?,?,?,?,?,1)",
            (TEST_INTENT, "body", "instruction", state, "fingerprint", "signature",
             "gate_blocked" if state == "gate_blocked" else "finished", stamp, stamp, stamp)).lastrowid


def test_blocked_body_expiry_preserves_refusal():
    old = _expiry_proof_insert("gate_blocked", TEST_OLD_DAYS)
    fresh = _expiry_proof_insert("gate_blocked", 0)
    report = lane_queue.manage_queue_tick(execute=True, process=False)
    assert "error" not in report, report
    with lane_queue._queue_op() as connection:
        rows = connection.execute("SELECT id,task,system,state,intent,fingerprint,gate_sig,terminal_reason,terminal_ts "
                                  "FROM lane_queue WHERE id IN (?,?) ORDER BY id", (old, fresh)).fetchall()
    assert rows[0][1:4] == (None, None, "prompt_expired")
    assert rows[0][4:8] == (TEST_INTENT, "fingerprint", "signature", "gate_blocked")
    assert rows[0][8] is not None
    assert rows[1][1:4] == ("body", "instruction", "gate_blocked")
    with patch.object(lane_queue, "_require_queue_gate"):
        try:
            lane_queue.reauthorize_queue_intent(TEST_INTENT, "signature")
        except ValueError as error:
            assert "prompt expired; resubmit" in str(error)
        else:
            raise AssertionError("expired prompt release did not report resubmit")
    assert lane_queue.lease(10, row_ids=[old]) == []


def test_expired_terminal_rows_record_outcomes():
    ids = [_expiry_proof_insert(state, TEST_OLD_DAYS) for state in ("done", "failed", "retired")]
    report = lane_queue.manage_queue_tick(execute=True, process=False)
    assert "error" not in report, report
    with lane_queue._queue_op() as connection:
        for row_id in ids:
            assert connection.execute("SELECT id FROM lane_queue WHERE id=?", (row_id,)).fetchone() is None
            assert connection.execute("SELECT id FROM lane_queue_outcome WHERE id=?", (row_id,)).fetchone()


def test_inplace_compaction_retains_second_connection():
    with lane_queue._queue_op() as connection:
        connection.execute("CREATE TABLE proof_padding(payload BLOB)")
        connection.executemany("INSERT INTO proof_padding VALUES(zeroblob(?))", [(TEST_PADDING_BYTES,)] * TEST_PADDING_ROWS)
        connection.execute("DELETE FROM proof_padding")
        before = connection.execute("PRAGMA page_count").fetchone()[0]
    with sqlite3.connect(config.lane_queue_db_path()) as other:
        inode = __import__("os").stat(config.lane_queue_db_path()).st_ino
        report = lane_queue.manage_queue_tick(execute=True, process=False)
        assert "error" not in report, report
        assert other.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert other.execute("PRAGMA page_count").fetchone()[0] < before
        assert __import__("os").stat(config.lane_queue_db_path()).st_ino == inode
        other.execute("INSERT INTO proof_padding VALUES(?)", (b"still open",))
        other.commit()
        with lane_queue._queue_op() as connection:
            assert connection.execute("SELECT payload FROM proof_padding").fetchone()[0] == b"still open"
            connection.executemany("INSERT INTO proof_padding VALUES(zeroblob(?))", [(TEST_PADDING_BYTES,)] * TEST_PADDING_ROWS)
            connection.execute("DELETE FROM proof_padding")
        with patch.object(lane_queue, "_reclaim_queue_freelist", wraps=lane_queue._reclaim_queue_freelist) as reclaim:
            report = lane_queue.manage_queue_tick(execute=True, process=False)
            assert "error" not in report, report
            assert reclaim.call_count == 1
            assert report["purge"]["reclaim"]["mode"] == "incremental"
            assert report["purge"]["reclaim"]["pages_freed"] > 0


def test_request_paths_skip_queue_maintenance():
    with patch.object(lane_queue, "_expire_blocked_queue_prompts", side_effect=AssertionError("expiry on request")), \
         patch.object(lane_queue, "_reclaim_queue_freelist", side_effect=AssertionError("shrink on request")), \
         patch.object(lane_queue, "_require_queue_gate"):
        row_id = lane_queue.enqueue(TEST_INTENT, "request", gate_sig="signature")
        lane_queue.lease(1, row_ids=[row_id])
        lane_queue.row_results([row_id])
        lane_queue.acknowledge_collected_results([])


def test_expired_queue_paths_refuse_execution_and_report_outcome():
    import time
    row_id = _expiry_proof_insert("gate_blocked", TEST_OLD_DAYS)
    lane_queue._expire_blocked_queue_prompts(10)
    assert lane_queue.lease(1, row_ids=[row_id]) == []
    assert not lane_queue.settle(row_id, {"text": "late"})
    assert lane_queue.mark_batched([row_id], "batch") == 0
    assert lane_queue.requeue_from_batch([row_id], "retry") == 0
    assert lane_queue.collect_batched()["rows"] == 0
    expected = {"error": lane_queue.QUEUE_PROMPT_EXPIRED_MESSAGE}
    assert lane_queue.row_results([row_id])[row_id]["result"] == expected
    pending, resolved = {row_id}, {}
    lane_queue_collection.poll_coalesced_storm_rows(lane_queue, pending, resolved, None, 0, 1,
                                                    lambda *_: (_ for _ in ()).throw(AssertionError("polled")))
    assert not pending and resolved[row_id] == expected
    pending, resolved = {row_id}, {}
    lane_queue_collection.await_coalesced_queue_results(lane_queue, pending, resolved, time.monotonic() + 1)
    assert not pending and resolved[row_id] == expected
    claim = {"id": row_id, "claim_token": "claim"}
    assert lane_queue_collection.collect_queue_manifest_results(lane_queue, [claim])[row_id]["result"] == expected
    with lane_queue._queue_op() as connection:
        lane_queue_collection.retain_expired_queue_outcomes(connection, [row_id], lane_queue._iso(lane_queue._utcnow()))
        connection.execute("DELETE FROM lane_queue WHERE id=?", (row_id,))
    assert lane_queue.row_results([row_id])[row_id]["result"] == expected
    assert lane_queue.acknowledge_collected_results([claim])[0]["reason"] == expected["error"]
    assert lane_queue.queue_row_status(row_id)["reason"] == expected["error"]


def test_blocked_expiry_compares_instants_across_offsets():
    now = lane_queue._utcnow()
    cutoff = now - datetime.timedelta(days=lane_queue.QUEUE_BLOCKED_RETENTION_DAYS_DEFAULT)
    old = _expiry_proof_insert("gate_blocked", TEST_OLD_DAYS)
    fresh = _expiry_proof_insert("gate_blocked", 0)
    with lane_queue._queue_op() as connection:
        connection.execute("UPDATE lane_queue SET updated_ts=? WHERE id=?",
                           ((cutoff - datetime.timedelta(hours=TEST_BOUNDARY_MARGIN_HOURS)).astimezone(
                               datetime.timezone(datetime.timedelta(hours=TEST_OFFSET_HOURS))).isoformat(), old))
        connection.execute("UPDATE lane_queue SET updated_ts=? WHERE id=?",
                           ((cutoff + datetime.timedelta(hours=TEST_BOUNDARY_MARGIN_HOURS)).astimezone(
                               datetime.timezone(datetime.timedelta(hours=-TEST_OFFSET_HOURS))).isoformat(), fresh))
    lane_queue._expire_blocked_queue_prompts(10)
    assert lane_queue.row_results([old])[old]["state"] == "prompt_expired"
    assert lane_queue.row_results([fresh])[fresh]["state"] == "gate_blocked"


def test_expired_release_reports_resubmission_independently():
    row_id = _expiry_proof_insert("gate_blocked", TEST_OLD_DAYS)
    lane_queue._expire_blocked_queue_prompts(TEST_EXPIRY_CHUNK)
    with patch.object(lane_queue, "_require_queue_gate"):
        try:
            lane_queue.reauthorize_queue_intent(TEST_INTENT, TEST_SIGNATURE)
        except ValueError as error:
            assert lane_queue.QUEUE_PROMPT_EXPIRED_MESSAGE in str(error)
        else:
            raise AssertionError("expired release did not report resubmission")
    assert lane_queue.row_results([row_id])[row_id]["state"] == "prompt_expired"


def test_expired_live_claim_reports_resubmission_independently():
    row_id = _expiry_proof_insert("gate_blocked", TEST_OLD_DAYS)
    lane_queue._expire_blocked_queue_prompts(TEST_EXPIRY_CHUNK)
    claim = {"id": row_id, "claim_token": TEST_CLAIM_TOKEN}
    assert lane_queue.acknowledge_collected_results([claim])[0]["reason"] == lane_queue.QUEUE_PROMPT_EXPIRED_MESSAGE


def test_expired_outcome_claim_reports_resubmission_independently():
    row_id = _expiry_proof_insert("gate_blocked", TEST_OLD_DAYS)
    lane_queue._expire_blocked_queue_prompts(TEST_EXPIRY_CHUNK)
    with lane_queue._queue_op() as connection:
        lane_queue_collection.retain_expired_queue_outcomes(connection, [row_id], lane_queue._iso(lane_queue._utcnow()))
        connection.execute("DELETE FROM lane_queue WHERE id=?", (row_id,))
    claim = {"id": row_id, "claim_token": TEST_CLAIM_TOKEN}
    assert lane_queue.acknowledge_collected_results([claim])[0]["reason"] == lane_queue.QUEUE_PROMPT_EXPIRED_MESSAGE


def test_expired_outcome_row_results_independently():
    row_id = _expiry_proof_insert("gate_blocked", TEST_OLD_DAYS)
    lane_queue._expire_blocked_queue_prompts(TEST_EXPIRY_CHUNK)
    with lane_queue._queue_op() as connection:
        lane_queue_collection.retain_expired_queue_outcomes(connection, [row_id], lane_queue._iso(lane_queue._utcnow()))
        connection.execute("DELETE FROM lane_queue WHERE id=?", (row_id,))
    assert lane_queue.row_results([row_id])[row_id]["result"] == {"error": lane_queue.QUEUE_PROMPT_EXPIRED_MESSAGE}


def test_expired_outcome_status_independently():
    row_id = _expiry_proof_insert("gate_blocked", TEST_OLD_DAYS)
    lane_queue._expire_blocked_queue_prompts(TEST_EXPIRY_CHUNK)
    with lane_queue._queue_op() as connection:
        lane_queue_collection.retain_expired_queue_outcomes(connection, [row_id], lane_queue._iso(lane_queue._utcnow()))
        connection.execute("DELETE FROM lane_queue WHERE id=?", (row_id,))
    assert lane_queue.queue_row_status(row_id)["reason"] == lane_queue.QUEUE_PROMPT_EXPIRED_MESSAGE


def test_expired_live_status_independently():
    row_id = _expiry_proof_insert("gate_blocked", TEST_OLD_DAYS)
    lane_queue._expire_blocked_queue_prompts(TEST_EXPIRY_CHUNK)
    assert lane_queue.queue_row_status(row_id)["reason"] == lane_queue.QUEUE_PROMPT_EXPIRED_MESSAGE


def test_expired_coalesced_claim_cannot_lease():
    row_id = _expiry_proof_insert("gate_blocked", TEST_OLD_DAYS)
    lane_queue._expire_blocked_queue_prompts(TEST_EXPIRY_CHUNK)
    assert lane_queue_collection.claim_coalesced_queue_rows(
        lane_queue, [row_id], [TEST_PROMPT_BODY], TEST_LEASE_SECONDS) == []



def test_expired_batch_offload_rejects_stale_caller_snapshot():
    from spendguard import batch_tracker, submit
    from spendguard.generate.execution import execution_accessors

    row_id = _expiry_proof_insert("gate_blocked", TEST_OLD_DAYS)
    lane_queue._expire_blocked_queue_prompts(TEST_EXPIRY_CHUNK)
    stale = [{"id": row_id, "task": TEST_PROMPT_BODY, "system": TEST_SIGNATURE}]
    with patch.object(execution_accessors, "resolve_provider_for", return_value="openai"), \
         patch.object(batch_tracker, "_existing_offload_batch", return_value=None), \
         patch.object(submit, "submit_chat_tasks", return_value={"batch_id": TEST_SIGNATURE}) as provider:
        outcome = batch_tracker.submit_offload(TEST_INTENT, stale, TEST_SIGNATURE, force=True)
    assert not provider.called
    assert outcome["error"]
    assert lane_queue.row_results([row_id])[row_id]["state"] == "prompt_expired"


def test_batch_submission_failure_restores_prior_states():
    from spendguard import batch_tracker, submit
    from spendguard.generate.execution import execution_accessors
    for state in ("leased", "queued_batch"):
        row_id = _expiry_proof_insert(state, TEST_OLD_DAYS)
        with patch.object(execution_accessors, "resolve_provider_for", return_value="openai"), \
             patch.object(batch_tracker, "_existing_offload_batch", return_value=None), \
             patch.object(submit, "submit_chat_tasks", side_effect=RuntimeError("provider failed")):
            outcome = batch_tracker.submit_offload(TEST_INTENT, [{"id": row_id, "task": TEST_SIGNATURE}], TEST_SIGNATURE, force=True)
        assert outcome["error"]
        assert lane_queue.row_results([row_id])[row_id]["state"] == state
        with lane_queue._queue_op() as connection:
            connection.execute("DELETE FROM lane_queue WHERE id=?", (row_id,))


def test_batch_submission_claim_survives_expiry():
    row_id = _expiry_proof_insert("leased", TEST_OLD_DAYS)
    token, rows, refused = lane_queue.claim_queue_batch_submission([row_id], TEST_INTENT)
    assert rows and not refused
    try:
        old = lane_queue._iso(lane_queue._utcnow() - datetime.timedelta(days=TEST_OLD_DAYS))
        with lane_queue._queue_op() as connection:
            connection.execute("UPDATE lane_queue SET updated_ts=? WHERE id=?", (old, row_id))
        lane_queue._expire_blocked_queue_prompts(TEST_EXPIRY_CHUNK)
        assert lane_queue.row_results([row_id])[row_id]["state"] == "batch_submitting"
        assert lane_queue.lease(1, row_ids=[row_id]) == []
    finally:
        lane_queue.release_queue_batch_submission(token)


def test_batch_submission_uses_stored_body():
    from spendguard import batch_tracker, submit
    from spendguard.generate.execution import execution_accessors
    row_id = _expiry_proof_insert("leased", TEST_OLD_DAYS)
    with patch.object(execution_accessors, "resolve_provider_for", return_value="openai"), \
         patch.object(batch_tracker, "_existing_offload_batch", return_value=None), \
         patch.object(batch_tracker, "register_batch"), \
         patch.object(submit, "submit_chat_tasks", return_value={"batch_id": TEST_SIGNATURE}) as provider:
        outcome = batch_tracker.submit_offload(TEST_INTENT, [{"id": row_id, "task": TEST_SIGNATURE}], TEST_SIGNATURE, force=True)
    assert outcome["marked"] == 1
    assert provider.call_args.args[0] == [{"custom_id": row_id, "content": TEST_PROMPT_BODY, "system": "instruction"}]
    with lane_queue._queue_op() as connection:
        connection.execute("DELETE FROM lane_queue WHERE id=?", (row_id,))


def test_batch_submission_stale_claim_restores_prior_state():
    for state in ("leased", "queued_batch"):
        row_id = _expiry_proof_insert(state, TEST_OLD_DAYS)
        token, rows, refused = lane_queue.claim_queue_batch_submission([row_id], TEST_INTENT)
        assert rows and not refused
        old = lane_queue._iso(lane_queue._utcnow() - datetime.timedelta(days=TEST_OLD_DAYS))
        with lane_queue._queue_op() as connection:
            connection.execute("UPDATE lane_queue SET batch_claim_deadline=? WHERE id=?",
                               (datetime.datetime.fromisoformat(old).timestamp(), row_id))
        lane_queue.reclaim_expired_leases()
        assert lane_queue.row_results([row_id])[row_id]["state"] == state
        lane_queue.release_queue_batch_submission(token)
        with lane_queue._queue_op() as connection:
            connection.execute("DELETE FROM lane_queue WHERE id=?", (row_id,))


def test_expired_row_is_excluded_from_batch_retry_selector():
    row_id = _expiry_proof_insert("gate_blocked", TEST_OLD_DAYS)
    with lane_queue._queue_op() as connection:
        connection.execute("UPDATE lane_queue SET batch_handle=? WHERE id=?", (TEST_SIGNATURE, row_id))
    lane_queue._expire_blocked_queue_prompts(TEST_EXPIRY_CHUNK)
    assert all(row["id"] != row_id for row in lane_queue.batched_rows(TEST_SIGNATURE))


def test_batch_collection_does_not_revive_expired_row():
    from spendguard.store.call_corpus import call_corpus_accessors

    row_id = _expiry_proof_insert("queued_batch", TEST_OLD_DAYS)
    with lane_queue._queue_op() as connection:
        connection.execute("UPDATE lane_queue SET batch_handle=? WHERE id=?", (TEST_SIGNATURE, row_id))

    def expire_during_collection(*_args):
        with lane_queue._queue_op() as connection:
            connection.execute("UPDATE lane_queue SET state='gate_blocked' WHERE id=?", (row_id,))
        lane_queue._expire_blocked_queue_prompts(TEST_EXPIRY_CHUNK)
        return {"results": {str(row_id): TEST_PROMPT_BODY}, "failed": {}, "not_ready": []}

    with patch.object(call_corpus_accessors, "resolve_collect_chat_tasks", side_effect=expire_during_collection):
        result = lane_queue.collect_batched()
    assert result["collected"] == 0
    assert any(error.get("row") == row_id for error in result["collect_errors"])
    assert lane_queue.row_results([row_id])[row_id]["state"] == "prompt_expired"


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    raise SystemExit(run_pytest_style(globals()))
