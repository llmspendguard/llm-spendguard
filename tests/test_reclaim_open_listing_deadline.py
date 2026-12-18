"""Open-file listing timeouts must retain reclaim candidates."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from spendguard.platform import home_reclaim_allocation_ownership as ownership
from spendguard.platform import home_reclaim_capture_gate as capture_gate
from spendguard.platform import home_reclaim_confirmation as confirmation
from spendguard.platform.home_reclaim_handle_walk import ReclaimTickDeferred

TICK_START = 10.0
TICK_DEADLINE = 12.0
EXECUTABLE = "lsof"
SHORT_LISTING_RESERVE = 3.0
LISTING_ADMISSION_STEP = 0.5


def test_reclaim_rechecks_reserve_at_listing_admission():
    clock = iter((TICK_START, TICK_START + LISTING_ADMISSION_STEP))
    policy = {"_reclaim_deadline_at": TICK_DEADLINE,
              "lsof_reserve_seconds": TICK_DEADLINE - TICK_START}
    with patch.object(ownership, "time", SimpleNamespace(monotonic=lambda: next(clock, TICK_DEADLINE))), \
            patch.object(ownership, "_reclaim_lsof_peak_seconds", 0.0), \
            patch("subprocess.run") as run:
        try:
            ownership.capture_reclaim_budgeted_open_paths(EXECUTABLE, policy)
        except ReclaimTickDeferred:
            pass
        else:
            raise AssertionError("listing must defer when reserve is no longer available")
        run.assert_not_called()


def test_reclaim_successful_listing_after_deadline_defers():
    clock = [TICK_START]

    def slow_success(*args, **kwargs):
        clock[0] = TICK_DEADLINE
        return SimpleNamespace(returncode=0, stdout=b"n/fixture\0", stderr=b"")

    with patch.object(ownership, "time", SimpleNamespace(monotonic=lambda: clock[0])), \
            patch("subprocess.run", side_effect=slow_success):
        try:
            ownership.capture_reclaim_open_paths(EXECUTABLE, deadline_at=TICK_DEADLINE)
        except ReclaimTickDeferred:
            pass
        else:
            raise AssertionError("late listing must defer despite successful subprocess exit")


def test_reclaim_open_listing_uses_remaining_deadline():
    timeout = subprocess.TimeoutExpired(EXECUTABLE, TICK_DEADLINE - TICK_START)
    with patch.object(ownership, "time", SimpleNamespace(monotonic=lambda: TICK_START), create=True), \
            patch("subprocess.run", side_effect=timeout) as run:
        try:
            ownership.capture_reclaim_open_paths(EXECUTABLE, deadline_at=TICK_DEADLINE)
        except ReclaimTickDeferred as error:
            assert str(error) == "open-files snapshot exceeded its allowance"
        else:
            raise AssertionError("listing timeout must defer")
    assert run.call_args.kwargs["timeout"] == TICK_DEADLINE - TICK_START


def test_reclaim_timeout_restores_detached_candidate():
    pending = Path("pending")
    original = Path("original")
    journal = MagicMock()
    journal.original_path.return_value = original
    journal.entries = [{"pending": str(pending)}]
    journal.capture_gate_context = (None, {"_reclaim_deadline_at": TICK_DEADLINE}, None, None)
    timeout = subprocess.TimeoutExpired(EXECUTABLE, TICK_DEADLINE - TICK_START)
    with patch.object(ownership, "time", SimpleNamespace(monotonic=lambda: TICK_START), create=True), \
            patch("subprocess.run", side_effect=timeout) as run, \
            patch("spendguard.platform.home_reclaim_exclusive_rename.reclaim_rename_without_replacement") as restore:
        try:
            ownership.reclaim_verify_detached_open_paths(pending, journal, EXECUTABLE)
        except ReclaimTickDeferred as error:
            assert str(error) == "open-files snapshot exceeded its allowance"
        else:
            raise AssertionError("timed out listing must defer removal")
    assert run.call_args.kwargs["timeout"] == TICK_DEADLINE - TICK_START
    restore.assert_called_once_with(pending, original)
    journal.persist.assert_called_once()
    journal.finish.assert_called_once_with(pending)


def test_reclaim_short_budget_restores_before_journal_listing():
    pending = Path("pending")
    original = Path("original")
    journal = MagicMock()
    journal.original_path.return_value = original
    journal.entries = [{"pending": str(pending)}]
    journal.capture_gate_context = (None, {"_reclaim_deadline_at": TICK_DEADLINE,
                                          "lsof_reserve_seconds": SHORT_LISTING_RESERVE}, None, None)
    with patch.object(ownership, "time", SimpleNamespace(monotonic=lambda: TICK_START), create=True), \
            patch("subprocess.run") as run, \
            patch("spendguard.platform.home_reclaim_exclusive_rename.reclaim_rename_without_replacement") as restore:
        try:
            ownership.reclaim_verify_detached_open_paths(pending, journal, EXECUTABLE)
        except ReclaimTickDeferred:
            pass
        else:
            raise AssertionError("short budget must defer the journal listing")
    run.assert_not_called()
    restore.assert_called_once_with(pending, original)
    journal.finish.assert_called_once_with(pending)


def test_reclaim_capture_defers_before_second_listing():
    pending = MagicMock()
    pending.lstat.return_value = SimpleNamespace(st_dev=1, st_ino=2, st_birthtime=None)
    evidence = SimpleNamespace(filesystem_clock=True, device=1, inode=2, birthtime=None,
                               location=None, category="ephemeral")
    policy = {"_reclaim_deadline_at": TICK_DEADLINE, "lsof_reserve_seconds": SHORT_LISTING_RESERVE,
              "lsof_executable": EXECUTABLE}
    with patch.object(ownership, "time", SimpleNamespace(monotonic=lambda: TICK_START)), \
            patch.object(capture_gate, "reclaim_capture_tree_changed", return_value=False), \
            patch.object(ownership, "reclaim_worktree_retention_reason", return_value=None), \
            patch("spendguard.platform.home_reclaim_references.inspect_reclaim_candidate"), \
            patch("spendguard.platform.home_reclaim_mount_snapshot.capture_reclaim_mount_points"), \
            patch("spendguard.platform.home_reclaim_mount_snapshot.reclaim_check_mount_boundaries"), \
            patch("subprocess.run") as run:
        result = capture_gate.verify_reclaim_capture(pending, None, evidence, None, policy, None, ValueError)
    assert isinstance(result, ReclaimTickDeferred)
    run.assert_not_called()


def test_reclaim_recovery_propagates_listing_deferral():
    journal = SimpleNamespace(entries=[{"pending": "pending", "original": "original"}])
    with patch.object(Path, "exists", return_value=True), \
            patch.object(confirmation, "reclaim_confirm_detached", side_effect=ReclaimTickDeferred("reserve")):
        try:
            confirmation.recover_unconfirmed_reclaim_entries(journal, None, True, None)
        except ReclaimTickDeferred:
            pass
        else:
            raise AssertionError("recovery must propagate the listing deferral")


if __name__ == "__main__":
    test_reclaim_rechecks_reserve_at_listing_admission()
    test_reclaim_successful_listing_after_deadline_defers()
    test_reclaim_open_listing_uses_remaining_deadline()
    test_reclaim_timeout_restores_detached_candidate()
    test_reclaim_recovery_propagates_listing_deferral()
    test_reclaim_capture_defers_before_second_listing()
    test_reclaim_short_budget_restores_before_journal_listing()
