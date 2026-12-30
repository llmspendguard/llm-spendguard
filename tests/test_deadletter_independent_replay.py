"""A retained retry only constrains later lease intents for its conversation."""
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

if not os.environ.get("INDEPENDENT_REPLAY_TEST_HOME"):
    isolated = tempfile.mkdtemp(prefix="independent-replay-test-")
    os.environ["INDEPENDENT_REPLAY_TEST_HOME"] = isolated
    os.environ["SPENDGUARD_HOME"] = isolated
    os.execv(sys.executable, [sys.executable, *sys.argv])
align_test_startup_home(prefix=__name__)

from spendguard.store.configuration import config
from spendguard.store.money_ledger.ledger import SpendLedger
from spendguard.store.money_ledger.ledger_deadletter import drain_spend_deadletter_events
from spendguard.store.money_ledger import ledger_deadletter
from spendguard.store.money_ledger.ledger_writer import append_spend_deadletter_event
from spendguard.manage import token_operations
from _deadletter_test_limits import one_row_deadletter_steps, use_unhurried_ledger_writes

use_unhurried_ledger_writes()

INDEPENDENT_REPLAY_HOME = Path(os.environ["INDEPENDENT_REPLAY_TEST_HOME"])
INDEPENDENT_REPLAY_CHARGE = {"provider": "fixture", "model": "fixture", "kind": "fixture", "cost": "0.017"}
INDEPENDENT_REPLAY_GAP = {"realtime_log_gap": {"reason": "fixture"}}
INDEPENDENT_REPLAY_LEASE_TEMPLATE = {"action": "settle", "worker_pid": 1, "worker_birth": 1.0,
                                     "worker_version": "fixture"}
INDEPENDENT_REPLAY_LARGE_ROW_COUNT = 34000
INDEPENDENT_REPLAY_SHORT_STEP_REVIEW_COUNT = 20
INDEPENDENT_REPLAY_OUTCOME_MAX_BYTES = 1024
INDEPENDENT_REPLAY_SLOW_READ_S = 1.0
INDEPENDENT_REPLAY_CLOCK_TICK_S = 0.001


def independent_replay_lease(conversation, action="settle"):
    return {"codex_session_lease": {**INDEPENDENT_REPLAY_LEASE_TEMPLATE,
                                     "thread_id": conversation, "action": action}}


def independent_replay_ledger_count():
    ledger = SpendLedger()
    try:
        return ledger.count_events()
    finally:
        if ledger._conn is not None:
            ledger._conn.close()


def independent_replay_handoff_outcome_path(spool):
    return spool.with_name(spool.name + ledger_deadletter.LEDGER_DEADLETTER_OUTCOME_SUFFIX)


def independent_replay_review_rows(spool):
    review = spool.with_name(spool.name + ".review.jsonl")
    return [json.loads(line)["row"] for line in review.read_text().splitlines()]


def independent_replay_mock_apply_into(seen):
    def apply_replayed_intents(event=None, *, batch_events=None):
        if batch_events is not None:
            seen.extend(batch_events)
            return [None] * len(batch_events)
        seen.append(event)
    return apply_replayed_intents


def test_independent_replay_gap_lease_charge_and_crash_before_shrink():
    spool = INDEPENDENT_REPLAY_HOME / "gap-first.jsonl"
    for row in (INDEPENDENT_REPLAY_GAP, independent_replay_lease("conversation-a"), INDEPENDENT_REPLAY_CHARGE):
        append_spend_deadletter_event(spool, row)
    before = independent_replay_ledger_count()
    applied = []
    with patch.object(token_operations, "apply_codex_session_lease_event",
                      side_effect=independent_replay_mock_apply_into(applied)):
        with patch.object(ledger_deadletter, "replace_spend_deadletter_spool", side_effect=OSError("fixture crash")):
            try:
                drain_spend_deadletter_events([spool])
            except OSError:
                pass
            else:
                raise AssertionError("expected a post-commit spool replacement failure")
        assert independent_replay_ledger_count() == before + 1
        report = drain_spend_deadletter_events([spool])
        assert report["retained"] == 1 and report["committed"] == 2, report
        assert len(applied) == 2
    assert independent_replay_ledger_count() == before + 1
    assert spool.read_text() == ""
    assert [json.loads(row) for row in independent_replay_review_rows(spool)] == [INDEPENDENT_REPLAY_GAP]


def test_independent_replay_supersedes_old_conversation_intent_without_blocking_another():
    spool = INDEPENDENT_REPLAY_HOME / "two-conversations.jsonl"
    blocked = {**independent_replay_lease("conversation-b"), "retry_attempts": 3}
    for row in (blocked, independent_replay_lease("conversation-b", "release"),
                independent_replay_lease("conversation-c"), INDEPENDENT_REPLAY_CHARGE):
        append_spend_deadletter_event(spool, row)
    applied = []
    with patch.object(token_operations, "apply_codex_session_lease_event",
                      side_effect=independent_replay_mock_apply_into(applied)):
        report = drain_spend_deadletter_events([spool])
    assert report["committed"] == 3 and report["retained"] == 0 and report["superseded"] == 1, report
    assert [event["thread_id"] for event in applied] == ["conversation-b", "conversation-c"]
    assert spool.read_text() == ""


