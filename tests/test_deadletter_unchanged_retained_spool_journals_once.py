"""Retained deadletter evidence produces durable, non-redundant outcomes."""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

if not os.environ.get("DEADLETTER_ONCE_TEST_HOME"):
    isolated = tempfile.mkdtemp(prefix="deadletter-once-test-")
    os.environ["DEADLETTER_ONCE_TEST_HOME"] = isolated
    os.environ["SPENDGUARD_HOME"] = isolated
    os.execv(sys.executable, [sys.executable, *sys.argv])
align_test_startup_home(prefix=__name__)

from spendguard.store.money_ledger.ledger_deadletter import (
    LEDGER_DEADLETTER_OUTCOME_SUFFIX, append_spend_deadletter_event, drain_spend_deadletter_events,
)
from spendguard.store.money_ledger.ledger_deadletter_outcomes import (
    LEDGER_OUTCOME_TAIL_CHUNK_BYTES,
    read_spend_deadletter_outcome_tail,
)

DEADLETTER_ONCE_DRAINS = 5
DEADLETTER_ONCE_SPOOL_NAME = "retained-once.jsonl"
DEADLETTER_CHANGED_SPOOL_NAME = "retained-changed.jsonl"
DEADLETTER_MISSING_JOURNAL_SPOOL_NAME = "retained-missing-journal.jsonl"
DEADLETTER_DAMAGED_SPOOL_NAME = "retained-damaged-journal.jsonl"
DEADLETTER_RECOVERED_SPOOL_NAME = "retained-with-recovery.jsonl"
DEADLETTER_TAIL_FILE_NAME = "journal-tail-boundaries.jsonl"
DEADLETTER_ONCE_INITIAL_LINES = ['{"realtime_log_gap": true}\n', '{"realtime_log_gap": true, "detail": "first"}\n']
DEADLETTER_ONCE_CHANGED_LINES = [DEADLETTER_ONCE_INITIAL_LINES[0], '{"realtime_log_gap": true, "detail": "changed"}\n']
DEADLETTER_ONCE_PARTIAL = b'{"partial":'
DEADLETTER_ONCE_LEGACY = b'{"outcome": "retained"}\n'
DEADLETTER_REPLAY_ROW = {"provider": "offline-replay-provider", "model": "offline-replay-model",
                         "kind": "realtime", "cost": "0.017", "intent": "offline:replay",
                         "project": "offline-replay-project"}


def deadletter_once_review_rows(spool):
    review = spool.with_name(spool.name + ".review.jsonl")
    return [json.loads(line)["row"] for line in review.read_text().splitlines()]


def test_deadletter_unchanged_retained_spool_once_preserves_inode_and_bytes():
    spool = Path(os.environ["DEADLETTER_ONCE_TEST_HOME"]) / DEADLETTER_ONCE_SPOOL_NAME
    journal = spool.with_name(spool.name + LEDGER_DEADLETTER_OUTCOME_SUFFIX)
    spool.write_text("".join(DEADLETTER_ONCE_INITIAL_LINES))
    original_bytes = spool.read_bytes()
    expected_reasons = None
    for _ in range(DEADLETTER_ONCE_DRAINS):
        report = drain_spend_deadletter_events(paths=[spool])
        assert report["errors"] == [] and report["retained"] == (
            len(DEADLETTER_ONCE_INITIAL_LINES) if expected_reasons is None else 0)
        if expected_reasons is None:
            expected_reasons = report["retained_reasons"]
        assert report["retained_reasons"] == (expected_reasons if report["retained"] else {})
        assert spool.read_bytes() == b""
        assert deadletter_once_review_rows(spool) == DEADLETTER_ONCE_INITIAL_LINES
    assert original_bytes == "".join(DEADLETTER_ONCE_INITIAL_LINES).encode()
    assert not journal.exists()


def test_deadletter_changed_retained_row_journals_once_more():
    spool = Path(os.environ["DEADLETTER_ONCE_TEST_HOME"]) / DEADLETTER_CHANGED_SPOOL_NAME
    journal = spool.with_name(spool.name + LEDGER_DEADLETTER_OUTCOME_SUFFIX)
    spool.write_text("".join(DEADLETTER_ONCE_INITIAL_LINES))
    initial_report = drain_spend_deadletter_events(paths=[spool])
    spool.write_text("".join(DEADLETTER_ONCE_CHANGED_LINES))
    for _ in range(DEADLETTER_ONCE_DRAINS):
        report = drain_spend_deadletter_events(paths=[spool])
        assert report["errors"] == [] and report["retained"] in (0, len(DEADLETTER_ONCE_CHANGED_LINES))
        assert spool.read_text() == ""
    assert deadletter_once_review_rows(spool) == [*DEADLETTER_ONCE_INITIAL_LINES, *DEADLETTER_ONCE_CHANGED_LINES]
    assert not journal.exists()


def test_deadletter_missing_journal_is_recreated():
    spool = Path(os.environ["DEADLETTER_ONCE_TEST_HOME"]) / DEADLETTER_MISSING_JOURNAL_SPOOL_NAME
    journal = spool.with_name(spool.name + LEDGER_DEADLETTER_OUTCOME_SUFFIX)
    spool.write_text("".join(DEADLETTER_ONCE_CHANGED_LINES) + json.dumps(DEADLETTER_REPLAY_ROW) + "\n")
    drain_spend_deadletter_events(paths=[spool])
    journal.unlink()
    spool.write_text(json.dumps({**DEADLETTER_REPLAY_ROW, "intent": "another-replay"}) + "\n")
    drain_spend_deadletter_events(paths=[spool])
    assert len(journal.read_text().splitlines()) == 1
    assert spool.read_text() == ""
    assert deadletter_once_review_rows(spool) == DEADLETTER_ONCE_CHANGED_LINES


