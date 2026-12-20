"""Snapshot maintenance failures remain visible across lock-free writers."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import concurrent.futures
import json
import multiprocessing
import os
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform import fleet, schedule

WRITER_COUNT = 12
SNAPSHOT_OWNER = "full_snapshot_retention"


def _write_snapshot_failure_for_append_test(index, barrier):
    barrier.wait()
    lane_queue.record_background_maintenance_outcome(
        SNAPSHOT_OWNER, None, 0, {"class": "LockFailure", "message": str(index)})


def _assert_snapshot_failure_append_history(home):
    with patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status = lane_queue.read_background_maintenance_status()
    messages = [event["error"]["message"] for event in status["history"]
                if event.get("name") == SNAPSHOT_OWNER and event.get("error")]
    assert sorted(messages, key=int) == [str(index) for index in range(WRITER_COUNT)], messages


def test_snapshot_lock_free_failures_from_threads_are_all_retained():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        barrier = threading.Barrier(WRITER_COUNT)
        with concurrent.futures.ThreadPoolExecutor(max_workers=WRITER_COUNT) as executor:
            futures = [executor.submit(_write_snapshot_failure_for_append_test, index, barrier)
                       for index in range(WRITER_COUNT)]
            for future in futures:
                future.result()
        _assert_snapshot_failure_append_history(home)


def test_snapshot_lock_free_failures_from_processes_are_all_retained():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        context = multiprocessing.get_context("fork")
        barrier = context.Barrier(WRITER_COUNT)
        processes = [context.Process(target=_write_snapshot_failure_for_append_test, args=(index, barrier))
                     for index in range(WRITER_COUNT)]
        try:
            for process in processes:
                process.start()
            for process in processes:
                process.join()
                assert process.exitcode == 0, process.exitcode
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join()
        _assert_snapshot_failure_append_history(home)


def test_snapshot_writer_retries_when_rotation_overtakes_open():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        event_path = Path(home) / (lane_queue.MAINTENANCE_STATUS_FILENAME + lane_queue.MAINTENANCE_SNAPSHOT_EVENT_SUFFIX)
        rotated_path = event_path.with_name(event_path.name + ".handoff-test")
        original_write = os.write
        writes = []

        def rotate_snapshot_append_after_first_write(descriptor, data):
            written = original_write(descriptor, data)
            if not writes:
                os.replace(event_path, rotated_path)
                event_path.touch()
            writes.append(data)
            return written

        with patch.object(lane_queue.os, "write", side_effect=rotate_snapshot_append_after_first_write):
            lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("handoff"))
        assert len(writes) == 2
        rotated = json.loads(rotated_path.read_text())
        active = json.loads(event_path.read_text())
        assert rotated == active and active["error"]["message"] == "handoff"


def test_snapshot_oversized_failure_detail_is_retained():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        detail = "detail" * os.pathconf(home, "PC_PIPE_BUF")
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError(detail))
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("later"))
        status = lane_queue.read_background_maintenance_status()
        messages = [event["error"]["message"] for event in status["history"] if event.get("error")]
        assert detail in messages and "later" in messages
        event_path = Path(home) / (lane_queue.MAINTENANCE_STATUS_FILENAME + lane_queue.MAINTENANCE_SNAPSHOT_EVENT_SUFFIX)
        assert all(len(line) + 1 <= os.pathconf(home, "PC_PIPE_BUF") for line in event_path.read_bytes().splitlines())


def test_snapshot_partial_append_is_reported_as_unreadable():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("first"))
        event_path = Path(home) / (lane_queue.MAINTENANCE_STATUS_FILENAME + lane_queue.MAINTENANCE_SNAPSHOT_EVENT_SUFFIX)
        with event_path.open("ab") as stream:
            stream.write(b'{"name":')
        status = lane_queue.read_background_maintenance_status()
        assert any(event.get("error", {}).get("class") == "UnreadableSnapshotMaintenanceRecord"
                   for event in status["history"]), status


def test_snapshot_valid_json_without_newline_is_unreadable():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("first"))
        event_path = Path(home) / (lane_queue.MAINTENANCE_STATUS_FILENAME + lane_queue.MAINTENANCE_SNAPSHOT_EVENT_SUFFIX)
        partial = {"event_id": "incomplete", "name": SNAPSHOT_OWNER, "result": None,
                   "error": {"class": "LockFailure", "message": "incomplete"}}
        with event_path.open("ab") as stream:
            stream.write(json.dumps(partial).encode())
        status = lane_queue.read_background_maintenance_status()
        assert status["latest"][SNAPSHOT_OWNER]["error"]["class"] == "UnreadableSnapshotMaintenanceRecord"


def test_snapshot_legacy_single_object_remains_readable():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        event_path = Path(home) / (lane_queue.MAINTENANCE_STATUS_FILENAME + lane_queue.MAINTENANCE_SNAPSHOT_EVENT_SUFFIX)
        legacy = {"name": SNAPSHOT_OWNER, "result": None,
                  "error": {"class": "LockFailure", "message": "legacy"}}
        event_path.write_text(json.dumps(legacy))
        assert lane_queue.read_background_maintenance_status()["latest"][SNAPSHOT_OWNER] == legacy


def test_snapshot_lock_free_failure_still_marks_health_red():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)), \
            patch.object(fleet, "periodic_launchd_job_registry", return_value=[]), \
            patch.object(fleet, "launchd_health_owned_labels", return_value=set()), \
            patch.object(schedule, "LABEL", "fixture.schedule"):
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("lock unavailable"))
        report = fleet.launchd_host_health(agents_dir=home)
        job = next(job for job in report["jobs"] if job["label"] == SNAPSHOT_OWNER)
        assert job["status"] == "RED" and "lock unavailable" in job["detail"]


if __name__ == "__main__":
    test_snapshot_lock_free_failures_from_threads_are_all_retained()
    test_snapshot_lock_free_failures_from_processes_are_all_retained()
    test_snapshot_writer_retries_when_rotation_overtakes_open()
    test_snapshot_oversized_failure_detail_is_retained()
    test_snapshot_partial_append_is_reported_as_unreadable()
    test_snapshot_valid_json_without_newline_is_unreadable()
    test_snapshot_legacy_single_object_remains_readable()
    test_snapshot_lock_free_failure_still_marks_health_red()
