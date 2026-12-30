"""Review evidence leaves the replay queue and retired side artifacts disappear."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-review-lifecycle-")

import json
import fcntl
import sys
import threading
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import run_pytest_style

from spendguard import config
from spendguard.manage.admission import budget
from spendguard.manage.admission import resolve_spend_event_retry_paths
from spendguard.manage.token_operations import delegate_jobs
from spendguard.store.money_ledger import ledger_deadletter
from spendguard.store.money_ledger import ledger as ledger_module
from spendguard.store.money_ledger import ledger_deadletter_outcomes
from spendguard.store.money_ledger import ledger_writer
from spendguard.store.money_ledger.ledger import SpendLedger
from spendguard.store.money_ledger.ledger_writer import (
    append_spend_deadletter_event, locked_spend_deadletter_path,
)
from _deadletter_test_limits import EVENT_THAT_MUST_COME_WAIT_S, use_unhurried_ledger_writes

use_unhurried_ledger_writes()

REVIEW_LIFECYCLE_GAP = {"realtime_log_gap": {"reason": "fixture"}}
REVIEW_LIFECYCLE_CHARGE = {"provider": "fixture", "model": "fixture", "kind": "fixture", "cost": "0.017"}
REVIEW_LIFECYCLE_LEASE = {"action": "hold", "thread_id": "review-lifecycle-thread", "worker_pid": 37,
                          "worker_birth": 1.0, "worker_version": "fixture"}
REVIEW_LIFECYCLE_WRITE_COUNT = 200
REVIEW_LIFECYCLE_WAIT_SECONDS = EVENT_THAT_MUST_COME_WAIT_S
REVIEW_LIFECYCLE_REVIEW_SUFFIX = ".review.jsonl"
REVIEW_LIFECYCLE_STEP_ROWS = 1


def review_lifecycle_review_path(spool):
    return spool.with_name(spool.name + REVIEW_LIFECYCLE_REVIEW_SUFFIX)


def review_lifecycle_side_paths(spool):
    side_paths = getattr(ledger_writer, "spend_deadletter_side_paths", None)
    return side_paths(spool) if side_paths is not None else []


def review_lifecycle_health(paths):
    health = getattr(ledger_deadletter_outcomes, "spend_deadletter_review_health", None)
    assert health is not None, "review health must expose rows awaiting a person"
    return health(paths)


def review_lifecycle_file_set(spool):
    return {file.name.removeprefix(spool.name) for file in spool.parent.iterdir()
            if file.is_file() and (file.name == spool.name or file.name.startswith(spool.name + "."))}


def test_review_lifecycle_catchup_restores_direct_live_writes():
    spool = Path(config.HOME) / "review-catchup.jsonl"
    append_spend_deadletter_event(spool, REVIEW_LIFECYCLE_GAP)
    report = ledger_deadletter.drain_spend_deadletter_events([spool])
    assert report["retained"] == 1, report
    assert spool.read_text() == ""
    assert not review_lifecycle_side_paths(spool)
    assert review_lifecycle_health([spool])["count"] == 1
    with delegate_jobs._open_delegate_jobs_connection():
        pass
    with (patch.object(delegate_jobs, "codex_lease_retry_path", return_value=spool),
          patch.object(delegate_jobs, "apply_codex_session_lease_event",
                       wraps=delegate_jobs.apply_codex_session_lease_event) as applied_lease):
        delegate_jobs.record_codex_session_lease_intent(REVIEW_LIFECYCLE_LEASE)
    applied_lease.assert_called_once()
    ledger = SpendLedger()
    before = ledger.count_events()
    if ledger._conn is not None:
        ledger._conn.close()
    budget._record_spend_event(**REVIEW_LIFECYCLE_CHARGE)
    ledger = SpendLedger()
    assert ledger.count_events() == before + 1
    if ledger._conn is not None:
        ledger._conn.close()
    assert spool.read_text() == "" and not review_lifecycle_side_paths(spool), (spool.read_text(), review_lifecycle_side_paths(spool))
    assert all(not review_lifecycle_side_paths(path) for path in resolve_spend_event_retry_paths())


def test_review_lifecycle_folds_live_side_files_without_artifacts():
    spool = Path(config.HOME) / "review-live.jsonl"
    append_spend_deadletter_event(spool, REVIEW_LIFECYCLE_GAP)
    append_spend_deadletter_event(spool, REVIEW_LIFECYCLE_CHARGE)
    entered = threading.Event()
    release = threading.Event()
    errors = []
    original_stage = ledger_deadletter.stage_and_commit_spend_deadletters
    original_config = config._cfg_get

    def configured_step(section, key, default=None):
        if (section, key) == ("ledger", "deadletter_drain_max_rows"):
            return REVIEW_LIFECYCLE_STEP_ROWS
        return original_config(section, key, default)

    def held_stage(paths, spool_locks, failed_lines):
        if paths[0] != spool and not entered.is_set():
            entered.set()
            assert release.wait(REVIEW_LIFECYCLE_WAIT_SECONDS)
        return original_stage(paths, spool_locks, failed_lines)

    def run_catchup():
        try:
            ledger_deadletter.drain_spend_deadletter_events([spool])
        except Exception as error:
            errors.append(error)

    with (patch.object(config, "_cfg_get", side_effect=configured_step),
          patch.object(ledger_deadletter, "stage_and_commit_spend_deadletters", side_effect=held_stage)):
        owner = threading.Thread(target=run_catchup)
        owner.start()
        assert entered.wait(REVIEW_LIFECYCLE_WAIT_SECONDS)
        for index in range(REVIEW_LIFECYCLE_WRITE_COUNT):
            append_spend_deadletter_event(spool, {**REVIEW_LIFECYCLE_CHARGE,
                                                  "dedup_key": f"review-live-{index}"})
        assert len(review_lifecycle_side_paths(spool)) >= REVIEW_LIFECYCLE_WRITE_COUNT
        release.set()
        owner.join(REVIEW_LIFECYCLE_WAIT_SECONDS)
    assert not owner.is_alive() and not errors, errors
    assert not review_lifecycle_side_paths(spool)
    assert spool.read_text() == ""
    assert review_lifecycle_review_path(spool).exists()
    fresh = Path(config.HOME) / "review-fresh.jsonl"
    append_spend_deadletter_event(fresh, REVIEW_LIFECYCLE_GAP)
    append_spend_deadletter_event(fresh, REVIEW_LIFECYCLE_CHARGE)
    ledger_deadletter.drain_spend_deadletter_events([fresh])
    assert review_lifecycle_file_set(spool) == review_lifecycle_file_set(fresh)


def test_review_lifecycle_crash_before_queue_shrink_is_idempotent():
    for phase in ("review_append", "outcome_append", "queue_replace", "partial_review", "after_review", "after_replace"):
        spool = Path(config.HOME) / f"review-crash-{phase}.jsonl"
        append_spend_deadletter_event(spool, REVIEW_LIFECYCLE_GAP)
        append_spend_deadletter_event(spool, REVIEW_LIFECYCLE_CHARGE)
        if phase in ("review_append", "partial_review", "after_review"):
            target = "append_reviewed_spend_deadletter_rows"
        elif phase == "outcome_append":
            target = "persist_spend_deadletter_outcome"
        else:
            target = "replace_spend_deadletter_spool"
        original = getattr(ledger_deadletter, target)

        def crash_at_review_append(retry_path, rows, *, crash_phase=phase, original_action=original):
            if crash_phase == "after_review":
                original_action(retry_path, rows)
            elif crash_phase == "partial_review":
                review = review_lifecycle_review_path(retry_path)
                review.write_bytes(json.dumps(rows[0]).encode("ascii"))
            raise OSError("fixture crash")

        def crash_after_replace(*args, original_action=original):
            original_action(*args)
            raise OSError("fixture crash")

        side_effect = (crash_at_review_append if phase in ("partial_review", "after_review") else
                       crash_after_replace if phase == "after_replace" else OSError("fixture crash"))
        with patch.object(ledger_deadletter, target, side_effect=side_effect):
            try:
                ledger_deadletter.drain_spend_deadletter_events([spool])
            except OSError:
                pass
            else:
                raise AssertionError(phase)
        ledger_deadletter.drain_spend_deadletter_events([spool])
        reviewed = [json.loads(line) for line in review_lifecycle_review_path(spool).read_text().splitlines()]
        assert len(reviewed) == 1 and reviewed[0]["reason"] == "realtime log capture gap requires review"
        assert spool.read_text() == ""
        assert review_lifecycle_health([spool])["count"] == 1


def test_review_lifecycle_health_counts_side_rows_at_real_paths():
    paths = resolve_spend_event_retry_paths()
    spool = paths[0]
    with locked_spend_deadletter_path(spool):
        append_spend_deadletter_event(spool, REVIEW_LIFECYCLE_GAP)
    assert review_lifecycle_side_paths(spool)
    health = review_lifecycle_health(paths)
    assert health["count"] == 1 and health["oldest_age_s"] >= 0, health
    assert health["reasons"] == {"realtime log capture gap requires review": 1}, health
    ledger_deadletter.drain_spend_deadletter_events(paths)
    assert review_lifecycle_health(paths)["count"] == 1


def test_review_lifecycle_crash_after_side_fold_cleans_on_retry():
    spool = Path(config.HOME) / "review-side-crash.jsonl"
    append_spend_deadletter_event(spool, REVIEW_LIFECYCLE_GAP)
    append_spend_deadletter_event(spool, REVIEW_LIFECYCLE_CHARGE)
    original_config = config._cfg_get

    def small_step(section, key, default=None):
        if (section, key) == ("ledger", "deadletter_drain_max_rows"):
            return REVIEW_LIFECYCLE_STEP_ROWS
        return original_config(section, key, default)

    with (patch.object(config, "_cfg_get", side_effect=small_step),
          patch.object(ledger_module, "cleanup_finished_spend_deadletter_side", side_effect=OSError("fixture crash"))):
        try:
            ledger_deadletter.drain_spend_deadletter_events([spool])
        except OSError:
            pass
        else:
            raise AssertionError("expected side cleanup interruption")
    sides = review_lifecycle_side_paths(spool)
    assert len(sides) == 1 and sides[0].read_text() == ""
    original_unlink = Path.unlink

    def interrupt_side_unlink(path, *args, **kwargs):
        if path == sides[0]:
            raise OSError("fixture crash before side unlink")
        return original_unlink(path, *args, **kwargs)

    with patch.object(Path, "unlink", interrupt_side_unlink):
        try:
            ledger_deadletter.drain_spend_deadletter_events([spool])
        except OSError:
            pass
        else:
            raise AssertionError("expected final side unlink interruption")
    assert sides[0].exists()
    assert not sides[0].with_name(sides[0].name + ledger_writer.LEDGER_DEADLETTER_LOCK_SUFFIX).exists()
    ledger_deadletter.drain_spend_deadletter_events([spool])
    assert not review_lifecycle_side_paths(spool)
    assert not tuple(spool.parent.glob(spool.name + config.LEDGER_DEADLETTER_SIDE_SUFFIX + "*"))
    assert review_lifecycle_health([spool])["count"] == 1


def test_review_lifecycle_removed_side_lock_cannot_admit_two_writers():
    spool = Path(config.HOME) / "review-retired-lock.jsonl"
    with locked_spend_deadletter_path(spool):
        side = append_spend_deadletter_event(spool, REVIEW_LIFECYCLE_CHARGE)
    with locked_spend_deadletter_path(side):
        pass
    side.write_text("")
    entered = threading.Event()
    entered_count = 0
    active_appends = 0
    highest_active_appends = 0
    completed = []
    original_admission = config.bounded_file_admission
    original_append = ledger_writer.append_locked_spend_deadletter_event

    def announced_admission(*args, **kwargs):
        nonlocal entered_count
        entered_count += 1
        if entered_count == 2:
            entered.set()
        return original_admission(*args, **kwargs)

    def observed_append(*args, **kwargs):
        nonlocal active_appends, highest_active_appends
        active_appends += 1
        highest_active_appends = max(highest_active_appends, active_appends)
        try:
            return original_append(*args, **kwargs)
        finally:
            active_appends -= 1

    def live_writer():
        append_spend_deadletter_event(spool, REVIEW_LIFECYCLE_CHARGE)
        completed.append(True)

    coordinator_path = spool.with_name(spool.name + ledger_writer.LEDGER_DEADLETTER_SIDE_COORD_SUFFIX)
    with coordinator_path.open("a") as coordinator:
        fcntl.flock(coordinator.fileno(), fcntl.LOCK_EX)
        ledger_module.cleanup_finished_spend_deadletter_side(side)
        assert not side.with_name(side.name + ledger_writer.LEDGER_DEADLETTER_LOCK_SUFFIX).exists()
        with (patch.object(config, "bounded_file_admission", side_effect=announced_admission),
              patch.object(ledger_writer, "append_locked_spend_deadletter_event", side_effect=observed_append)):
            writers = [threading.Thread(target=live_writer) for _ in range(2)]
            for writer in writers:
                writer.start()
            assert entered.wait(REVIEW_LIFECYCLE_WAIT_SECONDS)
            assert not completed
            fcntl.flock(coordinator.fileno(), fcntl.LOCK_UN)
            for writer in writers:
                writer.join(REVIEW_LIFECYCLE_WAIT_SECONDS)
    assert len(completed) == len(writers) and not any(writer.is_alive() for writer in writers)
    assert highest_active_appends == 1
    assert not review_lifecycle_side_paths(spool)
    assert len(spool.read_text().splitlines()) == len(writers)


def test_review_lifecycle_two_archivers_share_one_owner():
    from spendguard.store.money_ledger import ledger_deadletter_outcomes as outcomes
    spool = Path(config.HOME) / "review-archive.jsonl"
    outcome = outcomes.spend_deadletter_outcome_path(spool)
    outcome.write_text(json.dumps({"outcome": "fixture"}) + "\n")
    entered = threading.Event()
    release = threading.Event()
    failures = []
    original = outcomes.archive_spend_deadletter_pending_outcome
    archive_threshold = outcome.stat().st_size

    def held_archive(*args):
        entered.set()
        assert release.wait(REVIEW_LIFECYCLE_WAIT_SECONDS)
        return original(*args)

    def archive_owner():
        try:
            outcomes.maintain_spend_deadletter_outcomes([spool], archive_threshold)
        except Exception as error:
            failures.append(error)

    with patch.object(outcomes, "archive_spend_deadletter_pending_outcome", side_effect=held_archive):
        first = threading.Thread(target=archive_owner)
        first.start()
        try:
            assert entered.wait(REVIEW_LIFECYCLE_WAIT_SECONDS)
            second = threading.Thread(target=archive_owner)
            second.start()
            second.join(REVIEW_LIFECYCLE_WAIT_SECONDS)
            assert not second.is_alive()
        finally:
            release.set()
            first.join(REVIEW_LIFECYCLE_WAIT_SECONDS)
    assert not failures
    assert len(tuple(outcome.parent.glob(outcome.name + ".*.gz"))) == 1


if __name__ == "__main__":
    sys.exit(run_pytest_style(globals()))
