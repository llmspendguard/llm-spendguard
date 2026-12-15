"""Offline proofs for acknowledgement, durable outcomes and coalesced submitters."""
import contextlib
import concurrent.futures
import threading
import datetime
import io
import json
import os
import sqlite3

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-collection-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")

from _queue_gated_fixture import install_queue_fixture_gates  # noqa: E402
from spendguard import lane_queue as queue  # noqa: E402
from spendguard import lane_balance  # noqa: E402
from spendguard.interface import cli, mcp_server  # noqa: E402
from spendguard.manage.routing import routing_accessors  # noqa: E402

install_queue_fixture_gates(queue)

INFLIGHT_PROOF_TIMEOUT_SECONDS = 10
INFLIGHT_PROOF_SUBMITTERS = 2
INFLIGHT_PROOF_EXECUTIONS = 1


def prove_storm_offload_failure_collection():
    """A returned terminal offload failure releases its durable row."""
    from spendguard import batch_tracker
    from spendguard.manage.token_operations import storm_submit

    original_enqueue, original_offload = queue.enqueue_queue_claims, batch_tracker.submit_offload
    captured = []

    def enqueue_final_failure(*args, **kwargs):
        ids = original_enqueue(*args, **kwargs)
        captured.extend(claim["id"] for claim in ids)
        with queue._queue_op() as conn:
            conn.executemany("UPDATE lane_queue SET max_attempts=1 WHERE id=?", [(claim["id"],) for claim in ids])
            conn.commit()
        return ids

    queue.enqueue_queue_claims = enqueue_final_failure
    batch_tracker.submit_offload = lambda *args, **kwargs: {"error": "offline failure"}
    try:
        results = storm_submit.durable_batch_executor("offline", "storm-failure")([("item", "prompt")])
        assert results["item"]["error"] == "offload: offline failure"
        queue.acknowledge_collected_results([results["item"]["_queue_claim"]])
        assert queue.queue_row_status(captured[0])["source"] == "outcome"
        assert captured[0] not in queue.row_results(captured)
    finally:
        queue.enqueue_queue_claims, batch_tracker.submit_offload = original_enqueue, original_offload


def prove_storm_coalesced_claims():
    """Two batch submitters reuse one uncollected result, without another offload."""
    from spendguard import batch_tracker
    from spendguard.manage.token_operations import storm_submit

    original_claim = queue.enqueue_queue_claims("storm-coalescence", ["shared prompt"], _dedup_model="offline")[0]
    rid = original_claim["id"]
    assert [row["id"] for row in queue.lease(1)] == [rid]
    assert queue.settle(rid, {"text": "shared result"})
    original = batch_tracker.submit_offload
    def unexpected_offload(*args, **kwargs):
        raise AssertionError("coalesced task was submitted again")
    batch_tracker.submit_offload = unexpected_offload
    try:
        results = storm_submit.durable_batch_executor("offline", "storm-coalescence")(
            [("one", "shared prompt"), ("two", "shared prompt")])
        assert results["one"]["text"] == results["two"]["text"] == "shared result"
        assert queue.queue_row_status(rid)["disposition"] == "done"
        assert queue.row_results([rid])[rid]["result"]["text"] == results["one"]["text"]
        queue.acknowledge_collected_results([results["one"]["_queue_claim"], results["two"]["_queue_claim"]])
        assert queue.row_results([rid])[rid]["result"]["text"] == "shared result"
        queue.acknowledge_collected_results([original_claim])
        assert rid not in queue.row_results([rid])
    finally:
        batch_tracker.submit_offload = original


