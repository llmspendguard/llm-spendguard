"""Snapshot failure persistence and constant-work health reads."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import concurrent.futures
import json
import sys
import tempfile
import time
import threading
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform.full_snapshot_retention import snapshot_retention_deferral_health

SNAPSHOT_OWNER = "full_snapshot_retention"
WRITER_COUNT = 12
LATEST_SUFFIX = ".snapshot-latest"
MARKER_SUFFIX = ".snapshot-lock-unavailable"
FAILURES_SUFFIX = ".snapshot-failures"
RACE_WAIT_SECONDS = 10


def test_lock_unavailable_persists_latest_and_history_and_health():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "maintain_ledger_space_report"), \
            patch.object(lane_queue, "run_recorded_background_maintenance", return_value={}), \
            patch.dict(sys.modules, {"fcntl": None}):
        errors = lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
        status = Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME
        latest = json.loads(status.with_name(status.name + MARKER_SUFFIX).read_text())
        failures = list(status.with_name(status.name + FAILURES_SUFFIX).iterdir())
        assert len(failures) == 1
        assert json.loads(failures[0].read_text())["error"] == errors[-1]
        assert latest["error"] == errors[-1]
        assert not status.with_name(status.name + LATEST_SUFFIX).exists()
        health = snapshot_retention_deferral_health(0)
        assert health["status"] == "RED" and errors[-1]["message"] in health["detail"]


def test_concurrent_lock_free_failures_have_individual_files():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
        barrier = threading.Barrier(WRITER_COUNT)
        def write_failure(index):
            barrier.wait()
            lane_queue.record_background_maintenance_outcome(
                SNAPSHOT_OWNER, None, 0, RuntimeError(str(index)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=WRITER_COUNT) as executor:
            list(executor.map(write_failure, range(WRITER_COUNT)))
        status = Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME
        failures = list(status.with_name(status.name + FAILURES_SUFFIX).iterdir())
        events = [json.loads(path.read_text()) for path in failures]
        assert sorted(int(event["error"]["message"]) for event in events) == list(range(WRITER_COUNT))
        latest = json.loads(status.with_name(status.name + MARKER_SUFFIX).read_text())
        assert latest["error"]["message"] in {event["error"]["message"] for event in events}


def test_snapshot_health_reads_only_latest_state_file():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
        lane_queue.record_background_maintenance_outcome(
            SNAPSHOT_OWNER, {"status": "complete"}, 0, snapshot_locked_started_ns=time.time_ns())
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("recorded"))
        status = Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME
        latest = status.with_name(status.name + LATEST_SUFFIX)
        original_open = Path.open
        opened = []
        read_sizes = []
        def track_snapshot_open(path, *args, **kwargs):
            stream = original_open(path, *args, **kwargs)
            if path.name.startswith(status.name):
                opened.append(path)
                original_read = stream.read
                def track_snapshot_read(*read_args, **read_kwargs):
                    data = original_read(*read_args, **read_kwargs)
                    read_sizes.append(len(data.encode() if isinstance(data, str) else data))
                    return data
                stream.read = track_snapshot_read
            return stream
        with patch.object(Path, "open", track_snapshot_open), \
                patch.object(Path, "iterdir", side_effect=AssertionError("health scanned directory")), \
                patch("os.scandir", side_effect=AssertionError("health scanned directory")):
            health = snapshot_retention_deferral_health(0)
        assert health["status"] == "RED"
        marker = status.with_name(status.name + MARKER_SUFFIX)
        assert opened == [latest, marker], opened
        assert sum(read_sizes) == latest.stat().st_size + marker.stat().st_size


def test_fold_retains_every_failure_during_concurrent_writer():
    from spendguard.platform.full_snapshot_retention import compact_snapshot_maintenance_events

    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("before"))
        status = Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME
        failures = status.with_name(status.name + FAILURES_SUFFIX)
        original_open = Path.open
        injected = []
        def inject_writer_during_fold(path, *args, **kwargs):
            if path.parent == failures and not injected:
                injected.append(True)
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(lane_queue.record_background_maintenance_outcome,
                                    SNAPSHOT_OWNER, None, 0, RuntimeError("during")).result()
            return original_open(path, *args, **kwargs)
        with patch.object(Path, "open", inject_writer_during_fold):
            compact_snapshot_maintenance_events(status, deadline=float("inf"))
        assert injected
        compact_snapshot_maintenance_events(status, deadline=float("inf"))
        compact_snapshot_maintenance_events(status, deadline=float("inf"))
        history = json.loads(status.read_text())["history"]
        messages = [event["error"]["message"] for event in history if event.get("error")]
        assert sorted(messages) == ["before", "during"]
        assert not list(failures.glob("*.json"))


def test_older_success_cannot_overwrite_newer_lock_free_failure():
    from spendguard.platform import full_snapshot_retention as retention

    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
        paused = threading.Event()
        resume = threading.Event()
        original_replace = retention._replace_snapshot_maintenance_json
        def pause_success_replace(path, outcome):
            if (outcome.get("result") or {}).get("status") == "complete":
                paused.set()
                assert resume.wait(RACE_WAIT_SECONDS)
            return original_replace(path, outcome)
        with patch.object(retention, "_replace_snapshot_maintenance_json", pause_success_replace), \
                concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            success = executor.submit(lane_queue.record_background_maintenance_outcome,
                                      SNAPSHOT_OWNER, {"status": "complete"}, 0,
                                      snapshot_locked_started_ns=time.time_ns())
            try:
                assert paused.wait(RACE_WAIT_SECONDS)
                lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("newer failure"))
            finally:
                resume.set()
            success.result()
        health = snapshot_retention_deferral_health(0)
        assert health["status"] == "RED" and "newer failure" in health["detail"]


if __name__ == "__main__":
    test_lock_unavailable_persists_latest_and_history_and_health()
    test_concurrent_lock_free_failures_have_individual_files()
    test_snapshot_health_reads_only_latest_state_file()
    test_fold_retains_every_failure_during_concurrent_writer()
    test_older_success_cannot_overwrite_newer_lock_free_failure()
