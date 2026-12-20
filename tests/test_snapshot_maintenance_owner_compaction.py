"""The queue maintenance owner archives snapshot failures without losing them."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import gzip
import json
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform.snapshot_compact_store import snapshot_compact_store_path

OWNER_TEST_EVENTS = 24
SNAPSHOT_OWNER = "full_snapshot_retention"


def test_queue_maintenance_compacts_snapshot_failure_records():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "_acquire_queue_file_lock", return_value=1), \
            patch.object(lane_queue, "_release_queue_file_lock"), \
            patch.object(lane_queue, "maintain_ledger_space_report"), \
            patch.object(lane_queue, "record_background_maintenance_outcome"), \
            patch.object(lane_queue, "run_recorded_background_maintenance", return_value={}):
        status_path = Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME
        event_path = status_path.with_name(status_path.name + lane_queue.MAINTENANCE_SNAPSHOT_EVENT_SUFFIX)
        records = [{"event_id": str(index), "name": SNAPSHOT_OWNER, "result": None,
                    "error": {"class": "LockFailure", "message": str(index)}}
                   for index in range(OWNER_TEST_EVENTS)]
        content = b"".join(json.dumps(record).encode() + b"\n" for record in records)
        event_path.write_bytes(content)
        try:
            before = lane_queue.read_background_maintenance_status()
        except json.JSONDecodeError:
            before = None
        with patch.object(lane_queue, "read_background_maintenance_status", return_value={"latest": {}, "history": []}):
            assert not lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
        archive = snapshot_compact_store_path(event_path)
        assert archive.is_file(), "maintenance did not compact snapshot failure records"
        with sqlite3.connect(archive) as connection:
            segments = connection.execute("SELECT data FROM segments").fetchall()
        assert len(segments) == 1 and gzip.decompress(segments[0][0]) == content
        after = lane_queue.read_background_maintenance_status()
        assert [event for event in after["history"] if event.get("name") == SNAPSHOT_OWNER] == before["history"]
        assert after["latest"][SNAPSHOT_OWNER] == before["latest"][SNAPSHOT_OWNER]


def test_queue_maintenance_continues_after_snapshot_compaction_error():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch("spendguard.platform.compact_snapshot_maintenance_events", side_effect=OSError("compaction failed")), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "_acquire_queue_file_lock", return_value=1), \
            patch.object(lane_queue, "_release_queue_file_lock"), \
            patch.object(lane_queue, "maintain_ledger_space_report"), \
            patch.object(lane_queue, "record_background_maintenance_outcome"), \
            patch.object(lane_queue, "run_recorded_background_maintenance", return_value={}) as run:
        errors = lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
        assert {"class": "OSError", "message": "compaction failed"} in errors
        assert any(call.args[0] == SNAPSHOT_OWNER for call in run.call_args_list)


if __name__ == "__main__":
    test_queue_maintenance_continues_after_snapshot_compaction_error()
    test_queue_maintenance_compacts_snapshot_failure_records()