def prove_storm_waits_for_other_worker():
    """Two overlapping callers share one execution and retain both claims."""
    from spendguard import batch_tracker
    from spendguard.manage.token_operations import storm_submit

    started, joined = threading.Event(), threading.Event()
    original_offload, original_collect, original_enqueue = (
        batch_tracker.submit_offload, queue.collect_batched, queue.enqueue_queue_claims)
    executions, submissions = [], []

    def record_overlapping_enqueue(*args, **kwargs):
        handles = original_enqueue(*args, **kwargs)
        submissions.append(handles)
        if len(submissions) == INFLIGHT_PROOF_SUBMITTERS:
            joined.set()
        return handles

    def execute_inflight_once(intent, rows, model):
        executions.extend(row["id"] for row in rows)
        started.set()
        assert joined.wait(INFLIGHT_PROOF_TIMEOUT_SECONDS)
        for row in rows:
            assert queue.settle(row["id"], {"text": "other worker result"})
        return {"batch_id": "offline"}

    batch_tracker.submit_offload = execute_inflight_once
    queue.collect_batched = lambda **kwargs: None
    queue.enqueue_queue_claims = record_overlapping_enqueue
    try:
        execute = storm_submit.durable_batch_executor("offline", "storm-leased", poll_interval_s=0)
        with concurrent.futures.ThreadPoolExecutor(max_workers=INFLIGHT_PROOF_SUBMITTERS) as pool:
            first = pool.submit(execute, [("first", "leased prompt")])
            assert started.wait(INFLIGHT_PROOF_TIMEOUT_SECONDS)
            second = pool.submit(execute, [("second", "leased prompt")])
            first_result = first.result(timeout=INFLIGHT_PROOF_TIMEOUT_SECONDS)["first"]
            second_result = second.result(timeout=INFLIGHT_PROOF_TIMEOUT_SECONDS)["second"]
        assert len(executions) == INFLIGHT_PROOF_EXECUTIONS
        assert submissions[0][0]["id"] == submissions[1][0]["id"] == executions[0]
        assert first_result["text"] == second_result["text"] == "other worker result"
        queue.acknowledge_collected_results([first_result["_queue_claim"]])
        assert queue.row_results(executions)[executions[0]]["result"]["text"] == second_result["text"]
        with queue._queue_op() as connection:
            assert not connection.execute("SELECT id FROM lane_queue_outcome WHERE id=?", (executions[0],)).fetchone()
        queue.acknowledge_collected_results([second_result["_queue_claim"]])
        assert executions[0] not in queue.row_results(executions)
        with queue._queue_op() as connection:
            assert connection.execute("SELECT submitters_served FROM lane_queue_outcome WHERE id=?",
                                      (executions[0],)).fetchone() == (INFLIGHT_PROOF_SUBMITTERS,)
    finally:
        batch_tracker.submit_offload, queue.collect_batched, queue.enqueue_queue_claims = (
            original_offload, original_collect, original_enqueue)


def prove_storm_duplicate_batch_offloads_once():
    """Duplicate prompts in a cohort produce one batch row and two returned results."""
    from spendguard import batch_tracker
    from spendguard.manage.token_operations import storm_submit

    original = batch_tracker.submit_offload
    calls = []
    def settle_single_offload(intent, rows, model):
        calls.append(rows)
        for row in rows:
            assert queue.settle(row["id"], {"text": "one execution"})
        return {"batch_id": "offline"}
    batch_tracker.submit_offload = settle_single_offload
    try:
        result = storm_submit.durable_batch_executor("offline", "storm-duplicate")(
            [("one", "same prompt"), ("two", "same prompt")])
        assert sum(len(batch) for batch in calls) == 1
        assert result["one"]["text"] == result["two"]["text"] == "one execution"
        queue.acknowledge_collected_results([result["one"]["_queue_claim"], result["two"]["_queue_claim"]])
        assert calls[0][0]["id"] not in queue.row_results([calls[0][0]["id"]])
    finally:
        batch_tracker.submit_offload = original


