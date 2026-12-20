"""Lock failures remain visible until superseded by a successful locked run."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import json
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform import full_snapshot_retention as retention
from spendguard.platform.full_snapshot_retention import snapshot_retention_deferral_health

OWNER = "full_snapshot_retention"
MARKER_SUFFIX = ".snapshot-lock-unavailable"
LATEST_SUFFIX = ".snapshot-latest"
MARKER_WRITER_WAIT_SECONDS = 10


def test_lock_failure_marker_survives_superseding_locked_success():
    with tempfile.TemporaryDirectory() as home, patch(
        "spendguard.store.configuration.home_dir", return_value=Path(home)
    ):
        status = Path(home) / lane_queue.MAINTENANCE_STATUS_FILENAME
        latest = status.with_name(status.name + LATEST_SUFFIX)
        marker = status.with_name(status.name + MARKER_SUFFIX)
        lane_queue.record_background_maintenance_outcome(OWNER, None, 0, RuntimeError("lock failed"))
        assert marker.exists() and not latest.exists()
        assert snapshot_retention_deferral_health(0)["status"] == "RED"
        started = time.time_ns()
        lane_queue.record_background_maintenance_outcome(
            OWNER, {"status": "complete"}, 0, snapshot_locked_started_ns=started)
        assert json.loads(latest.read_text())["locked_started_ns"] == started
        assert marker.exists()
        assert snapshot_retention_deferral_health(0) is None


def test_lock_failure_during_locked_run_remains_red():
    with tempfile.TemporaryDirectory() as home, patch(
        "spendguard.store.configuration.home_dir", return_value=Path(home)
    ):
        started = time.time_ns()
        lane_queue.record_background_maintenance_outcome(OWNER, None, 0, RuntimeError("during run"))
        lane_queue.record_background_maintenance_outcome(
            OWNER, {"status": "complete"}, 0, snapshot_locked_started_ns=started)
        health = snapshot_retention_deferral_health(0)
        assert health["status"] == "RED" and "during run" in health["detail"]


def test_concurrent_marker_publication_reconciles_on_owner_tick():
    for success_between_failures in (False, True):
        _exercise_concurrent_snapshot_failures(success_between_failures)


def _exercise_concurrent_snapshot_failures(success_between_failures):
    with tempfile.TemporaryDirectory() as home, patch(
        "spendguard.store.configuration.home_dir", return_value=Path(home)
    ):
        older_ready = threading.Event()
        release_older = threading.Event()
        original_replace = retention._replace_snapshot_maintenance_json
        errors = []

        def delay_older(path, value):
            if path.name.endswith(MARKER_SUFFIX) and value.get("error", {}).get("message") == "older":
                older_ready.set()
                if not release_older.wait(timeout=MARKER_WRITER_WAIT_SECONDS):
                    raise TimeoutError("older marker was not released")
            return original_replace(path, value)

        def publish_older():
            try:
                lane_queue.record_background_maintenance_outcome(OWNER, None, 0, RuntimeError("older"))
            except Exception as error:
                errors.append(error)

        lane_queue.record_background_maintenance_outcome(
            OWNER, {"status": "complete"}, 0, snapshot_locked_started_ns=time.time_ns())
        with patch.object(retention, "_replace_snapshot_maintenance_json", side_effect=delay_older):
            thread = threading.Thread(target=publish_older)
            thread.start()
            try:
                assert older_ready.wait(timeout=MARKER_WRITER_WAIT_SECONDS)
                if success_between_failures:
                    lane_queue.record_background_maintenance_outcome(
                        OWNER, {"status": "complete"}, 0, snapshot_locked_started_ns=time.time_ns())
                lane_queue.record_background_maintenance_outcome(OWNER, None, 0, RuntimeError("newer"))
            finally:
                release_older.set()
                thread.join()
        assert not errors
        health = snapshot_retention_deferral_health(0)
        if not success_between_failures:
            assert health["status"] == "RED"
        original_run = lane_queue.run_recorded_background_maintenance
        def run_snapshot_only(name, operation, **kwargs):
            if name == OWNER:
                return original_run(name, lambda: {"status": "deferred"}, **kwargs)
            return {}

        with patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
                patch.object(lane_queue, "_release_drain_lock"), \
                patch.object(lane_queue, "_acquire_queue_file_lock", return_value=1), \
                patch.object(lane_queue, "_release_queue_file_lock"), \
                patch.object(lane_queue, "maintain_ledger_space_report"), \
                patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_snapshot_only):
            assert not lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
        status = Path(home) / lane_queue.MAINTENANCE_STATUS_FILENAME
        latest = json.loads(status.with_name(status.name + LATEST_SUFFIX).read_text())
        assert latest["error"]["message"] == "newer"
        assert "newer" in snapshot_retention_deferral_health(0)["detail"]


if __name__ == "__main__":
    test_lock_failure_marker_survives_superseding_locked_success()
    test_lock_failure_during_locked_run_remains_red()
    test_concurrent_marker_publication_reconciles_on_owner_tick()
