"""Snapshot maintenance errors survive deferrals until a decisive outcome."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform.full_snapshot_retention import snapshot_retention_deferral_health
from spendguard.platform import snapshot_event_journal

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
        status = Path(home) / lane_queue.MAINTENANCE_STATUS_FILENAME
        active = status.with_name(status.name + snapshot_event_journal.SNAPSHOT_EVENT_SUFFIX)
        snapshot_event_journal.compact_snapshot_maintenance_events(status, byte_budget=active.stat().st_size,
                                                                   deadline=float("inf"))
        health = snapshot_retention_deferral_health(0)
        assert health["status"] == "RED" and "lock failed" in health["detail"]
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError("new failure"))
        assert "new failure" in snapshot_retention_deferral_health(0)["detail"]
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, {"status": "complete"}, 0)
        assert snapshot_retention_deferral_health(0) is None


if __name__ == "__main__":
    test_snapshot_deferral_preserves_failure_until_success()
