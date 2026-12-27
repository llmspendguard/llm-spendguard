"""Legacy queue archives are split, resumed, and verified before removal."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-legacy-queue-split-")

import gzip
import json
import os
from types import SimpleNamespace
import fcntl
import sqlite3
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch
from unittest.mock import MagicMock

from spendguard.manage.token_operations import lane_queue
from _runner_budget_calibration import scaled_test_hang_guard_seconds

TEST_LARGE_FILE_IDENTITY = 1 << 63
TEST_BOUND_BYTES = 96
TEST_ROW_COUNT = 7
TEST_OVERSIZED_TASK_BYTES = TEST_BOUND_BYTES * 3
TEST_METADATA_BOUND_BYTES = TEST_BOUND_BYTES * 8


def verify_legacy_queue_archive_split_resume():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lane_queue.config.HOME = root
        lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES = TEST_BOUND_BYTES
        archive = root / lane_queue.QUEUE_ARCHIVE_FILENAME
        records = [{"id": row, "state": "done", "task": "x" * 20} for row in range(TEST_ROW_COUNT)]
        original = b"".join((json.dumps(record) + "\n").encode() for record in records)
        archive.write_bytes(original)
        first = lane_queue.maintain_queue_archive_index_batch(str(archive))
        assert first["state"] == "legacy_split"
        assert archive.exists()
        segments = lane_queue._queue_archive_segment_paths(str(archive))
        assert len(segments) == 1
        first_segment = Path(segments[0])
        original_segment = first_segment.read_bytes()
        second = lane_queue.maintain_queue_archive_index_batch(str(archive))
        assert second["state"] == "legacy_split"
        assert first_segment.read_bytes() == original_segment
        assert archive.exists()
        while lane_queue.maintain_queue_archive_index_batch(str(archive))["state"] == "legacy_split":
            pass
        assert not archive.exists()
        recovered = b"".join(gzip.open(segment, "rb").read()
                             for segment in lane_queue._queue_archive_segment_paths(str(archive)))
        assert recovered == original
        while True:
            result = lane_queue.maintain_queue_archive_index_batch(str(archive))
            if result["state"] == "complete":
                break
        last_segment = Path(lane_queue._queue_archive_segment_paths(str(archive))[-1]).name
        assert result["cursor"] == last_segment
        assert lane_queue.maintain_queue_archive_index_batch(str(archive))["cursor"] == last_segment
        assert lane_queue._queue_archive_index_lookup(str(archive), records[-1]["id"])[0]


def verify_legacy_queue_archive_rejects_corruption():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lane_queue.config.HOME = root
        lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES = TEST_BOUND_BYTES
        archive = root / lane_queue.QUEUE_ARCHIVE_FILENAME
        archive.write_bytes(b"".join((json.dumps({"id": row, "task": "x" * 20}) + "\n").encode()
                                     for row in range(TEST_ROW_COUNT)))
        while True:
            outcome = lane_queue.maintain_queue_archive_index_batch(str(archive))
            if outcome.get("cursor") == archive.stat().st_size:
                break
        first = Path(lane_queue._queue_archive_segment_paths(str(archive))[0])
        first.write_bytes(gzip.compress(b"corrupt"))
        try:
            lane_queue.maintain_queue_archive_index_batch(str(archive))
        except OSError as error:
            assert "verification failed" in str(error)
        else:
            raise AssertionError("corrupt split segment was accepted")
        assert archive.exists()
        assert not lane_queue._queue_archive_index_path(str(archive)).exists()


def verify_legacy_queue_archive_oversized_row_resume():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lane_queue.config.HOME = root
        lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES = TEST_METADATA_BOUND_BYTES
        archive = root / lane_queue.QUEUE_ARCHIVE_FILENAME
        rows = [{"id": row, "task": "x" * length} for row, length in
                enumerate((1, TEST_METADATA_BOUND_BYTES * 3, 1))]
        original = b"".join((json.dumps(row) + "\n").encode() for row in rows)
        archive.write_bytes(original)
        cursors = []
        while True:
            outcome = lane_queue.maintain_queue_archive_index_batch(str(archive))
            if outcome["state"] != "legacy_split":
                break
            cursors.append(outcome["cursor"])
        assert cursors == sorted(cursors)
        assert cursors[-1] == len(original)
        segments = lane_queue._queue_archive_segment_paths(str(archive))
        payloads = [gzip.open(segment, "rb").read() for segment in segments]
        assert all(len(payload) <= TEST_METADATA_BOUND_BYTES for payload in payloads)
        projected = [json.loads(line) for payload in payloads for line in payload.splitlines()]
        oversized = next(row for row in projected if row.get("truncated"))
        assert oversized["original_byte_length"] == len((json.dumps(rows[1]) + "\n").encode())
        assert lane_queue.queue_archive_full_row(str(archive), rows[1]["id"]) == rows[1]
        assert gzip.open(oversized["full_copy"], "rb").read() == (json.dumps(rows[1]) + "\n").encode()
        assert all(lane_queue._queue_archive_index_lookup(str(archive), row["id"])[0] for row in rows)


def verify_live_queue_archive_oversized_row():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lane_queue.config.HOME = root
        lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES = TEST_METADATA_BOUND_BYTES
        archive = root / lane_queue.QUEUE_ARCHIVE_FILENAME
        row = {"id": 42, "state": "done", "task": "x" * (TEST_METADATA_BOUND_BYTES * 3)}
        lane_queue._append_durable_queue_archive(str(archive), [row])
        connection = MagicMock()
        connection.execute.return_value.fetchone.return_value = None
        with patch.object(lane_queue, "_queue_readonly_preview_connection", return_value=connection), \
             patch("spendguard.manage.token_operations.lane_queue_collection.queue_collection_outcome_status",
                   return_value=None):
            lane_queue.maintain_queue_archive_index_batch(str(archive))
            assert lane_queue.queue_row_status(row["id"], str(archive), include_full=True)["record"] == row
        lane_queue._bound_archive(str(archive), force=True)
        segment = lane_queue._queue_archive_index_lookup(str(archive), row["id"])[0]
        with gzip.open(segment, "rb") as stream:
            projection = json.loads(stream.read())
        assert projection["truncated"] is True
        assert lane_queue.queue_archive_full_row(str(archive), row["id"]) == row
        with patch.object(lane_queue, "_queue_readonly_preview_connection", return_value=connection), \
             patch("spendguard.manage.token_operations.lane_queue_collection.queue_collection_outcome_status",
                   return_value=None):
            assert lane_queue.queue_row_status(row["id"], str(archive), include_full=True)["record"] == row


def verify_oversized_metadata_fields_fit_segment():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lane_queue.config.HOME = root
        row = {"id": 44, "state": "done", "terminal_reason": "x" * TEST_METADATA_BOUND_BYTES}
        payload = (json.dumps(row) + "\n").encode()
        projected = json.loads(lane_queue._queue_archive_bounded_row(payload, TEST_METADATA_BOUND_BYTES))
        assert projected["truncated"] is True
        assert projected["state"] == "done"
        assert "terminal_reason" not in projected
        assert lane_queue._queue_read_oversized_copy(projected["full_copy"]) == row


def verify_interrupted_empty_build_restarts():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lane_queue.config.HOME = root
        archive = root / lane_queue.QUEUE_ARCHIVE_FILENAME
        building = Path(str(lane_queue._queue_archive_index_path(str(archive))) + ".building")
        with sqlite3.connect(building):
            pass
        assert lane_queue.maintain_queue_archive_index_batch(str(archive))["state"] == "reset"
        assert lane_queue.maintain_queue_archive_index_batch(str(archive))["complete"]


def verify_queue_build_recovery_is_reported():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / lane_queue.QUEUE_ARCHIVE_FILENAME
        index = lane_queue._queue_archive_index_path(str(archive))
        index.parent.mkdir(parents=True, exist_ok=True)
        building = Path(str(index) + ".building")
        lock = Path(str(index) + ".lock")
        lane_queue._queue_archive_index_backfill_one(building, str(archive))
        result = lane_queue.run_archive_index_maintenance_batches(
            lambda: lane_queue.maintain_queue_archive_index_batch(str(archive)))
        assert result["complete"] and result["resumed_build"]
        assert index.exists() and lock.exists() and not building.exists()


def verify_legacy_build_waits_for_active_owner():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lane_queue.config.HOME = root
        lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES = TEST_BOUND_BYTES
        archive = root / lane_queue.QUEUE_ARCHIVE_FILENAME
        archive.write_bytes(b"".join((json.dumps({"id": row, "task": "x" * 20}) + "\n").encode()
                                     for row in range(TEST_ROW_COUNT)))
        first = lane_queue.maintain_queue_archive_index_batch(str(archive))
        building = Path(str(lane_queue._queue_archive_index_path(str(archive))) + ".building")
        before = building.read_bytes()
        lock_path = Path(str(lane_queue._queue_archive_index_path(str(archive))) + ".lock")
        entered, attempted, finished = threading.Event(), threading.Event(), threading.Event()
        result = []
        original_flock = fcntl.flock
        worker = None

        def observe_archive_lock_attempt(handle, operation):
            if threading.current_thread() is worker and operation == fcntl.LOCK_EX:
                attempted.set()
            return original_flock(handle, operation)

        def resume():
            entered.set()
            try:
                result.append(lane_queue.maintain_queue_archive_index_batch(str(archive)))
            finally:
                finished.set()

        with lock_path.open("a") as owner, patch.object(fcntl, "flock", side_effect=observe_archive_lock_attempt):
            fcntl.flock(owner, fcntl.LOCK_EX)
            worker = threading.Thread(target=resume)
            worker.start()
            assert entered.wait(scaled_test_hang_guard_seconds())
            assert attempted.wait(scaled_test_hang_guard_seconds())
            assert not finished.is_set()
            assert building.read_bytes() == before
        worker.join(scaled_test_hang_guard_seconds())
        assert not worker.is_alive()
        assert result[0]["cursor"] > first["cursor"]


def verify_legacy_oversized_copy_is_verified_before_source_removal():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lane_queue.config.HOME = root
        lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES = TEST_METADATA_BOUND_BYTES
        archive = root / lane_queue.QUEUE_ARCHIVE_FILENAME
        row = {"id": 43, "task": "x" * (TEST_METADATA_BOUND_BYTES * 3)}
        archive.write_text(json.dumps(row) + "\n")
        lane_queue.maintain_queue_archive_index_batch(str(archive))
        copy = next((root / "queue-archive-oversized").glob("*.json.gz"))
        copy.write_bytes(gzip.compress(b"corrupt"))
        try:
            lane_queue.maintain_queue_archive_index_batch(str(archive))
        except OSError:
            pass
        else:
            raise AssertionError("corrupt oversized original was accepted")
        assert archive.exists()


def verify_legacy_queue_archive_cursor_during_verification():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lane_queue.config.HOME = root
        lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES = TEST_BOUND_BYTES
        archive = root / lane_queue.QUEUE_ARCHIVE_FILENAME
        original = b"".join((json.dumps({"id": row, "task": "x" * 20}) + "\n").encode()
                            for row in range(TEST_ROW_COUNT))
        archive.write_bytes(original)
        cursors = []
        while True:
            outcome = lane_queue.maintain_queue_archive_index_batch(str(archive))
            if outcome["state"] != "legacy_split":
                break
            cursors.append(outcome["cursor"])
        assert cursors == sorted(cursors)
        assert cursors[-1] == len(original)


def verify_legacy_queue_archive_interrupted_publication_resume():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lane_queue.config.HOME = root
        lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES = TEST_BOUND_BYTES
        archive = root / lane_queue.QUEUE_ARCHIVE_FILENAME
        original = b"".join((json.dumps({"id": row, "task": "x" * 20}) + "\n").encode()
                            for row in range(TEST_ROW_COUNT))
        archive.write_bytes(original)
        with patch.object(lane_queue, "_queue_archive_index_insert", side_effect=OSError("interrupted")):
            try:
                lane_queue.maintain_queue_archive_index_batch(str(archive))
            except OSError:
                pass
            else:
                raise AssertionError("interruption was not propagated")
        while lane_queue.maintain_queue_archive_index_batch(str(archive))["state"] != "complete":
            pass
        assert b"".join(gzip.open(segment, "rb").read() for segment in
                        lane_queue._queue_archive_segment_paths(str(archive))) == original
        assert not Path(str(lane_queue._queue_archive_index_path(str(archive))) + ".building").exists()


def verify_legacy_queue_large_file_identity_resume():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lane_queue.config.HOME = root
        lane_queue.QUEUE_ACTIVE_ARCHIVE_MAX_BYTES = TEST_BOUND_BYTES
        archive = root / lane_queue.QUEUE_ARCHIVE_FILENAME
        original = b"".join((json.dumps({"id": row, "task": "x" * 20}) + "\n").encode()
                            for row in range(TEST_ROW_COUNT))
        archive.write_bytes(original)
        actual_stat = os.stat

        def large_identity_stat(path, *args, **kwargs):
            stat = actual_stat(path, *args, **kwargs)
            if str(path) == str(archive):
                return SimpleNamespace(st_dev=TEST_LARGE_FILE_IDENTITY, st_ino=TEST_LARGE_FILE_IDENTITY,
                                       st_size=stat.st_size, st_mtime_ns=stat.st_mtime_ns, st_ctime_ns=stat.st_ctime_ns,
                                       st_mode=stat.st_mode)
            return stat

        with patch.object(lane_queue.os, "stat", side_effect=large_identity_stat):
            first = lane_queue.maintain_queue_archive_index_batch(str(archive))
            assert first["state"] == "legacy_split"
            while lane_queue.maintain_queue_archive_index_batch(str(archive))["state"] != "complete":
                pass
        recovered = b"".join(gzip.open(segment, "rb").read() for segment in
                             lane_queue._queue_archive_segment_paths(str(archive)))
        assert recovered == original


if __name__ == "__main__":
    verify_legacy_queue_large_file_identity_resume()
    verify_legacy_queue_archive_split_resume()
    verify_legacy_queue_archive_rejects_corruption()
    verify_legacy_queue_archive_oversized_row_resume()
    verify_live_queue_archive_oversized_row()
    verify_oversized_metadata_fields_fit_segment()
    verify_interrupted_empty_build_restarts()
    verify_queue_build_recovery_is_reported()
    verify_legacy_build_waits_for_active_owner()
    verify_legacy_oversized_copy_is_verified_before_source_removal()
    verify_legacy_queue_archive_cursor_during_verification()
    verify_legacy_queue_archive_interrupted_publication_resume()
    print("legacy queue archive split: PASS")
