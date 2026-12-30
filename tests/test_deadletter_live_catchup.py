"""Catch-up exclusion and live lease durability under a busy retry spool."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-deadletter-live-catchup-")

import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from spendguard import config
from spendguard.manage import token_operations
from spendguard.manage.token_operations import delegate_jobs
from spendguard.store.money_ledger import ledger_deadletter
from spendguard.store.money_ledger.ledger_writer import (
    append_spend_deadletter_event, locked_spend_deadletter_path,
)
from spendguard.store.money_ledger.ledger import SpendLedger
from spendguard.store.money_ledger import ledger as ledger_module
from spendguard.store.money_ledger.ledger_writer import (
    spend_deadletter_side_paths, LEDGER_DEADLETTER_SIDE_COORD_SUFFIX,
    LEDGER_DEADLETTER_LOCK_SUFFIX, LEDGER_DEADLETTER_SIDE_SUFFIX,
    LEDGER_DEADLETTER_SIDE_SEQUENCE_WIDTH,
)
from _deadletter_test_limits import (EVENT_THAT_MUST_COME_WAIT_S, use_unhurried_deadletter_steps,
                                     use_unhurried_ledger_writes)

use_unhurried_deadletter_steps()
use_unhurried_ledger_writes()

EVENT_WAIT_SECONDS = EVENT_THAT_MUST_COME_WAIT_S
LEASE_WORKER_PID = 37
LEASE_WORKER_BIRTH = 1.0
LEASE_WORKER_VERSION = "fixture"
HANDOFF_TEST_MAX_STEP_ROWS = 1


def lease_intent_for_catchup(thread_id, action):
    return {"action": action, "thread_id": thread_id, "worker_pid": LEASE_WORKER_PID,
            "worker_birth": LEASE_WORKER_BIRTH, "worker_version": LEASE_WORKER_VERSION}


def test_deadletter_only_one_catchup_owner_enters_replay():
    entered = threading.Event()
    release = threading.Event()
    contender_done = threading.Event()
    reports = []
    spool = Path(config.HOME) / "owner-retry.jsonl"
    append_spend_deadletter_event(spool, {"realtime_log_gap": {"reason": "fixture"}})

    def held_replay(paths, locks, failed_lines):
        entered.set()
        assert release.wait(EVENT_WAIT_SECONDS)
        return {"committed": 0, "retained": 1, "promoted": 0, "errors": [], "retained_reasons": {}}

    def contender():
        reports.append(ledger_deadletter.drain_spend_deadletter_events([spool]))
        contender_done.set()

    with patch.object(ledger_deadletter, "stage_and_commit_spend_deadletters", side_effect=held_replay):
        owner = threading.Thread(target=contender)
        owner.start()
        try:
            assert entered.wait(EVENT_WAIT_SECONDS)
            second = threading.Thread(target=contender)
            second.start()
            assert contender_done.wait(EVENT_WAIT_SECONDS), "second owner waited for the active replay"
            assert reports[0].get("busy") is True, reports
        finally:
            release.set()
            owner.join(EVENT_WAIT_SECONDS)
            if "second" in locals():
                second.join(EVENT_WAIT_SECONDS)


def test_deadletter_lease_survives_main_spool_lock_held_by_another_owner():
    spool = Path(config.HOME) / "held-retry.jsonl"
    locked = threading.Event()
    release = threading.Event()
    written = threading.Event()
    failures = []
    event = lease_intent_for_catchup("held-conversation", "hold")

    def holder():
        with locked_spend_deadletter_path(spool):
            locked.set()
            assert release.wait(EVENT_WAIT_SECONDS)

    def writer():
        try:
            delegate_jobs.record_codex_session_lease_intent(event)
        except Exception as error:
            failures.append(error)
        finally:
            written.set()

    with patch.object(delegate_jobs, "codex_lease_retry_path", return_value=spool):
        owner = threading.Thread(target=holder)
        owner.start()
        try:
            assert locked.wait(EVENT_WAIT_SECONDS)
            live = threading.Thread(target=writer)
            live.start()
            assert written.wait(EVENT_WAIT_SECONDS), "live lease waited for the main spool lock"
            assert not failures, failures
        finally:
            release.set()
            owner.join(EVENT_WAIT_SECONDS)
            if "live" in locals():
                live.join(EVENT_WAIT_SECONDS)
    report = ledger_deadletter.drain_spend_deadletter_events([spool])
    assert report["committed"] == 1, report


def test_deadletter_scheduler_sees_side_only_replay_work():
    from spendguard.interface.mcp_fd_lifecycle import nonempty_spend_deadletter_retry_paths
    spool = Path(config.HOME) / "side-only-retry.jsonl"
    with locked_spend_deadletter_path(spool):
        append_spend_deadletter_event(spool, {"codex_session_lease": lease_intent_for_catchup(
            "side-only-conversation", "hold")})
    assert nonempty_spend_deadletter_retry_paths((spool,)) == (spool,)


def test_deadletter_pending_lease_search_includes_published_side_intents():
    spool = Path(config.HOME) / "pending-side-retry.jsonl"
    with locked_spend_deadletter_path(spool):
        append_spend_deadletter_event(spool, {"codex_session_lease": lease_intent_for_catchup(
            "pending-side-conversation", "hold")})
    assert delegate_jobs.pending_codex_lease_intent_for_thread(spool, "pending-side-conversation")


def test_deadletter_last_lease_intent_supersedes_prior_intent():
    spool = Path(config.HOME) / "superseded-retry.jsonl"
    for action in ("hold", "settle"):
        append_spend_deadletter_event(spool, {"codex_session_lease": lease_intent_for_catchup("one-conversation", action)})
    with patch.object(token_operations, "apply_codex_session_lease_event") as applied:
        report = ledger_deadletter.drain_spend_deadletter_events([spool])
    assert applied.call_count == 1
    assert applied.call_args.args[0]["action"] == "settle"
    assert report["superseded"] == 1, report
    outcomes = spool.with_name(spool.name + ledger_deadletter.LEDGER_DEADLETTER_OUTCOME_SUFFIX)
    assert any(json.loads(line).get("outcome") == "superseded" for line in outcomes.read_text().splitlines())


def test_deadletter_live_writer_enters_between_replay_steps():
    spool = Path(config.HOME) / "between-steps.jsonl"
    between_steps = threading.Event()
    release_next_step = threading.Event()
    written = threading.Event()
    steps = []

    def staged_step(paths, locks, failed_lines):
        locks.enter_context(locked_spend_deadletter_path(spool))
        steps.append(paths)
        if len(steps) == 1:
            return {"committed": 0, "retained": 1, "promoted": 0, "errors": [],
                    "retained_reasons": {ledger_deadletter.LEDGER_DEADLETTER_UNTOUCHED_REASON: 1}}
        return {"committed": 1, "retained": 0, "promoted": 0, "errors": [], "retained_reasons": {}}

    def pause_between_steps(_duration):
        between_steps.set()
        assert release_next_step.wait(EVENT_WAIT_SECONDS)

    with patch.object(ledger_deadletter, "stage_and_commit_spend_deadletters", side_effect=staged_step), \
         patch.object(ledger_module, "time", SimpleNamespace(**{**vars(time), "sleep": pause_between_steps})):
        owner = threading.Thread(target=lambda: ledger_deadletter.drain_spend_deadletter_events([spool]))
        owner.start()
        try:
            assert between_steps.wait(EVENT_WAIT_SECONDS)
            live = threading.Thread(target=lambda: (append_spend_deadletter_event(
                spool, {"realtime_log_gap": {"reason": "fixture"}}), written.set()))
            live.start()
            assert written.wait(EVENT_WAIT_SECONDS), "live writer could not enter between steps"
        finally:
            release_next_step.set()
            owner.join(EVENT_WAIT_SECONDS)
            if "live" in locals():
                live.join(EVENT_WAIT_SECONDS)
    assert len(steps) == 2


def test_deadletter_batch_isolates_one_bad_lease_intent():
    spool = Path(config.HOME) / "batch-failure.jsonl"
    first = lease_intent_for_catchup("valid-first", "hold")
    broken = lease_intent_for_catchup("invalid-middle", "invalid")
    last = lease_intent_for_catchup("valid-last", "hold")
    for intent in (first, broken, last):
        append_spend_deadletter_event(spool, {"codex_session_lease": intent})
    with patch.object(delegate_jobs, "apply_codex_session_lease_batch",
                      wraps=delegate_jobs.apply_codex_session_lease_batch) as batched:
        report = ledger_deadletter.drain_spend_deadletter_events([spool])
    assert batched.call_count == 1
    assert report["committed"] == 2 and report["retained"] == 1 and len(report["errors"]) == 1, report
    retained = [json.loads(line) for line in spool.read_text().splitlines()]
    assert len(retained) == 1 and retained[0]["codex_session_lease"] == broken
    with delegate_jobs._open_delegate_jobs_connection() as connection:
        actual = {row[0] for row in connection.execute("SELECT thread_id FROM delegate_codex_session_leases")}
    assert {first["thread_id"], last["thread_id"]} <= actual


def test_deadletter_charge_replays_once_after_outcome_journal_crash():
    spool = Path(config.HOME) / "outcome-crash.jsonl"
    charge = {"provider": "fixture", "model": "fixture", "kind": "fixture", "cost": "0.017"}
    append_spend_deadletter_event(spool, charge)
    ledger = SpendLedger()
    try:
        before = ledger.count_events()
    finally:
        if ledger._conn is not None:
            ledger._conn.close()
    with patch.object(ledger_deadletter, "persist_spend_deadletter_outcome",
                      side_effect=OSError("fixture crash")):
        try:
            ledger_deadletter.drain_spend_deadletter_events([spool])
        except OSError:
            pass
        else:
            raise AssertionError("outcome crash did not interrupt replay")
    assert spool.read_text().splitlines() == [json.dumps(charge)]
    report = ledger_deadletter.drain_spend_deadletter_events([spool])
    ledger = SpendLedger()
    try:
        assert ledger.count_events() == before + 1
    finally:
        if ledger._conn is not None:
            ledger._conn.close()
    assert report["committed"] == 1 and spool.read_text() == "", report


def test_deadletter_handoff_survives_crash_before_replay_and_preserves_charges():
    spool = Path(config.HOME) / "handoff-crash.jsonl"
    charges = [
        {"provider": "fixture", "model": "fixture", "kind": "fixture", "cost": "0.017",
         "dedup_key": f"handoff-charge-{index}"}
        for index in range(HANDOFF_TEST_MAX_STEP_ROWS + 1)
    ]
    for charge in charges:
        append_spend_deadletter_event(spool, charge)
    ledger = SpendLedger()
    try:
        before = ledger.count_events()
    finally:
        if ledger._conn is not None:
            ledger._conn.close()
    with patch.object(ledger_deadletter, "spend_deadletter_step_settings",
                      return_value=(ledger_deadletter.LEDGER_DEADLETTER_RETRY_LIMIT,
                                    HANDOFF_TEST_MAX_STEP_ROWS, config.LEDGER_DEADLETTER_STEP_WORK_S)), \
         patch.object(ledger_deadletter, "stage_and_commit_spend_deadletters", side_effect=OSError("fixture crash")):
        try:
            ledger_deadletter.drain_spend_deadletter_events([spool])
        except OSError:
            pass
        else:
            raise AssertionError("handoff crash did not interrupt replay")
    assert spool.read_text() == ""
    assert sum(len(side.read_text().splitlines()) for side in spend_deadletter_side_paths(spool)) == len(charges)
    with patch.object(ledger_deadletter, "spend_deadletter_step_settings",
                      return_value=(ledger_deadletter.LEDGER_DEADLETTER_RETRY_LIMIT,
                                    HANDOFF_TEST_MAX_STEP_ROWS, config.LEDGER_DEADLETTER_STEP_WORK_S)):
        report = ledger_deadletter.drain_spend_deadletter_events([spool])
    ledger = SpendLedger()
    try:
        assert ledger.count_events() == before + len(charges)
    finally:
        if ledger._conn is not None:
            ledger._conn.close()
    assert report["committed"] == len(charges) and not spend_deadletter_side_paths(spool), report


def test_deadletter_live_admission_uses_fresh_side_while_handoff_rewrites():
    spool = Path(config.HOME) / "handoff-live.jsonl"
    for index in range(HANDOFF_TEST_MAX_STEP_ROWS + 1):
        append_spend_deadletter_event(spool, {"codex_session_lease": lease_intent_for_catchup(
            f"queued-conversation-{index}", "hold")})
    assert ledger_module.handoff_spend_deadletter_backlog(
        spool, LEDGER_DEADLETTER_SIDE_COORD_SUFFIX, LEDGER_DEADLETTER_LOCK_SUFFIX,
        LEDGER_DEADLETTER_SIDE_SUFFIX, LEDGER_DEADLETTER_SIDE_SEQUENCE_WIDTH,
        HANDOFF_TEST_MAX_STEP_ROWS)
    original_side, = spend_deadletter_side_paths(spool)
    with locked_spend_deadletter_path(original_side):
        later_side = append_spend_deadletter_event(spool, {"codex_session_lease":
            lease_intent_for_catchup("live-conversation", "hold")})
    assert later_side != original_side
    assert spend_deadletter_side_paths(spool) == [original_side, later_side]


def test_deadletter_handoff_recovers_each_publish_crash_boundary():
    from spendguard.store import configuration
    phases = ("before_rename", "after_rename", "after_empty_main", "after_directory_sync")
    original_replace = os.replace
    original_touch = Path.touch
    for phase in phases:
        spool = Path(config.HOME) / f"handoff-{phase}.jsonl"
        charges = [
            {"provider": "fixture", "model": "fixture", "kind": "fixture", "cost": "0.017",
             "dedup_key": f"{phase}-charge-{index}"}
            for index in range(HANDOFF_TEST_MAX_STEP_ROWS + 1)
        ]
        for charge in charges:
            append_spend_deadletter_event(spool, charge)

        def crash_replace(source, target, *, crash_phase=phase):
            if crash_phase != "before_rename":
                original_replace(source, target)
            raise OSError("fixture crash")

        def crash_touch(source, *args, **kwargs):
            original_touch(source, *args, **kwargs)
            raise OSError("fixture crash")

        with patch.object(ledger_deadletter, "spend_deadletter_step_settings",
                          return_value=(ledger_deadletter.LEDGER_DEADLETTER_RETRY_LIMIT,
                                        HANDOFF_TEST_MAX_STEP_ROWS, config.LEDGER_DEADLETTER_STEP_WORK_S)):
            if phase in ("before_rename", "after_rename"):
                failure_patch = patch.object(ledger_module.os, "replace", side_effect=crash_replace)
            elif phase == "after_empty_main":
                failure_patch = patch.object(Path, "touch", side_effect=crash_touch, autospec=True)
            else:
                failure_patch = patch.object(configuration, "sync_published_directory",
                                             side_effect=OSError("fixture crash"))
            with failure_patch:
                try:
                    ledger_deadletter.drain_spend_deadletter_events([spool])
                except OSError:
                    pass
                else:
                    raise AssertionError(f"{phase} did not interrupt handoff")
            queued = (len(spool.read_text().splitlines()) if spool.exists() else 0)
            queued += sum(len(side.read_text().splitlines()) for side in spend_deadletter_side_paths(spool))
            assert queued == len(charges), phase
            report = ledger_deadletter.drain_spend_deadletter_events([spool])
            assert report["committed"] == len(charges), (phase, report)
            assert not spend_deadletter_side_paths(spool), phase


if __name__ == "__main__":
    test_deadletter_only_one_catchup_owner_enters_replay()
    test_deadletter_lease_survives_main_spool_lock_held_by_another_owner()
    test_deadletter_scheduler_sees_side_only_replay_work()
    test_deadletter_pending_lease_search_includes_published_side_intents()
    test_deadletter_last_lease_intent_supersedes_prior_intent()
    test_deadletter_live_writer_enters_between_replay_steps()
    test_deadletter_batch_isolates_one_bad_lease_intent()
    test_deadletter_charge_replays_once_after_outcome_journal_crash()
    test_deadletter_handoff_survives_crash_before_replay_and_preserves_charges()
    test_deadletter_live_admission_uses_fresh_side_while_handoff_rewrites()
    test_deadletter_handoff_recovers_each_publish_crash_boundary()
