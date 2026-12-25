"""A direct call's queue record ends as done or failed; nothing else may ever pick it up and run it."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-direct-call-record-")
import sys
import traceback
from unittest.mock import patch

from _queue_gated_fixture import install_queue_fixture_gates
from spendguard.generate.execution import adapters
from spendguard.manage.token_operations import lane_queue

install_queue_fixture_gates(lane_queue)

PAST_INSTANT = "2000-01-01T00:00:00+00:00"
FIXTURE_MODEL = "openai:gpt-fixture"
STALE_SIGNATURE = "never-proved-signature"


class FixtureLedgerFailure(Exception):
    """Stands in for a ledger error raised under a direct call."""


def clear_direct_call_fixture_queue():
    with lane_queue._queue_op() as connection:
        connection.execute("DELETE FROM lane_queue")
        connection.commit()


def read_direct_call_fixture_rows(intent):
    with lane_queue._queue_op() as connection:
        return connection.execute("SELECT state,terminal_reason,gate_sig,task FROM lane_queue WHERE intent=? ORDER BY id",
                                  (intent,)).fetchall()


def expire_direct_call_fixture_leases(intent):
    with lane_queue._queue_op() as connection:
        connection.execute("UPDATE lane_queue SET lease_until=? WHERE intent=?", (PAST_INSTANT, intent))
        connection.commit()


def insert_blocked_fixture_row(intent, signature, updated_ts=None):
    stamp = updated_ts or lane_queue._iso(lane_queue._utcnow())
    with lane_queue._queue_op() as connection:
        row_id = connection.execute(
            "INSERT INTO lane_queue(intent,task,state,gate_sig,terminal_reason,attempts,max_attempts,created_ts,updated_ts)"
            " VALUES(?,?,'gate_blocked',?,'gate_blocked',1,3,?,?)", (intent, "body", signature, stamp, stamp)).lastrowid
        connection.commit()
        return row_id


def drain_direct_call_fixture_queue(run_tasks):
    quiet = {"queue_planner_tick": 0, "queue_planner_poll": 0}
    with patch.object(lane_queue.routing_accessors, "resolve_bulk_delegate", side_effect=run_tasks), \
         patch.object(lane_queue, "_qcfg", side_effect=lambda name, default: quiet.get(name, default)):
        return lane_queue.drain(batch=10, idle_rounds=1, idle_sleep=0, max_iters=5)


def refuse_any_drained_task(*_args, **_kwargs):
    raise AssertionError("a direct-call record reached the drainer")


def make_direct_fixture_call(intent, **guarded):
    with patch.object(adapters, "_route_through_queue_enabled", return_value=True), \
         patch.object(adapters, "_call_guarded", **guarded):
        return adapters.call(FIXTURE_MODEL, "prompt", intent=intent, base_fallback=False)


def test_direct_call_that_raises_fails_its_record_with_the_error_class():
    clear_direct_call_fixture_queue()
    try:
        make_direct_fixture_call("raising", side_effect=FixtureLedgerFailure("ledger unavailable"))
    except FixtureLedgerFailure:
        pass
    else:
        raise AssertionError("the caller did not receive its own error")
    [(state, reason, _, _)] = read_direct_call_fixture_rows("raising")
    assert (state, reason) == ("failed", "direct_call_failed:FixtureLedgerFailure"), (state, reason)


def test_direct_call_with_an_unclassified_error_result_fails_its_record():
    clear_direct_call_fixture_queue()
    make_direct_fixture_call("unclassified", return_value={"text": None, "error": "no answer",
                                                           "error_type": "FixtureLedgerFailure"})
    [(state, reason, _, _)] = read_direct_call_fixture_rows("unclassified")
    assert (state, reason) == ("failed", "direct_call_failed:FixtureLedgerFailure"), (state, reason)


def test_successful_direct_call_closes_its_record_as_done():
    clear_direct_call_fixture_queue()
    make_direct_fixture_call("answered", return_value={"text": "answer"})
    assert [row[0] for row in read_direct_call_fixture_rows("answered")] == ["done"]


def test_expired_direct_call_record_fails_because_its_owner_is_gone():
    clear_direct_call_fixture_queue()
    lane_queue.record_open("abandoned", "prompt")
    expire_direct_call_fixture_leases("abandoned")
    lane_queue.reclaim_expired_leases()
    [(state, reason, _, _)] = read_direct_call_fixture_rows("abandoned")
    assert (state, reason) == ("failed", "direct_call_owner_gone"), (state, reason)
    assert lane_queue.lease(1) == []


def test_saturated_direct_call_record_is_failed_not_parked():
    clear_direct_call_fixture_queue()
    row_id = lane_queue.record_open("saturated", "prompt")
    lane_queue.record_close(row_id, {"error": "no slot", "reason": "dispatch_saturated"})
    [(state, reason, _, _)] = read_direct_call_fixture_rows("saturated")
    assert (state, reason) == ("failed", "direct_call_failed:dispatch_saturated"), (state, reason)


def test_summary_states_the_real_reason_and_offers_recovery_only_for_signed_work():
    clear_direct_call_fixture_queue()
    insert_blocked_fixture_row("mixed", None)
    insert_blocked_fixture_row("mixed", STALE_SIGNATURE)
    lane_queue.record_open("running", "prompt")
    groups = {group.get("reason"): group for group in lane_queue.queue_gate_blocked_summary()}
    assert set(groups) == {"no gate signature: direct-call record", "never estimated or tested"}, groups
    assert all(group["intent"] == "mixed" and group["count"] == 1 for group in groups.values()), groups
    for reason, recoverable in (("no gate signature: direct-call record", False), ("never estimated or tested", True)):
        output = "\n".join(lane_queue._queue_gate_warning_lines_for_groups([groups[reason]]))
        assert reason in output and "gate unavailable" not in output, output
        assert ("reauthorize_queue_intent" in output) == recoverable, output
    unexplained = lane_queue._queue_gate_warning_lines_for_groups([{"intent": "mixed", "count": 1, "oldest_ts": None}])
    assert "gate unavailable" in unexplained[0]


def test_reauthorizing_an_intent_never_releases_its_direct_call_records():
    clear_direct_call_fixture_queue()
    lane_queue.enqueue("mixed", "signed work")             # the fixture proves and binds this intent's signature
    [(_, _, signature, _)] = read_direct_call_fixture_rows("mixed")
    insert_blocked_fixture_row("mixed", None)
    insert_blocked_fixture_row("mixed", signature)
    assert lane_queue.reauthorize_queue_intent("mixed", signature) == 1
    assert [(row[0], row[2]) for row in read_direct_call_fixture_rows("mixed")] == [
        ("pending", signature), ("gate_blocked", None), ("pending", signature)]


def test_existing_blocked_direct_call_records_still_expire_under_retention():
    clear_direct_call_fixture_queue()
    insert_blocked_fixture_row("earlier", None, updated_ts=PAST_INSTANT)
    insert_blocked_fixture_row("earlier", None)
    [group] = lane_queue.queue_gate_blocked_summary()
    assert (group["count"], group["reason"]) == (2, "no gate signature: direct-call record"), group
    lane_queue._expire_blocked_queue_prompts(10)
    assert [(row[0], row[3]) for row in read_direct_call_fixture_rows("earlier")] == [
        ("prompt_expired", None), ("gate_blocked", "body")]


def test_signed_queued_work_still_reclaims_and_drains():
    clear_direct_call_fixture_queue()
    row_id = lane_queue.enqueue("signed", "task")
    assert [row["id"] for row in lane_queue.lease(1)] == [row_id]
    expire_direct_call_fixture_leases("signed")
    assert lane_queue.reclaim_expired_leases() == {"reclaimed_to_pending": 1, "failed_exhausted": 0}
    assert [row[0] for row in read_direct_call_fixture_rows("signed")] == ["pending"]
    lane_queue.record_open("abandoned", "prompt")
    expire_direct_call_fixture_leases("abandoned")
    result = drain_direct_call_fixture_queue(lambda tasks, intent, **_options: (
        [{"text": "answer", "lane": "plan"} for _ in tasks] if intent == "signed" else refuse_any_drained_task()))
    assert result["done"] == 1 and not result.get("gate_blocked"), result
    assert [row[0] for row in read_direct_call_fixture_rows("signed")] == ["done"]
    assert [row[0] for row in read_direct_call_fixture_rows("abandoned")] == ["failed"]


if __name__ == "__main__":
    failures = 0
    for case in (test_direct_call_that_raises_fails_its_record_with_the_error_class,
                 test_direct_call_with_an_unclassified_error_result_fails_its_record,
                 test_successful_direct_call_closes_its_record_as_done,
                 test_expired_direct_call_record_fails_because_its_owner_is_gone,
                 test_saturated_direct_call_record_is_failed_not_parked,
                 test_summary_states_the_real_reason_and_offers_recovery_only_for_signed_work,
                 test_reauthorizing_an_intent_never_releases_its_direct_call_records,
                 test_existing_blocked_direct_call_records_still_expire_under_retention,
                 test_signed_queued_work_still_reclaims_and_drains):
        try:
            case()
            print("PASS", case.__name__)
        except Exception:
            failures += 1
            traceback.print_exc()
            print("FAILED", case.__name__)
    sys.exit(1 if failures else 0)