def prove_sync_submit_collection():
    """The submitter receives the result before its compact outcome replaces the body."""
    intent = "sync-collection-proof"
    task = "sync private prompt"
    system = "sync private system"
    answer = "sync private result"
    calls = []
    original = lane_balance.bulk_delegate

    def offline_sync_result(tasks, intent, **kwargs):
        calls.append(list(tasks))
        return [{"text": answer, "lane": "offline"} for _ in tasks]

    routing_accessors.set_bulk_delegate_resolver(offline_sync_result)
    try:
        result = queue.submit(intent, [task], system=system, wait=True)
        row_id = result["queued"][0]
        assert result["results"][0]["text"] == answer and calls == [[task]]
        with queue._queue_op() as conn:
            assert not conn.execute("SELECT id FROM lane_queue WHERE id=?", (row_id,)).fetchone()
            columns = [row[1] for row in conn.execute("PRAGMA table_info(lane_queue_outcome)")]
            outcome = dict(zip(columns, conn.execute("SELECT * FROM lane_queue_outcome WHERE id=?", (row_id,)).fetchone()))
            assert outcome["disposition"] == "done" and outcome["submitters_served"] == 1
            assert all(secret not in str(outcome) for secret in (task, system, answer))
        previous_resubmissions = queue.queue_depth()["resubmitted_enqueues"]
        repeated = queue.submit(intent, [task], system=system, wait=True)
        assert repeated["queued"][0] != row_id and repeated["results"][0]["text"] == answer
        assert calls == [[task], [task]]
        assert queue.queue_row_status(repeated["queued"][0])["disposition"] == "done"
        assert queue.queue_depth()["resubmitted_enqueues"] == previous_resubmissions
    finally:
        routing_accessors.set_bulk_delegate_resolver(original)


def prove_sync_submit_runs_independently_of_finished():
    """A synchronous submitter runs independently of an uncollected completed row."""
    intent = "sync-finished-coalescing-proof"
    task = "sync coalesced task"
    answer = "existing answer"
    original_claim = queue.enqueue_queue_claims(intent, [task])[0]
    row_id = original_claim["id"]
    assert [row["id"] for row in queue.lease(1)] == [row_id]
    assert queue.settle(row_id, {"text": answer, "lane": "offline"})
    calls = []
    original = lane_balance.bulk_delegate

    def unexpected_sync_execution(tasks, intent, **kwargs):
        calls.append(list(tasks))
        return [{"text": "unexpected second execution", "lane": "offline"} for _ in tasks]

    routing_accessors.set_bulk_delegate_resolver(unexpected_sync_execution)
    try:
        receipt = queue.submit(intent, [task], wait=True)
        assert receipt["queued"][0] != row_id
        assert receipt["results"][0]["text"] == "unexpected second execution" and calls == [[task]]
        assert queue.row_results([row_id])[row_id]["result"]["text"] == answer
        queue.acknowledge_collected_results([original_claim])
        assert row_id not in queue.row_results([row_id])
    finally:
        routing_accessors.set_bulk_delegate_resolver(original)


