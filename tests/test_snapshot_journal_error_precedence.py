"""Snapshot maintenance errors survive deferrals until a decisive outcome."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform.full_snapshot_retention import snapshot_retention_deferral_health
from spendguard.platform.full_snapshot_retention import publish_snapshot_maintenance_outcome, read_snapshot_maintenance_status

SNAPSHOT_OWNER = "full_snapshot_retention"
FIRST_SEQUENCE = 200
OLDER_SEQUENCE = 100
NEWER_SEQUENCE = 300


def test_snapshot_deferral_preserves_failure_until_success():
    with tempfile.TemporaryDirectory() as home, patch(
        "spendguard.store.configuration.home_dir", return_value=Path(home)
    ):
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("lock failed"), snapshot_locked_started_ns=time.time_ns())
        lane_queue.record_background_maintenance_outcome(
            SNAPSHOT_OWNER, {"status": "deferred", "reason": "verification busy"}, 0, snapshot_locked_started_ns=time.time_ns()
        )
        health = snapshot_retention_deferral_health(0)
        assert health["status"] == "RED" and "lock failed" in health["detail"]
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("new failure"), snapshot_locked_started_ns=time.time_ns())
        assert "new failure" in snapshot_retention_deferral_health(0)["detail"]
        lane_queue.record_background_maintenance_outcome(
            SNAPSHOT_OWNER, {"status": "complete"}, 0, snapshot_locked_started_ns=time.time_ns())
        assert snapshot_retention_deferral_health(0) is None


def test_snapshot_older_outcome_does_not_replace_latest():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME
        with patch("time.time_ns", side_effect=[FIRST_SEQUENCE, OLDER_SEQUENCE, NEWER_SEQUENCE]):
            for label in ("first", "older", "newer"):
                publish_snapshot_maintenance_outcome(path, {"result": {"label": label}}, locked_started_ns=FIRST_SEQUENCE)
                latest = read_snapshot_maintenance_status(path)["latest"][SNAPSHOT_OWNER]
                assert latest["result"]["label"] == ("first" if label == "older" else label)


if __name__ == "__main__":
    test_snapshot_deferral_preserves_failure_until_success()
    test_snapshot_older_outcome_does_not_replace_latest()
