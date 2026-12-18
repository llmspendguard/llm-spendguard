"""Regressions for the caller hand-off and the branch-point lease."""
import ast
import inspect
import os
import threading

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-handoff-boundary-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")

from _queue_gated_fixture import install_queue_fixture_gates  # noqa: E402
from spendguard.manage.token_operations import lane_queue, lane_queue_collection, storm_submit  # noqa: E402

install_queue_fixture_gates(lane_queue)

HANDOFF_PROOF_WAIT_SECONDS = 10
HANDOFF_OUTER_TIMEOUT_SECONDS = 0.2
MERGE_BASE_SYNC_STATEMENTS = 6
MERGE_BASE_STORM_STATEMENTS = 7
STORM_ADDITIONAL_COLLECTION_STATEMENTS = 4
# The acknowledgement reads the claim/result, inserts the outcome and deletes
# the row; its SELECT protects the acknowledged snapshot against a retry race.
ACKNOWLEDGEMENT_STATEMENTS = 3


def prove_sync_statement_count():
    from contextlib import contextmanager
    statements = []
    original_op = lane_queue._queue_op
    original_delegate = lane_queue.routing_accessors.resolve_bulk_delegate
    with original_op():
        pass
    @contextmanager
    def trace_queue_operation():
        with original_op() as connection:
            connection.set_trace_callback(statements.append)
            try:
                yield connection
            finally:
                connection.set_trace_callback(None)
    lane_queue._queue_op = trace_queue_operation
    lane_queue.routing_accessors.resolve_bulk_delegate = lambda tasks, *args, **kwargs: [{"text": task} for task in tasks]
    try:
        receipt = lane_queue.submit("statement-count", ["fresh task"])
        assert receipt["results"] == [{"text": "fresh task"}]
    finally:
        lane_queue._queue_op = original_op
        lane_queue.routing_accessors.resolve_bulk_delegate = original_delegate
    operations = [statement for statement in statements if statement.split()[0].upper() not in {"BEGIN", "COMMIT", "ROLLBACK"}]
    assert not any(statement.lstrip().upper().startswith(("PRAGMA", "CREATE", "ALTER")) for statement in operations), operations
    assert len(operations) == MERGE_BASE_SYNC_STATEMENTS + ACKNOWLEDGEMENT_STATEMENTS, operations


def prove_storm_statement_count():
    from contextlib import contextmanager
    statements = []
    original_op = lane_queue._queue_op
    with original_op():
        pass
    @contextmanager
    def trace_storm_queue_operation():
        with original_op() as connection:
            connection.set_trace_callback(statements.append)
            try:
                yield connection
            finally:
                connection.set_trace_callback(None)
    def settle_storm_offline(intent, rows, model):
        for row in rows:
            assert lane_queue.settle(row["id"], {"text": row["task"]})
        return {"batch_id": "offline"}
    lane_queue._queue_op = trace_storm_queue_operation
    try:
        result = lane_queue_collection.run_coalesced_storm_batch(
            lane_queue, [("id", "fresh task")], "storm-statement-count", "offline", 0, 1,
            settle_storm_offline, lambda model: None)
        assert result["id"]["text"] == "fresh task"
        lane_queue_collection.collect_queue_manifest_results(lane_queue, [result["id"]["_queue_claim"]])
    finally:
        lane_queue._queue_op = original_op
    operations = [statement for statement in statements if statement.split()[0].upper() not in {"BEGIN", "COMMIT", "ROLLBACK"}]
    assert len(operations) == MERGE_BASE_STORM_STATEMENTS + STORM_ADDITIONAL_COLLECTION_STATEMENTS, operations


def prove_sync_acknowledgement_is_last():
    tree = ast.parse(inspect.getsource(lane_queue_collection.submit_coalesced_queue_results))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    assert any(getattr(node.func, "attr", None) == "acknowledge_collected_results"
               and any(keyword.arg == "include_results" for keyword in node.keywords) for node in calls)
    assert not any(getattr(node.func, "attr", None) == "row_results" for node in calls)


