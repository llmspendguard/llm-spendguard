"""A retained retry only constrains later lease intents for its conversation."""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

if not os.environ.get("INDEPENDENT_REPLAY_TEST_HOME"):
    isolated = tempfile.mkdtemp(prefix="independent-replay-test-")
    os.environ["INDEPENDENT_REPLAY_TEST_HOME"] = isolated
    os.environ["SPENDGUARD_HOME"] = isolated
    os.execv(sys.executable, [sys.executable, *sys.argv])
align_test_startup_home(prefix=__name__)

from spendguard.store.money_ledger.ledger import SpendLedger
from spendguard.store.money_ledger.ledger_deadletter import drain_spend_deadletter_events
from spendguard.store.money_ledger import ledger_deadletter
from spendguard.store.money_ledger.ledger_writer import append_spend_deadletter_event
from spendguard.manage import token_operations

INDEPENDENT_REPLAY_HOME = Path(os.environ["INDEPENDENT_REPLAY_TEST_HOME"])
INDEPENDENT_REPLAY_CHARGE = {"provider": "fixture", "model": "fixture", "kind": "fixture", "cost": "0.017"}
INDEPENDENT_REPLAY_GAP = {"realtime_log_gap": {"reason": "fixture"}}
INDEPENDENT_REPLAY_LEASE_TEMPLATE = {"action": "settle", "worker_pid": 1, "worker_birth": 1.0,
                                     "worker_version": "fixture"}
INDEPENDENT_REPLAY_LARGE_ROW_COUNT = 34000
INDEPENDENT_REPLAY_OUTCOME_MAX_BYTES = 1024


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


def test_independent_replay_gap_lease_charge_and_crash_before_shrink():
    spool = INDEPENDENT_REPLAY_HOME / "gap-first.jsonl"
    for row in (INDEPENDENT_REPLAY_GAP, independent_replay_lease("conversation-a"), INDEPENDENT_REPLAY_CHARGE):
        append_spend_deadletter_event(spool, row)
    before = independent_replay_ledger_count()
    with patch.object(token_operations, "apply_codex_session_lease_event") as apply_lease:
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
        assert apply_lease.call_count == 2
    assert independent_replay_ledger_count() == before + 1
    assert [json.loads(line) for line in spool.read_text().splitlines()] == [INDEPENDENT_REPLAY_GAP]


def test_independent_replay_one_conversation_waits_without_blocking_another():
    spool = INDEPENDENT_REPLAY_HOME / "two-conversations.jsonl"
    blocked = {**independent_replay_lease("conversation-b"), "retry_attempts": 3}
    for row in (blocked, independent_replay_lease("conversation-b", "release"),
                independent_replay_lease("conversation-c"), INDEPENDENT_REPLAY_CHARGE):
        append_spend_deadletter_event(spool, row)
    with patch.object(token_operations, "apply_codex_session_lease_event") as apply_lease:
        report = drain_spend_deadletter_events([spool])
    assert report["committed"] == 2 and report["retained"] == 2, report
    assert apply_lease.call_count == 1
    assert apply_lease.call_args.args[0]["thread_id"] == "conversation-c"
    assert [json.loads(line)["codex_session_lease"]["thread_id"] for line in spool.read_text().splitlines()] == [
        "conversation-b", "conversation-b"]


def test_independent_replay_undecodable_middle_does_not_hold_later_rows():
    spool = INDEPENDENT_REPLAY_HOME / "undecodable-middle.jsonl"
    append_spend_deadletter_event(spool, independent_replay_lease("conversation-d"))
    with spool.open("ab") as stream:
        stream.write(b"{invalid\n")
    append_spend_deadletter_event(spool, independent_replay_lease("conversation-e"))
    with patch.object(token_operations, "apply_codex_session_lease_event") as apply_lease:
        report = drain_spend_deadletter_events([spool])
    assert report["committed"] == 2 and report["retained"] == 1, report
    assert apply_lease.call_count == 2
    assert spool.read_bytes() == b"{invalid\n"


def test_independent_replay_large_spool_drains_in_steps_with_small_outcomes():
    spool = INDEPENDENT_REPLAY_HOME / "large.jsonl"
    from spendguard.store.money_ledger.ledger_writer import append_locked_spend_deadletter_event, locked_spend_deadletter_path
    with locked_spend_deadletter_path(spool) as locked:
        with patch("spendguard.store.money_ledger.ledger_writer.os.fsync"):
            for index in range(INDEPENDENT_REPLAY_LARGE_ROW_COUNT):
                append_locked_spend_deadletter_event(locked, independent_replay_lease(f"conversation-{index}"))
    with patch.object(token_operations, "apply_codex_session_lease_event") as apply_lease:
        while True:
            report = drain_spend_deadletter_events([spool])
            if report["committed"] == 0:
                break
        assert apply_lease.call_count == INDEPENDENT_REPLAY_LARGE_ROW_COUNT
    assert spool.read_bytes() == b""
    outcomes = spool.with_name(spool.name + ".outcomes.jsonl")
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
    outcomes = spool.with_name(spool.name + ledger_deadletter.LEDGER_DEADLETTER_OUTCOME_SUFFIX)
    retained = [json.loads(line) for line in outcomes.read_text().splitlines() if json.loads(line)["outcome"] == "retained"]
    assert len(retained) == 1
    assert retained[0]["reasons"] == {"realtime log capture gap requires review": len(review_rows)}
    assert retained[0]["evidence_digest"]
    assert max(len(line) for line in outcomes.read_bytes().splitlines()) < INDEPENDENT_REPLAY_OUTCOME_MAX_BYTES


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    raise SystemExit(run_pytest_style(globals()))
