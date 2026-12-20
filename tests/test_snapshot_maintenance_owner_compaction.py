"""The queue maintenance owner archives snapshot failures without losing them."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import json
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform.full_snapshot_retention import compact_snapshot_maintenance_events

OWNER_TEST_EVENTS = 24
SNAPSHOT_OWNER = "full_snapshot_retention"
SNAPSHOT_FAILURE_DIRECTORY_SUFFIX = ".snapshot-failures"
SNAPSHOT_LATEST_SUFFIX = ".snapshot-latest"
FOLD_TEST_DEADLINE = 0.5


def test_snapshot_latest_precedes_budgeted_history_and_history_resumes():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
        status = Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME
        failures = status.with_name(status.name + SNAPSHOT_FAILURE_DIRECTORY_SUFFIX)
        for message in ("older", "newer"):
            lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError(message))
        events = [json.loads(path.read_text()) for path in failures.iterdir()]
        newest = max(events, key=lambda event: event["sequence"])
        result = compact_snapshot_maintenance_events(status, deadline=0)
        assert result == {"status": "deferred", "folded": 0}
        assert json.loads(status.with_name(status.name + SNAPSHOT_LATEST_SUFFIX).read_text()) == newest
        assert len(list(failures.iterdir())) == len(events)
        with patch.object(time, "monotonic", side_effect=(0, 0, 1)):
            result = compact_snapshot_maintenance_events(status, deadline=FOLD_TEST_DEADLINE)
        assert result == {"status": "deferred", "folded": 1}
        assert len(list(failures.iterdir())) == len(events) - 1
        compact_snapshot_maintenance_events(status, deadline=float("inf"))
        compact_snapshot_maintenance_events(status, deadline=float("inf"))
        history = json.loads(status.read_text())["history"]
        assert sorted(event["event_id"] for event in history) == sorted(event["event_id"] for event in events)
        assert not list(failures.iterdir())


def test_queue_maintenance_folds_snapshot_failure_records_once():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
        status_path = Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME
        failure_directory = status_path.with_name(status_path.name + SNAPSHOT_FAILURE_DIRECTORY_SUFFIX)
        for index in range(OWNER_TEST_EVENTS):
            lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0.0, RuntimeError(str(index)))
        failures = [json.loads(path.read_text()) for path in failure_directory.iterdir()]
        assert len(failures) == OWNER_TEST_EVENTS
        identifiers = {event["event_id"] for event in failures}
        latest_before = lane_queue.read_background_maintenance_status()["latest"][SNAPSHOT_OWNER]
        with patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "_acquire_queue_file_lock", return_value=1), \
            patch.object(lane_queue, "_release_queue_file_lock"), \
            patch.object(lane_queue, "maintain_ledger_space_report"), \
            patch.object(lane_queue, "record_background_maintenance_outcome"), \
            patch.object(lane_queue, "run_recorded_background_maintenance", return_value={}):
            assert not lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
            assert not lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
        history = json.loads(status_path.read_text())["history"]
        folded = [event["event_id"] for event in history if event.get("event_id") in identifiers]
        assert len(folded) == OWNER_TEST_EVENTS and set(folded) == identifiers
        assert not list(failure_directory.iterdir())
        assert lane_queue.read_background_maintenance_status()["latest"][SNAPSHOT_OWNER] == latest_before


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


def test_queue_publishes_snapshot_failure_before_retention():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
        status = Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("failure"))
        def assert_published_before_retention(name, operation, **kwargs):
            if name == SNAPSHOT_OWNER:
                assert json.loads(status.with_name(status.name + SNAPSHOT_LATEST_SUFFIX).read_text())["error"]["message"] == "failure"
            return {}
        with patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
                patch.object(lane_queue, "_release_drain_lock"), \
                patch.object(lane_queue, "_acquire_queue_file_lock", return_value=1), \
                patch.object(lane_queue, "_release_queue_file_lock"), \
                patch.object(lane_queue, "maintain_ledger_space_report"), \
                patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=assert_published_before_retention):
            assert not lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))


if __name__ == "__main__":
    test_snapshot_latest_precedes_budgeted_history_and_history_resumes()
    test_queue_publishes_snapshot_failure_before_retention()
    test_queue_maintenance_continues_after_snapshot_compaction_error()
    test_queue_maintenance_folds_snapshot_failure_records_once()
