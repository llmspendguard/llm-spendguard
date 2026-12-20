"""Background snapshot journal compaction preserves records across interruption."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import gzip
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform import snapshot_event_journal as journal

EVENT_COUNT = 8
SNAPSHOT_OWNER = "full_snapshot_retention"
MALFORMED_COMPACTION_BUDGET = 256


def _snapshot_compaction_paths(home):
    status = Path(home) / lane_queue.MAINTENANCE_STATUS_FILENAME
    active = status.with_name(status.name + journal.SNAPSHOT_EVENT_SUFFIX)
    return status, active, active.with_name(active.name + journal.SNAPSHOT_PENDING_SUFFIX), journal.compact_store.snapshot_compact_store_path(active)



def _snapshot_compaction_segments(store):
    if not store.exists():
        return []
    with sqlite3.connect(store) as connection:
        return [gzip.decompress(row[0]) for row in connection.execute("SELECT data FROM segments ORDER BY rowid")]


def _snapshot_compaction_staged_identities(store):
    with sqlite3.connect(store) as connection:
        return set(connection.execute("SELECT id FROM events"))

def _snapshot_compaction_messages(home):
    with patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status = lane_queue.read_background_maintenance_status()
    return [event["error"]["message"] for event in status["history"] if event.get("error")]


def test_snapshot_compaction_batches_preserve_pending_then_active_events():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status, active, pending, archive = _snapshot_compaction_paths(home)
        for index in range(EVENT_COUNT):
            lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError(str(index)))
        expected = [str(index) for index in range(EVENT_COUNT)]
        assert _snapshot_compaction_messages(home) == expected
        budget = sum(len(line) for line in active.read_bytes().splitlines(keepends=True)[:4])
        result = journal.compact_snapshot_maintenance_events(status, byte_budget=budget, deadline=float("inf"))
        assert result["status"] == "deferred" and 0 < result["bytes"] <= budget
        assert pending.exists() and _snapshot_compaction_messages(home) == expected
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("later"))
        assert _snapshot_compaction_messages(home) == expected + ["later"]
        while pending.exists():
            result = journal.compact_snapshot_maintenance_events(status, byte_budget=budget, deadline=float("inf"))
            assert 0 < result["bytes"] <= budget
        assert _snapshot_compaction_messages(home) == expected + ["later"]
        archived = []
        for segment in _snapshot_compaction_segments(archive):
            archived.extend(json.loads(line) for line in segment.splitlines() if line)
        assert sorted(event["error"]["message"] for event in archived) == expected


def test_snapshot_compaction_deduplicates_retry_without_regressing_latest():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status, active, pending, archive = _snapshot_compaction_paths(home)
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("first"))
        retry = active.read_bytes()
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("later"))
        with active.open("ab") as stream:
            stream.write(retry)
        assert _snapshot_compaction_messages(home) == ["first", "later"]
        journal.compact_snapshot_maintenance_events(status, byte_budget=active.stat().st_size, deadline=float("inf"))
        assert _snapshot_compaction_messages(home) == ["first", "later"]
        assert lane_queue.read_background_maintenance_status()["latest"][SNAPSHOT_OWNER]["error"]["message"] == "later"


def test_snapshot_compaction_deduplicates_retry_after_history_eviction():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status, active, pending, archive = _snapshot_compaction_paths(home)
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("first"))
        retry = active.read_bytes()
        journal.compact_snapshot_maintenance_events(status, byte_budget=active.stat().st_size, deadline=float("inf"))
        for index in range(journal.SNAPSHOT_HISTORY_LIMIT + 1):
            lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError(str(index)))
        journal.compact_snapshot_maintenance_events(status, byte_budget=active.stat().st_size, deadline=float("inf"))
        active.write_bytes(retry)
        expected = str(journal.SNAPSHOT_HISTORY_LIMIT)
        assert lane_queue.read_background_maintenance_status()["latest"][SNAPSHOT_OWNER]["error"]["message"] == expected
        journal.compact_snapshot_maintenance_events(status, byte_budget=active.stat().st_size, deadline=float("inf"))
        assert lane_queue.read_background_maintenance_status()["latest"][SNAPSHOT_OWNER]["error"]["message"] == expected


def test_snapshot_compaction_recovers_after_archive_before_checkpoint():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status, active, pending, archive = _snapshot_compaction_paths(home)
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("retained"))
        budget = len(active.read_bytes())
        original = journal._atomic_snapshot_event_bytes

        def interrupt_snapshot_checkpoint(path, content):
            if path == status:
                raise OSError("checkpoint interrupted")
            return original(path, content)

        with patch.object(journal, "_atomic_snapshot_event_bytes", side_effect=interrupt_snapshot_checkpoint):
            try:
                journal.compact_snapshot_maintenance_events(status, byte_budget=budget, deadline=float("inf"))
            except OSError as error:
                assert str(error) == "checkpoint interrupted"
            else:
                raise AssertionError("checkpoint interruption did not propagate")
        assert pending.exists() and len(_snapshot_compaction_segments(archive)) == 1
        assert _snapshot_compaction_messages(home) == ["retained"]
        journal.compact_snapshot_maintenance_events(status, byte_budget=budget, deadline=float("inf"))
        assert not pending.exists() and len(_snapshot_compaction_segments(archive)) == 1
        assert _snapshot_compaction_messages(home) == ["retained"]


def test_snapshot_compaction_resumes_after_deadline_during_marker_staging():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status, active, pending, archive = _snapshot_compaction_paths(home)
        for index in range(EVENT_COUNT):
            lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError(str(index)))
        expected = _snapshot_compaction_messages(home)
        budget = active.stat().st_size
        with patch.object(journal.time, "monotonic", side_effect=[0, 0, 1]):
            result = journal.compact_snapshot_maintenance_events(status, byte_budget=budget, deadline=1)
        assert result["status"] == "deferred"
        assert pending.exists() and not status.exists()
        assert _snapshot_compaction_messages(home) == expected
        staged = _snapshot_compaction_staged_identities(archive)
        assert len(staged) == 1 and len(_snapshot_compaction_segments(archive)) == 1
        journal.compact_snapshot_maintenance_events(status, byte_budget=budget, deadline=float("inf"))
        assert not pending.exists() and staged.issubset(_snapshot_compaction_staged_identities(archive))
        assert len(_snapshot_compaction_segments(archive)) == 1 and _snapshot_compaction_messages(home) == expected


def test_snapshot_compaction_is_not_run_by_record_or_read():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)), \
            patch.object(journal, "compact_snapshot_maintenance_events", side_effect=AssertionError("request compaction")):
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("recorded"))
        assert _snapshot_compaction_messages(home) == ["recorded"]


def test_snapshot_compaction_preserves_large_malformed_line_and_following_event():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status, active, pending, archive = _snapshot_compaction_paths(home)
        malformed = b"{" + b"x" * (MALFORMED_COMPACTION_BUDGET * 3) + b"\n"
        active.write_bytes(malformed)
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("after malformed"))
        original = active.read_bytes()
        archived = bytearray()
        known = 0
        while active.exists() or pending.exists():
            result = journal.compact_snapshot_maintenance_events(
                status, byte_budget=MALFORMED_COMPACTION_BUDGET, deadline=float("inf"))
            assert 0 < result["bytes"] <= MALFORMED_COMPACTION_BUDGET
            segments = _snapshot_compaction_segments(archive)
            assert len(segments) == known + 1
            archived.extend(segments[-1])
            known = len(segments)
            records = lane_queue.read_background_maintenance_status()["history"]
            assert any(event.get("error", {}).get("class") == "UnreadableSnapshotMaintenanceRecord"
                       for event in records)
            assert any(event.get("error", {}).get("message") == "after malformed" for event in records)
        assert bytes(archived) == original


def test_snapshot_compaction_preserves_valid_event_larger_than_batch():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status, active, pending, archive = _snapshot_compaction_paths(home)
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("valid event"))
        original = active.read_bytes()
        budget = len(original) // 5
        assert len(original) <= os.pathconf(home, "PC_PIPE_BUF")
        archived = bytearray()
        known = 0
        batches = 0
        while active.exists() or pending.exists():
            result = journal.compact_snapshot_maintenance_events(status, byte_budget=budget, deadline=float("inf"))
            batches += 1
            assert 0 < result["bytes"] <= budget
            segments = _snapshot_compaction_segments(archive)
            assert len(segments) == known + 1
            archived.extend(segments[-1])
            known = len(segments)
            assert _snapshot_compaction_messages(home) == ["valid event"]
            if batches == 2:
                atomic_write = journal._atomic_snapshot_event_bytes

                def interrupt_fragment_checkpoint(path, content, atomic_write=atomic_write):
                    if path == status:
                        raise OSError("interrupted fragment checkpoint")
                    return atomic_write(path, content)

                with patch.object(journal, "_atomic_snapshot_event_bytes", side_effect=interrupt_fragment_checkpoint):
                    try:
                        journal.compact_snapshot_maintenance_events(status, byte_budget=budget, deadline=float("inf"))
                    except OSError as error:
                        assert str(error) == "interrupted fragment checkpoint"
                    else:
                        raise AssertionError("checkpoint interruption did not propagate")
                assert _snapshot_compaction_messages(home) == ["valid event"]
        assert bytes(archived) == original


def test_snapshot_compaction_without_journal_does_not_create_home():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory) / "missing-home"
        status, active, pending, archive = _snapshot_compaction_paths(home)
        result = journal.compact_snapshot_maintenance_events(status, byte_budget=EVENT_COUNT, deadline=float("inf"))
        assert result == {"status": "complete", "bytes": 0}
        assert not home.exists()


def test_snapshot_compaction_makes_progress_across_short_deadlines():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status, active, pending, archive = _snapshot_compaction_paths(home)
        for index in range(EVENT_COUNT):
            lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError(str(index)))
        budget = active.stat().st_size
        for index in range(EVENT_COUNT):
            with patch.object(journal.time, "monotonic", side_effect=[0, 0, 1]):
                result = journal.compact_snapshot_maintenance_events(status, byte_budget=budget, deadline=1)
            assert result["status"] == "deferred"
            assert len(_snapshot_compaction_staged_identities(archive)) == index + 1
        journal.compact_snapshot_maintenance_events(status, byte_budget=budget, deadline=float("inf"))
        assert not pending.exists()
        assert _snapshot_compaction_messages(home) == [str(i) for i in range(EVENT_COUNT)]


def test_snapshot_compaction_resumes_when_deadline_expires_during_fold():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        status, active, pending, archive = _snapshot_compaction_paths(home)
        for index in range(EVENT_COUNT):
            lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError(str(index)))
        budget = active.stat().st_size
        clock = [0]
        checks = []
        original = journal._snapshot_event_is_committed

        def slow_identity_lookup(*args):
            checks.append(args[-1])
            clock[0] = 1
            return original(*args)

        with patch.object(journal.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(journal, "_snapshot_event_is_committed", side_effect=slow_identity_lookup):
            result = journal.compact_snapshot_maintenance_events(status, byte_budget=budget, deadline=1)
        assert result["status"] == "deferred"
        assert len(checks) == 1, "folding must stop when the deadline expires"
        with sqlite3.connect(archive) as connection:
            progress = connection.execute("SELECT position FROM folds").fetchone()
        assert progress and progress[0] > 0, "completed record must be durably staged"
        while active.exists() or pending.exists():
            journal.compact_snapshot_maintenance_events(status, byte_budget=budget, deadline=float("inf"))
        assert _snapshot_compaction_messages(home) == [str(i) for i in range(EVENT_COUNT)]


if __name__ == "__main__":
    test_snapshot_compaction_resumes_when_deadline_expires_during_fold()
    test_snapshot_compaction_makes_progress_across_short_deadlines()
    test_snapshot_compaction_without_journal_does_not_create_home()
    test_snapshot_compaction_preserves_valid_event_larger_than_batch()
    test_snapshot_compaction_batches_preserve_pending_then_active_events()
    test_snapshot_compaction_recovers_after_archive_before_checkpoint()
    test_snapshot_compaction_resumes_after_deadline_during_marker_staging()
    test_snapshot_compaction_is_not_run_by_record_or_read()
    test_snapshot_compaction_deduplicates_retry_without_regressing_latest()
    test_snapshot_compaction_preserves_large_malformed_line_and_following_event()
    test_snapshot_compaction_deduplicates_retry_after_history_eviction()
