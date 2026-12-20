"""Snapshot maintenance errors survive deferrals until a decisive outcome."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform.full_snapshot_retention import snapshot_retention_deferral_health

SNAPSHOT_OWNER = "full_snapshot_retention"


def test_snapshot_deferral_preserves_failure_until_success():
    with tempfile.TemporaryDirectory() as home, patch(
        "spendguard.store.configuration.home_dir", return_value=Path(home)
    ):
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("lock failed"))
        lane_queue.record_background_maintenance_outcome(
            SNAPSHOT_OWNER, {"status": "deferred", "reason": "lock busy"}, 0
        )
        health = snapshot_retention_deferral_health(0)
        assert health["status"] == "RED" and "lock failed" in health["detail"]
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("new failure"))
        assert "new failure" in snapshot_retention_deferral_health(0)["detail"]
        lane_queue.record_background_maintenance_outcome(
            SNAPSHOT_OWNER, {"status": "complete"}, 0, snapshot_locked_started_ns=time.time_ns())
        assert snapshot_retention_deferral_health(0) is None


if __name__ == "__main__":
    test_snapshot_deferral_preserves_failure_until_success()
