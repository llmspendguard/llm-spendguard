"""Snapshot owner locking distinguishes contention from infrastructure failure."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import errno
import fcntl
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.platform import full_snapshot_retention as retention
from spendguard.manage.token_operations import lane_queue


def test_snapshot_owner_lock_reports_failure_and_contention():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        lock = home / "owner.lock"
        for error in (OSError(errno.EIO, "lock I/O error"), OSError(errno.ENOLCK, "lock unavailable")):
            with patch.object(fcntl, "flock", side_effect=error):
                assert retention.acquire_background_owner_file_lock(lock) == -1
        with patch.object(fcntl, "flock", side_effect=BlockingIOError(errno.EAGAIN, "busy")):
            assert retention.acquire_background_owner_file_lock(lock) is None
        with patch.dict(sys.modules, {"fcntl": None}):
            assert retention.acquire_background_owner_file_lock(lock) == -1


def test_snapshot_verification_lock_failure_reaches_scheduler_health():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        snapshots = home / "snapshots"
        snapshots.mkdir()
        candidates = [snapshots / "new", snapshots / "old"]
        for candidate in candidates:
            candidate.touch()
        original = lane_queue.run_recorded_background_maintenance
        def run_only_snapshot(name, operation, **kwargs):
            return original(name, operation, **kwargs) if name == "full_snapshot_retention" else {}
        for lock_result in (-1, OSError(errno.EIO, "lock I/O error")):
            with patch("spendguard.store.configuration.home_dir", return_value=home), \
                    patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
                    patch.object(lane_queue, "_release_drain_lock"), \
                    patch.object(lane_queue, "_acquire_queue_file_lock", return_value=1), \
                    patch.object(lane_queue, "_release_queue_file_lock"), \
                    patch.object(lane_queue, "maintain_ledger_space_report"), \
                    patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_only_snapshot), \
                    patch.object(retention, "collect_full_snapshot_candidates", return_value=candidates), \
                    patch.object(retention, "acquire_background_owner_file_lock", side_effect=([lock_result] if isinstance(lock_result, int) else lock_result)):
                errors = lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
                outcome = lane_queue.read_background_maintenance_status()["latest"]["full_snapshot_retention"]
            assert errors, (lock_result, outcome)
            assert outcome["error"] == errors[-1], outcome
            assert outcome["result"] is None, outcome


def test_snapshot_outer_lock_failure_is_recorded_in_health():
    for lock_result in (ValueError("invalid lock"), OSError(errno.EIO, "lock I/O error"), -1):
        with tempfile.TemporaryDirectory() as directory, \
                patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
                patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
                patch.object(lane_queue, "_release_drain_lock"), \
                patch.object(lane_queue, "_acquire_queue_file_lock", side_effect=([lock_result] if isinstance(lock_result, int) else lock_result)), \
                patch.object(lane_queue, "maintain_ledger_space_report"), \
                patch.object(lane_queue, "run_recorded_background_maintenance", return_value={}):
            errors = lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
            outcome = lane_queue.read_background_maintenance_status()["latest"]["full_snapshot_retention"]
        assert outcome["error"] == errors[-1]
        assert outcome["result"] is None


def test_snapshot_lock_directory_failure_is_recorded_in_health():
    original_mkdir = Path.mkdir
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        failures = [OSError(errno.EIO, "directory I/O error")]

        def fail_first_home_mkdir(path, *args, **kwargs):
            if path == home and failures:
                raise failures.pop()
            return original_mkdir(path, *args, **kwargs)

        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
                patch.object(lane_queue, "_release_drain_lock"), \
                patch.object(lane_queue, "maintain_ledger_space_report"), \
                patch.object(lane_queue, "run_recorded_background_maintenance", return_value={"status": "complete"}), \
                patch.object(Path, "mkdir", fail_first_home_mkdir):
            errors = lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
            outcome = lane_queue.read_background_maintenance_status()["latest"]["full_snapshot_retention"]
        assert outcome["error"] == errors[-1]
        assert outcome["result"] is None


def test_snapshot_lock_failure_is_recorded_without_fcntl():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
        lane_queue.record_background_maintenance_outcome("receipt_render_snapshot", {"status": "complete"}, 0)
        with patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
                patch.object(lane_queue, "_release_drain_lock"), \
                patch.object(lane_queue, "maintain_ledger_space_report"), \
                patch.object(lane_queue, "run_recorded_background_maintenance", return_value={}), \
                patch.dict(sys.modules, {"fcntl": None}):
            errors = lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
            outcome = lane_queue.read_background_maintenance_status()["latest"]["full_snapshot_retention"]
    assert errors == [{"class": "RuntimeError", "message": "snapshot retention writer lock unavailable"}]
    assert outcome["error"] == errors[-1]


if __name__ == "__main__":
    test_snapshot_owner_lock_reports_failure_and_contention()
    test_snapshot_verification_lock_failure_reaches_scheduler_health()
    test_snapshot_outer_lock_failure_is_recorded_in_health()
    test_snapshot_lock_directory_failure_is_recorded_in_health()
    test_snapshot_lock_failure_is_recorded_without_fcntl()