def test_deadletter_damaged_tail_journals_then_stops():
    spool = Path(os.environ["DEADLETTER_ONCE_TEST_HOME"]) / DEADLETTER_DAMAGED_SPOOL_NAME
    journal = spool.with_name(spool.name + LEDGER_DEADLETTER_OUTCOME_SUFFIX)
    spool.write_text("".join(DEADLETTER_ONCE_CHANGED_LINES) + json.dumps(DEADLETTER_REPLAY_ROW) + "\n")
    drain_spend_deadletter_events(paths=[spool])
    for damaged_tail in (DEADLETTER_ONCE_PARTIAL, DEADLETTER_ONCE_LEGACY):
        with journal.open("ab") as output:
            output.write(damaged_tail)
        before = journal.read_bytes()
        spool.write_text(json.dumps({**DEADLETTER_REPLAY_ROW, "intent": repr(damaged_tail)}) + "\n")
        drain_spend_deadletter_events(paths=[spool])
        after = journal.read_bytes()
        assert after.startswith(before + b"\n" if damaged_tail == DEADLETTER_ONCE_PARTIAL else before)
        assert len(after) > len(before)
        assert spool.read_text() == ""
        drain_spend_deadletter_events(paths=[spool])
        assert journal.read_bytes() == after
        assert deadletter_once_review_rows(spool) == DEADLETTER_ONCE_CHANGED_LINES


def test_deadletter_replay_journals_recovered_and_retained_rows():
    spool = Path(os.environ["DEADLETTER_ONCE_TEST_HOME"]) / DEADLETTER_RECOVERED_SPOOL_NAME
    journal = spool.with_name(spool.name + LEDGER_DEADLETTER_OUTCOME_SUFFIX)
    spool.write_text(DEADLETTER_ONCE_INITIAL_LINES[0] + json.dumps(DEADLETTER_REPLAY_ROW) + "\n" + DEADLETTER_ONCE_INITIAL_LINES[1])
    report = drain_spend_deadletter_events(paths=[spool])
    assert report["errors"] == [] and report["committed"] == 1
    assert spool.read_text() == ""
    assert deadletter_once_review_rows(spool) == DEADLETTER_ONCE_INITIAL_LINES
    records = [json.loads(line) for line in journal.read_text().splitlines()]
    assert any(record["outcome"] == "recovered" and record["count"] == 1 for record in records)


def test_deadletter_outcome_tail_chunk_boundaries():
    path = Path(os.environ["DEADLETTER_ONCE_TEST_HOME"]) / DEADLETTER_TAIL_FILE_NAME
    chunk = LEDGER_OUTCOME_TAIL_CHUNK_BYTES
    for contents, expected in ((b"x" * chunk, b"x" * chunk),
                               (b"prefix\n" + b"x" * (chunk - 1) + b"\n", b"x" * (chunk - 1) + b"\n"),
                               (b"x", b"x"),
                               (b"prefix\n" + b"x" * (chunk * 3) + b"\n", b"x" * (chunk * 3) + b"\n")):
        path.write_bytes(contents)
        assert read_spend_deadletter_outcome_tail(path) == expected


def test_deadletter_append_separates_torn_tail(tmp_path):
    spool = tmp_path / DEADLETTER_DAMAGED_SPOOL_NAME
    spool.write_bytes(DEADLETTER_ONCE_PARTIAL)
    append_spend_deadletter_event(spool, {"event": DEADLETTER_REPLAY_ROW})
    lines = spool.read_bytes().splitlines()
    assert lines[0] == DEADLETTER_ONCE_PARTIAL
    assert json.loads(lines[1]) == {"event": DEADLETTER_REPLAY_ROW}


def test_deadletter_lease_failure_retains_later_records(tmp_path):
    spool = tmp_path / DEADLETTER_RECOVERED_SPOOL_NAME
    first = {"codex_session_lease": {"action": "hold", "thread_id": "fixture-conversation"}}
    second = {"codex_session_lease": {"action": "settle", "thread_id": "fixture-conversation"}}
    append_spend_deadletter_event(spool, first)
    append_spend_deadletter_event(spool, second)
    with patch("spendguard.manage.token_operations.apply_codex_session_lease_event",
               side_effect=RuntimeError("lease unavailable"), create=True) as apply_lease:
        report = drain_spend_deadletter_events([spool])
    assert report["errors"] and report["committed"] == 0
    assert apply_lease.call_count == 1
    assert apply_lease.call_args.args[0] == second["codex_session_lease"]
    assert report["superseded"] == 1
    retained = [json.loads(line) for line in spool.read_text().splitlines()]
    assert len(retained) == 1
    assert retained[0]["codex_session_lease"] == second["codex_session_lease"]
    assert retained[0]["retry_attempts"] == 1


def test_deadletter_unreadable_predecessor_allows_independent_lease_replay(tmp_path):
    spool = tmp_path / DEADLETTER_DAMAGED_SPOOL_NAME
    spool.write_bytes(DEADLETTER_ONCE_PARTIAL)
    lease = {"codex_session_lease": {"action": "hold"}}
    append_spend_deadletter_event(spool, lease)
    with patch("spendguard.manage.token_operations.apply_codex_session_lease_event", create=True) as apply_lease:
        report = drain_spend_deadletter_events([spool])
        assert report["retained"] == 1 and report["committed"] == 1
        assert spool.read_bytes() == b""
        assert deadletter_once_review_rows(spool) == [DEADLETTER_ONCE_PARTIAL.decode() + "\n"]
        assert apply_lease.call_count == 1
        assert apply_lease.call_args.args[0] == lease["codex_session_lease"]


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    raise SystemExit(run_pytest_style(globals()))
