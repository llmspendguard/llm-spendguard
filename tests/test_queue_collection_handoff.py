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

    original_enqueue, original_offload = queue._enqueue_leased, batch_tracker.submit_offload
    captured = []

    def enqueue_final_failure(*args, **kwargs):
        ids = original_enqueue(*args, **kwargs)
        captured.extend(claim["id"] for claim in ids)
        with queue._queue_op() as conn:
            conn.executemany("UPDATE lane_queue SET max_attempts=1 WHERE id=?", [(claim["id"],) for claim in ids])
            conn.commit()
        return ids

    queue._enqueue_leased = enqueue_final_failure
    batch_tracker.submit_offload = lambda *args, **kwargs: {"error": "offline failure"}
    try:
        results = storm_submit.durable_batch_executor("offline", "storm-failure")([("item", "prompt")])
        assert results["item"]["error"] == "offload: offline failure"
        queue.acknowledge_collected_results([results["item"]["_queue_claim"]])
        assert queue.queue_row_status(captured[0])["source"] == "outcome"
        assert captured[0] not in queue.row_results(captured)
    finally:
        queue._enqueue_leased, batch_tracker.submit_offload = original_enqueue, original_offload


def prove_storm_independent_submissions():
    """Different system instructions cannot share a concurrent storm row."""
    from spendguard import batch_tracker
    from spendguard.manage.token_operations import storm_submit

    barrier = threading.Barrier(INFLIGHT_PROOF_SUBMITTERS)
    context = threading.local()
    rows_seen = {}
    original = (batch_tracker.submit_offload, storm_submit.StormCoalescer,
                storm_submit.sustainable_rate_per_s, storm_submit._execution_accessors.resolve_provider_for)

    def settle_own_rows(intent, rows, model):
        instruction = context.instruction
        rows_seen[instruction] = [row["id"] for row in rows]
        barrier.wait(timeout=INFLIGHT_PROOF_TIMEOUT_SECONDS)
        for row in rows:
            assert queue.settle(row["id"], {"text": instruction})
        return {"batch_id": "offline"}

    class IndependentStormProofCoalescer:
        def __init__(self, execute_batch, **kwargs):
            self.execute_batch = execute_batch
        def submit_all(self, tasks):
            result = self.execute_batch(list(enumerate(tasks)))
            futures = []
            for index in range(len(tasks)):
                future = concurrent.futures.Future()
                future.set_result(result[index])
                futures.append(future)
            return futures
        def close(self, wait):
            pass

    def submit_instruction(instruction):
        context.instruction = instruction
        executor = storm_submit.durable_batch_executor("offline", "storm-independent", poll_interval_s=0,
                                                       max_poll_s=INFLIGHT_PROOF_TIMEOUT_SECONDS)
        return storm_submit.submit_storm(["same task"], "storm-independent", "offline",
                                         system=instruction, execute_batch=executor)

    batch_tracker.submit_offload = settle_own_rows
    storm_submit.StormCoalescer = IndependentStormProofCoalescer
    storm_submit.sustainable_rate_per_s = lambda *args: 1
    storm_submit._execution_accessors.resolve_provider_for = lambda model: "offline"
    instructions = ("system X", "system Y")
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=INFLIGHT_PROOF_SUBMITTERS) as pool:
            futures = [pool.submit(submit_instruction, instruction) for instruction in instructions]
            results = [future.result(timeout=INFLIGHT_PROOF_TIMEOUT_SECONDS) for future in futures]
        assert len({rows_seen[instruction][0] for instruction in instructions}) == INFLIGHT_PROOF_SUBMITTERS
        assert [result[0]["text"] for result in results] == list(instructions)
    finally:
        (batch_tracker.submit_offload, storm_submit.StormCoalescer,
         storm_submit.sustainable_rate_per_s, storm_submit._execution_accessors.resolve_provider_for) = original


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
    leased = queue.lease(1)
    assert [row["id"] for row in leased] == [row_id]
    assert queue.settle(leased[0]["id"], {"text": answer, "lane": "offline"})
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
    leased = queue.lease(1)
    assert [row["id"] for row in leased] == [first]
    third_claim = queue.enqueue_queue_claims(intent, [task], system=system)[0]
    third = third_claim["id"]
    assert third == first  # C3 leased
    assert queue.settle(leased[0]["id"], {"text": answer, "lane": "offline"})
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
    leased = queue.lease(1)
    assert [row["id"] for row in leased] == [again]
    assert queue.settle(leased[0]["id"], {"text": answer, "lane": "offline"})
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
    leased = queue.lease(1)
    assert [row["id"] for row in leased] == [failed]
    assert queue.settle(leased[0]["id"], {"error": "payload_rejected", "outcome": "payload_rejected"})
    status = queue.queue_row_status(failed)
    assert status["disposition"] == "failed" and status["reason"]
    queue.acknowledge_collected_results([failed_claim])
    assert queue.queue_row_status(failed)["reason_count"] >= 1
    print("OK test_queue_collection_handoff: C1-C9")


def prove_queue_outcome_retention():
    """The existing retention purge expires compact outcomes using the injected clock."""
    retention_claim = queue.enqueue_queue_claims("outcome-retention", ["retention task"])[0]
    row_id = retention_claim["id"]
    leased = queue.lease(1)
    assert [row["id"] for row in leased] == [row_id]
    assert queue.settle(leased[0]["id"], {"text": "retention result"})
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
    prove_storm_independent_submissions()
    prove_sync_submit_collection()
    prove_sync_submit_runs_independently_of_finished()
    prove_queue_collection_handoff()
    prove_queue_outcome_retention()