def test_independent_replay_undecodable_middle_does_not_hold_later_rows():
    spool = INDEPENDENT_REPLAY_HOME / "undecodable-middle.jsonl"
    append_spend_deadletter_event(spool, independent_replay_lease("conversation-d"))
    with spool.open("ab") as stream:
        stream.write(b"{invalid\n")
    append_spend_deadletter_event(spool, independent_replay_lease("conversation-e"))
    applied = []
    with patch.object(token_operations, "apply_codex_session_lease_event",
                      side_effect=independent_replay_mock_apply_into(applied)):
        report = drain_spend_deadletter_events([spool])
    assert report["committed"] == 2 and report["retained"] == 1, report
    assert len(applied) == 2
    assert spool.read_bytes() == b""
    assert independent_replay_review_rows(spool) == ["{invalid\n"]


def test_independent_replay_large_spool_drains_in_steps_with_small_outcomes():
    spool = INDEPENDENT_REPLAY_HOME / "large.jsonl"
    from spendguard.store.money_ledger.ledger_writer import append_locked_spend_deadletter_event, locked_spend_deadletter_path
    with locked_spend_deadletter_path(spool) as locked:
        with patch("spendguard.store.money_ledger.ledger_writer.os.fsync"):
            for index in range(INDEPENDENT_REPLAY_LARGE_ROW_COUNT):
                append_locked_spend_deadletter_event(locked, independent_replay_lease(f"conversation-{index}"))
    applied = []
    with patch.object(token_operations, "apply_codex_session_lease_event",
                      side_effect=independent_replay_mock_apply_into(applied)):
        while True:
            report = drain_spend_deadletter_events([spool])
            if report["committed"] == 0:
                break
        assert len(applied) == INDEPENDENT_REPLAY_LARGE_ROW_COUNT
    assert spool.read_bytes() == b""
    outcomes = independent_replay_handoff_outcome_path(spool)
    assert max(len(line) for line in outcomes.read_bytes().splitlines()) < INDEPENDENT_REPLAY_OUTCOME_MAX_BYTES


def test_independent_replay_outcome_line_tracks_one_change_behind_many_reviews():
    spool = INDEPENDENT_REPLAY_HOME / "reviews-before-lease.jsonl"
    review_rows = range(INDEPENDENT_REPLAY_LARGE_ROW_COUNT)
    from spendguard.store.money_ledger.ledger_writer import append_locked_spend_deadletter_event, locked_spend_deadletter_path
    with locked_spend_deadletter_path(spool) as locked:
        with patch("spendguard.store.money_ledger.ledger_writer.os.fsync"):
            for _ in review_rows:
                append_locked_spend_deadletter_event(locked, INDEPENDENT_REPLAY_GAP)
            append_locked_spend_deadletter_event(locked, independent_replay_lease("reviewed-conversation"))
    with patch.object(token_operations, "apply_codex_session_lease_event") as apply_lease:
        report = drain_spend_deadletter_events([spool])
    assert report["committed"] == 1 and report["retained"] == len(review_rows), report
    apply_lease.assert_called_once()
    outcomes = independent_replay_handoff_outcome_path(spool)
    retained = independent_replay_review_rows(spool)
    assert len(retained) == len(review_rows)
    assert all(json.loads(row) == INDEPENDENT_REPLAY_GAP for row in retained)
    assert max(len(line) for line in outcomes.read_bytes().splitlines()) < INDEPENDENT_REPLAY_OUTCOME_MAX_BYTES


def test_independent_replay_reaches_a_lease_behind_reviews_in_one_row_steps():
    spool = INDEPENDENT_REPLAY_HOME / "reviews-in-one-row-steps.jsonl"
    for _ in range(INDEPENDENT_REPLAY_SHORT_STEP_REVIEW_COUNT):
        append_spend_deadletter_event(spool, INDEPENDENT_REPLAY_GAP)
    append_spend_deadletter_event(spool, independent_replay_lease("behind-short-steps"))
    applied = []
    with patch.object(token_operations, "apply_codex_session_lease_event",
                      side_effect=independent_replay_mock_apply_into(applied)), one_row_deadletter_steps():
        report = drain_spend_deadletter_events([spool])
    assert [event["thread_id"] for event in applied] == ["behind-short-steps"]
    assert report["committed"] == 1 and report["retained"] == INDEPENDENT_REPLAY_SHORT_STEP_REVIEW_COUNT, report
    assert spool.read_bytes() == b""
    assert len(independent_replay_review_rows(spool)) == INDEPENDENT_REPLAY_SHORT_STEP_REVIEW_COUNT