def prove_queue_collection_handoff():
    intent = "collection-proof"
    task = "private prompt"
    answer = "private result"
    system = "private system"
    first_claim = queue.enqueue_queue_claims(intent, [task], system=system)[0]
    first = first_claim["id"]
    second_claim = queue.enqueue_queue_claims(intent, [task], system=system)[0]
    second = second_claim["id"]
    assert second == first  # C3 pending
    assert [row["id"] for row in queue.lease(1)] == [first]
    third_claim = queue.enqueue_queue_claims(intent, [task], system=system)[0]
    third = third_claim["id"]
    assert third == first  # C3 leased
    assert queue.settle(first, {"text": answer, "lane": "offline"})
    fourth_claim = queue.enqueue_queue_claims(intent, [task], system=system)[0]
    fourth = fourth_claim["id"]
    assert fourth == first  # finished but still owed
    assert queue.row_results([first])[first]["result"]["text"] == answer
    # C2 and C9: reopening and all three status readers are non-destructive.
    with sqlite3.connect(queue.config.lane_queue_db_path()) as reopened:
        assert reopened.execute("SELECT task FROM lane_queue WHERE id=?", (first,)).fetchone() == (task,)
    assert queue.queue_row_status(first)["disposition"] == "done"
    assert mcp_server.capability_dispatch_state_operation({"id": first})["disposition"] == "done"
    with contextlib.redirect_stdout(io.StringIO()) as output:
        assert cli.cli_core_dispatch(["--id", str(first), "--json"], "dispatch", []) == 0
    assert json.loads(output.getvalue())["disposition"] == "done"
    assert queue.row_results([first])[first]["result"]["text"] == answer
    # C8: each coalesced claim must be acknowledged separately, including a late submitter.
    queue.acknowledge_collected_results([first_claim])
    assert queue.row_results([first])[first]["result"]["text"] == answer
    queue.acknowledge_collected_results([second_claim])
    assert queue.row_results([first])[first]["result"]["text"] == answer
    queue.acknowledge_collected_results([third_claim])
    assert queue.row_results([first])[first]["result"]["text"] == answer
    queue.acknowledge_collected_results([fourth_claim])
    assert first not in queue.row_results([first])
    with queue._queue_op() as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(lane_queue_outcome)")]
        outcome = dict(zip(columns, conn.execute("SELECT * FROM lane_queue_outcome WHERE id=?", (first,)).fetchone()))
        assert {"task", "prompt", "system", "result"}.isdisjoint(columns)
        assert all(secret not in str(outcome) for secret in (task, system, answer))
        assert outcome["submitters_served"] == 4  # C1/C8
    # C7: all surfaces fall back to the compact record.
    assert queue.queue_row_status(first)["disposition"] == "done"
    assert mcp_server.capability_dispatch_state_operation({"id": first})["disposition"] == "done"
    with contextlib.redirect_stdout(io.StringIO()) as output:
        assert cli.cli_core_dispatch(["--id", str(first), "--json"], "dispatch", []) == 0
    assert json.loads(output.getvalue())["disposition"] == "done"
    # C4: after collection the same task is new work; metric increments.
    again_claim = queue.enqueue_queue_claims(intent, [task], system=system)[0]
    again = again_claim["id"]
    assert again != first
    assert [row["id"] for row in queue.lease(1)] == [again]
    assert queue.settle(again, {"text": answer, "lane": "offline"})
    depth = queue.queue_depth()
    assert depth["resubmitted_enqueues"] >= 1 and depth["total_enqueues"] >= depth["resubmitted_enqueues"]
    # C6: abort deletion after outcome insert; neither write commits.
    with queue._queue_op() as conn:
        conn.execute("CREATE TRIGGER reject_collection_delete BEFORE DELETE ON lane_queue "
                     "BEGIN SELECT RAISE(ABORT, 'injected'); END")
        conn.commit()
    try:
        queue.acknowledge_collected_results([again_claim])
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("injected deletion failure did not propagate")
    with queue._queue_op() as conn:
        assert conn.execute("SELECT id FROM lane_queue WHERE id=?", (again,)).fetchone()
        assert not conn.execute("SELECT id FROM lane_queue_outcome WHERE id=?", (again,)).fetchone()
        conn.execute("DROP TRIGGER reject_collection_delete")
        conn.commit()
    queue.acknowledge_collected_results([again_claim])
    # C5: failed outcome retains a countable reason.
    failed_claim = queue.enqueue_queue_claims("collection-failure", ["failed task"], max_attempts=1)[0]
    failed = failed_claim["id"]
    assert [row["id"] for row in queue.lease(1)] == [failed]
    assert queue.settle(failed, {"error": "payload_rejected", "outcome": "payload_rejected"})
    status = queue.queue_row_status(failed)
    assert status["disposition"] == "failed" and status["reason"]
    queue.acknowledge_collected_results([failed_claim])
    assert queue.queue_row_status(failed)["reason_count"] >= 1
    print("OK test_queue_collection_handoff: C1-C9")


def prove_queue_outcome_retention():
    """The existing retention purge expires compact outcomes using the injected clock."""
    retention_claim = queue.enqueue_queue_claims("outcome-retention", ["retention task"])[0]
    row_id = retention_claim["id"]
    assert [row["id"] for row in queue.lease(1)] == [row_id]
    assert queue.settle(row_id, {"text": "retention result"})
    queue.acknowledge_collected_results([retention_claim])
    original_clock = queue._utcnow
    queue._utcnow = lambda: original_clock() + datetime.timedelta(days=2)
    try:
        result = queue.purge(retain_days=1)
        assert not result.get("error"), result
        with queue._queue_op() as conn:
            assert not conn.execute("SELECT id FROM lane_queue_outcome WHERE id=?", (row_id,)).fetchone()
    finally:
        queue._utcnow = original_clock


if __name__ == "__main__":
    prove_storm_offload_failure_collection()
    prove_storm_coalesced_claims()
    prove_storm_waits_for_other_worker()
    prove_storm_duplicate_batch_offloads_once()
    prove_sync_submit_collection()
    prove_sync_submit_runs_independently_of_finished()
    prove_queue_collection_handoff()
    prove_queue_outcome_retention()