def prove_bookkeeping_cannot_settle_unrelated_pending_task():
    intent, task = "bookkeeping-system-isolation", "task"
    pending = lane_queue.enqueue_queue_claims(intent, [task], system=None)[0]
    row_id = lane_queue.record_open(intent, task)
    assert row_id != pending["id"]
    assert lane_queue.settle(row_id, {"text": "bookkeeping result"})
    assert lane_queue.row_results([pending["id"]])[pending["id"]]["state"] == "pending"


def prove_handoff_reads_the_acknowledged_retry_result():
    claim = lane_queue.enqueue_queue_claims("handoff-retry-race", ["task"], max_attempts=1)[0]
    row_id = claim["id"]
    leases = lane_queue.lease(1, row_ids=[row_id])
    assert leases
    lease = leases[0]
    assert lane_queue.settle(row_id, {"error": "offload failure"},
                             worker=lease["worker"], lease_until=lease["lease_until"])
    original = lane_queue.acknowledge_collected_results
    def retry_before_ack(handles, **kwargs):
        with lane_queue._queue_op() as connection:
            connection.execute("UPDATE lane_queue SET state='pending' WHERE id=?", (row_id,))
            connection.commit()
        retry_lease = lane_queue.lease(1, row_ids=[row_id])[0]
        assert lane_queue.settle(row_id, {"text": "retry succeeded"},
                                 worker=retry_lease["worker"], lease_until=retry_lease["lease_until"])
        return original(handles, **kwargs)
    lane_queue.acknowledge_collected_results = retry_before_ack
    try:
        result = lane_queue_collection.collect_queue_manifest_results(lane_queue, [claim])
        assert result[row_id]["result"].get("text") == "retry succeeded", result
    finally:
        lane_queue.acknowledge_collected_results = original


def prove_sync_lease_uses_queue_default():
    calls = []
    original = lane_queue.lease
    lane_queue.lease = lambda *args, **kwargs: calls.append(kwargs) or []
    try:
        lane_queue_collection.claim_coalesced_queue_rows(lane_queue, [1], ["task"], None)
    finally:
        lane_queue.lease = original
    assert calls[0].get("lease_s") is None, calls


def prove_sync_unsettled_claims_are_not_acknowledged():
    original_settle = lane_queue.settle
    original_enqueue = lane_queue._enqueue_leased
    original_delegate = lane_queue.routing_accessors.resolve_bulk_delegate
    original_ack = lane_queue.acknowledge_collected_results
    acknowledgements = []
    try:
        for failure in (True, False):
            result = {"error": "retryable"} if not failure else {"text": "produced"}
            retained = {"text": "previously stored result"}
            def enqueue_with_retained_result(*args, stored=retained, **kwargs):
                import json
                claims = original_enqueue(*args, **kwargs)
                with lane_queue._queue_op() as connection:
                    connection.execute("UPDATE lane_queue SET result_payload=? WHERE id=?",
                                       (json.dumps(stored), claims[0]["id"]))
                    connection.commit()
                return claims
            lane_queue._enqueue_leased = enqueue_with_retained_result if failure else original_enqueue
            lane_queue.routing_accessors.resolve_bulk_delegate = lambda *args, outcome=result, **kwargs: [outcome]
            lane_queue.settle = (lambda *args, **kwargs: False) if failure else original_settle
            def capture_acknowledgements(claims, **kwargs):
                responses = original_ack(claims, **kwargs)
                acknowledgements.extend(item for item in responses if item["reason"] == "acknowledged")
                return responses
            lane_queue.acknowledge_collected_results = capture_acknowledgements
            receipt = lane_queue.submit(f"unsettled-{failure}", ["task"])
            rid = receipt["queued"][0]
            assert receipt["results"] == [result]
            with lane_queue._queue_op() as connection:
                outcome = connection.execute("SELECT disposition FROM lane_queue_outcome WHERE id=?", (rid,)).fetchone()
            if failure:
                row = lane_queue.row_results([rid])[rid]
                assert row["state"] == "leased"
                assert row["result"] == retained
                assert not acknowledgements
                assert outcome is None
            else:
                assert rid not in lane_queue.row_results([rid])
                assert outcome == ("failed",)
                assert [item["id"] for item in acknowledgements] == [rid]
    finally:
        lane_queue.settle = original_settle
        lane_queue._enqueue_leased = original_enqueue
        lane_queue.routing_accessors.resolve_bulk_delegate = original_delegate
        lane_queue.acknowledge_collected_results = original_ack


