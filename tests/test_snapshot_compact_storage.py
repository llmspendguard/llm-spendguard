"""Snapshot compaction keeps archived records and their index in compact storage."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import fcntl
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform import snapshot_event_journal as journal
from spendguard.platform import snapshot_compact_store as store

COMPACT_STORAGE_EVENTS = 24
MAX_STORAGE_ENTRIES = 12
SNAPSHOT_OWNER = "full_snapshot_retention"


def test_snapshot_compaction_stores_events_without_per_record_files():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status = Path(home) / lane_queue.MAINTENANCE_STATUS_FILENAME
        active = status.with_name(status.name + journal.SNAPSHOT_EVENT_SUFFIX)
        for index in range(COMPACT_STORAGE_EVENTS):
            lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError(str(index)))
            journal.compact_snapshot_maintenance_events(status, byte_budget=active.stat().st_size, deadline=float("inf"))
        entries = [path for path in Path(home).rglob("*") if path.is_file()]
        assert len(entries) <= MAX_STORAGE_ENTRIES, f"per-record storage files: {len(entries)}"
        history = lane_queue.read_background_maintenance_status()["history"]
        assert [entry["error"]["message"] for entry in history] == [str(i) for i in range(COMPACT_STORAGE_EVENTS)]


def test_snapshot_reader_reports_busy_or_recovering_index():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status = Path(home) / lane_queue.MAINTENANCE_STATUS_FILENAME
        active = status.with_name(status.name + journal.SNAPSHOT_EVENT_SUFFIX)
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("first"))
        journal.compact_snapshot_maintenance_events(status, byte_budget=active.stat().st_size, deadline=float("inf"))
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("second"))
        database = store.snapshot_compact_store_path(active)
        original_flock = fcntl.flock
        def nonblocking_only(descriptor, operation):
            if operation & fcntl.LOCK_SH:
                assert operation & fcntl.LOCK_NB, "reader must never wait for the owner"
            return original_flock(descriptor, operation)
        with store._snapshot_store_lock_path(database).open("r") as owner:
            original_flock(owner, fcntl.LOCK_EX)
            with patch.object(fcntl, "flock", side_effect=nonblocking_only):
                result = lane_queue.read_background_maintenance_status()
            assert result["latest"][SNAPSHOT_OWNER]["error"]["class"] == "UnreadableSnapshotMaintenanceRecord"
        rollback = Path(str(database) + store.SNAPSHOT_SQLITE_JOURNAL_SUFFIX)
        crash_code = """
import os, sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
connection.execute("PRAGMA cache_size=1")
connection.execute("BEGIN IMMEDIATE")
connection.execute("INSERT INTO segments VALUES (?, ?)", ("crash", b"x" * 100000))
os._exit(0)
"""
        subprocess.run([sys.executable, "-c", crash_code, str(database)], check=True)
        assert rollback.exists()
        with patch.object(store.sqlite3, "connect", side_effect=AssertionError("reader attempted recovery")):
            result = lane_queue.read_background_maintenance_status()
        assert result["latest"][SNAPSHOT_OWNER]["error"]["class"] == "UnreadableSnapshotMaintenanceRecord"
        journal.compact_snapshot_maintenance_events(status, byte_budget=active.stat().st_size, deadline=float("inf"))
        assert not rollback.exists()
        assert lane_queue.read_background_maintenance_status()["latest"][SNAPSHOT_OWNER]["error"]["message"] == "second"


def test_snapshot_reader_reports_incomplete_store_creation():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status = Path(home) / lane_queue.MAINTENANCE_STATUS_FILENAME
        active = status.with_name(status.name + journal.SNAPSHOT_EVENT_SUFFIX)
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("recover me"))
        database = store.snapshot_compact_store_path(active)
        store._snapshot_store_lock_path(database).touch()
        with sqlite3.connect(database):
            pass
        result = lane_queue.read_background_maintenance_status()
        assert result["latest"][SNAPSHOT_OWNER]["error"]["class"] == "UnreadableSnapshotMaintenanceRecord"
        journal.compact_snapshot_maintenance_events(status, byte_budget=active.stat().st_size, deadline=float("inf"))
        assert lane_queue.read_background_maintenance_status()["latest"][SNAPSHOT_OWNER]["error"]["message"] == "recover me"


if __name__ == "__main__":
    test_snapshot_reader_reports_incomplete_store_creation()
    test_snapshot_compaction_stores_events_without_per_record_files()
    test_snapshot_reader_reports_busy_or_recovering_index()