def independent_replay_failing_apply_into(seen, failing):
    accept = independent_replay_mock_apply_into(seen)

    def apply_or_fail(event=None, *, batch_events=None):
        def attempt(one):
            if one["thread_id"] in failing:
                failing[one["thread_id"]] += 1
                return OSError("fixture disturbance")
            accept(one)
            return None
        if batch_events is not None:
            return [attempt(one) for one in batch_events]
        failure = attempt(event)
        if failure is not None:
            raise failure
    return apply_or_fail


def test_independent_replay_tries_a_failing_entry_once_per_catchup_in_one_row_steps():
    spool = INDEPENDENT_REPLAY_HOME / "failing-first.jsonl"
    failing = {"fails-1": 0, "fails-2": 0}
    for conversation in ("fails-1", "fails-2", "works-1", "works-2"):
        append_spend_deadletter_event(spool, independent_replay_lease(conversation))
    applied = []
    with patch.object(token_operations, "apply_codex_session_lease_event",
                      side_effect=independent_replay_failing_apply_into(applied, failing)), \
            one_row_deadletter_steps():
        report = drain_spend_deadletter_events([spool])
        assert failing == {"fails-1": 1, "fails-2": 1}
        assert [event["thread_id"] for event in applied] == ["works-1", "works-2"]
        assert report["committed"] == 2 and report["retained"] == 2, report
        assert [json.loads(line)["retry_attempts"] for line in spool.read_text().splitlines()] == [1, 1]
        failing.clear()
        assert drain_spend_deadletter_events([spool])["committed"] == 2
    assert spool.read_text() == ""


def test_independent_replay_ends_when_review_rows_cannot_leave_a_temporary_list():
    spool = INDEPENDENT_REPLAY_HOME / "temporary-list.jsonl"
    for _ in range(2):
        append_spend_deadletter_event(spool, INDEPENDENT_REPLAY_GAP)
    append_spend_deadletter_event(spool, independent_replay_lease("behind-temporary-reviews"))
    applied = []
    steps = []
    original_stage = ledger_deadletter.stage_and_commit_spend_deadletters

    def counted_stage(*stage_arguments):
        steps.append(stage_arguments)
        assert len(steps) <= INDEPENDENT_REPLAY_SHORT_STEP_REVIEW_COUNT, "the catch-up does not end"
        return original_stage(*stage_arguments)

    with patch.object(token_operations, "apply_codex_session_lease_event",
                      side_effect=independent_replay_mock_apply_into(applied)), \
            patch("spendguard.manage.admission.admission_accessors.resolve_spend_event_retry_spool_durability",
                  return_value=False), \
            patch.object(ledger_deadletter, "lock_durable_promotion_targets", return_value=((), ())), \
            patch.object(ledger_deadletter, "stage_and_commit_spend_deadletters", side_effect=counted_stage), \
            one_row_deadletter_steps():
        drain_spend_deadletter_events([spool])
    assert [event["thread_id"] for event in applied] == ["behind-temporary-reviews"]
    assert [json.loads(line) for line in spool.read_text().splitlines()] == [INDEPENDENT_REPLAY_GAP] * 2


class SlowSpoolReadClock:
    """A clock on which reading the list takes far longer than the work time of one step."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        self.now += INDEPENDENT_REPLAY_CLOCK_TICK_S
        return self.now

    def slow_read(self, spool, original_read=ledger_deadletter.read_spend_deadletter_lines):
        self.now += INDEPENDENT_REPLAY_SLOW_READ_S
        return original_read(spool)


def test_independent_replay_slow_list_reads_do_not_cut_a_step_to_one_row():
    spool = INDEPENDENT_REPLAY_HOME / "slow-reads.jsonl"
    for index in range(INDEPENDENT_REPLAY_SHORT_STEP_REVIEW_COUNT):
        append_spend_deadletter_event(spool, independent_replay_lease(f"slow-read-{index}"))
    clock = SlowSpoolReadClock()
    applied = []
    assert INDEPENDENT_REPLAY_SLOW_READ_S > config.LEDGER_DEADLETTER_STEP_WORK_S
    with patch.object(token_operations, "apply_codex_session_lease_event",
                      side_effect=independent_replay_mock_apply_into(applied)), \
            patch.object(ledger_deadletter, "time", SimpleNamespace(**{**vars(time), "monotonic": clock.monotonic})), \
            patch.object(ledger_deadletter, "read_spend_deadletter_lines", side_effect=clock.slow_read) as reads:
        report = drain_spend_deadletter_events([spool])
    assert report["committed"] == len(applied) == INDEPENDENT_REPLAY_SHORT_STEP_REVIEW_COUNT, report
    assert reads.call_count == 1, f"the whole list was read {reads.call_count} times for {len(applied)} rows"


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    raise SystemExit(run_pytest_style(globals()))