def prove_storm_outer_timeout_retains_late_completion():
    from spendguard import batch_tracker
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    ids, workers = [], []
    original_submit, original_rate = batch_tracker.submit_offload, storm_submit.sustainable_rate_per_s
    original_provider = storm_submit._execution_accessors.resolve_provider_for
    original_coalescer = storm_submit.StormCoalescer

    class TimeoutProofCoalescer:
        def __init__(self, *, execute_batch, **kwargs):
            self.execute_batch = execute_batch

        def submit_all(self, tasks):
            from concurrent.futures import Future
            future = Future()
            def run_worker():
                future.set_result(self.execute_batch([("item", tasks[0])])["item"])
            self.worker = threading.Thread(target=run_worker)
            self.worker.start()
            workers.append(self.worker)
            assert started.wait(HANDOFF_PROOF_WAIT_SECONDS)
            return [future]

        def close(self, wait=False):
            pass

    def delayed_offload(intent, rows, model):
        ids.extend(row["id"] for row in rows)
        started.set()
        assert release.wait(HANDOFF_PROOF_WAIT_SECONDS)
        for row in rows:
            lane_queue.settle(row["id"], {"text": "late"})
        finished.set()
        return {"batch_id": "offline"}

    batch_tracker.submit_offload = delayed_offload
    storm_submit.StormCoalescer = TimeoutProofCoalescer
    storm_submit.sustainable_rate_per_s = lambda *args: 1
    storm_submit._execution_accessors.resolve_provider_for = lambda model: "openai"
    try:
        result = storm_submit.submit_storm(["task"], "boundary-storm", "offline",
            execute_batch=storm_submit.durable_batch_executor("offline", "boundary-storm", poll_interval_s=0),
            deadline_s=0, idle_gap_s=0, max_wait_s=0, collect_timeout_s=HANDOFF_OUTER_TIMEOUT_SECONDS)
        assert started.is_set() and result[0]["served_via"] == "backpressure"
        release.set()
        assert finished.wait(HANDOFF_PROOF_WAIT_SECONDS)
        workers[0].join(HANDOFF_PROOF_WAIT_SECONDS)
        assert not workers[0].is_alive()
        assert lane_queue.row_results(ids)[ids[0]]["result"]["text"] == "late"
        with lane_queue._queue_op() as connection:
            assert not connection.execute("SELECT id FROM lane_queue_outcome WHERE id=?", (ids[0],)).fetchone()
    finally:
        release.set()
        batch_tracker.submit_offload, storm_submit.sustainable_rate_per_s = original_submit, original_rate
        storm_submit._execution_accessors.resolve_provider_for = original_provider
        storm_submit.StormCoalescer = original_coalescer


if __name__ == "__main__":
    import sys
    proofs = sys.argv[1:] or ["prove_storm_statement_count", "prove_sync_statement_count", "prove_handoff_reads_the_acknowledged_retry_result", "prove_bookkeeping_cannot_settle_unrelated_pending_task", "prove_sync_acknowledgement_is_last", "prove_sync_lease_uses_queue_default",
                              "prove_storm_outer_timeout_retains_late_completion",
                              "prove_sync_unsettled_claims_are_not_acknowledged"]
    for proof in proofs:
        globals()[proof]()
        print("PASS", proof)
