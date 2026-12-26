"""Snapshot outcomes follow serialized write order, independent of wall clocks."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard.manage.token_operations import lane_queue
from spendguard.platform import full_snapshot_retention as retention
from spendguard.platform.full_snapshot_retention import snapshot_retention_deferral_health
from spendguard.platform.full_snapshot_retention import publish_snapshot_maintenance_outcome, read_snapshot_maintenance_status

SNAPSHOT_OWNER = "full_snapshot_retention"
FIRST_SEQUENCE = 200
OLDER_SEQUENCE = 100
NEWER_SEQUENCE = 300


def test_snapshot_deferral_preserves_failure_before_success():
    with tempfile.TemporaryDirectory() as home, patch(
        "spendguard.store.configuration.home_dir", return_value=Path(home)
    ):
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("lock failed"))
        lane_queue.record_background_maintenance_outcome(
            SNAPSHOT_OWNER, {"status": "deferred", "reason": "verification busy"}, 0
        )
        health = snapshot_retention_deferral_health(0)
        assert health["status"] == "RED" and "lock failed" in health["detail"]
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("new failure"))
        assert "new failure" in snapshot_retention_deferral_health(0)["detail"]
        lane_queue.record_background_maintenance_outcome(
            SNAPSHOT_OWNER, {"status": "complete"}, 0)
        assert snapshot_retention_deferral_health(0) is None


def test_snapshot_integrity_error_survives_budget_deferral():
    with tempfile.TemporaryDirectory() as home, patch(
        "spendguard.store.configuration.home_dir", return_value=Path(home)
    ):
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("integrity failure"))
        lane_queue.record_background_maintenance_outcome(
            SNAPSHOT_OWNER, {"status": "deferred", "reason": "snapshot scan budget exhausted"}, 0)
        health = snapshot_retention_deferral_health(0)
        assert health["status"] == "RED" and "integrity failure" in health["detail"]


def test_snapshot_last_write_replaces_clock_order():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME
        with patch.object(retention, "time", private_module_time(
                retention, time_ns=Mock(side_effect=[FIRST_SEQUENCE, OLDER_SEQUENCE, NEWER_SEQUENCE]))):
            for label in ("first", "older", "newer"):
                publish_snapshot_maintenance_outcome(path, {"result": {"label": label}})
                latest = read_snapshot_maintenance_status(path)["latest"][SNAPSHOT_OWNER]
                assert latest["result"]["label"] == label


if __name__ == "__main__":
    test_snapshot_deferral_preserves_failure_before_success()
    test_snapshot_integrity_error_survives_budget_deferral()
    test_snapshot_last_write_replaces_clock_order()
