"""Snapshot health reads one latest-state file without listing."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform.full_snapshot_retention import snapshot_retention_deferral_health

SNAPSHOT_OWNER = "full_snapshot_retention"
LATEST_SUFFIX = ".snapshot-latest"


def test_snapshot_health_reads_only_latest_state_file():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)):
        lane_queue.record_background_maintenance_outcome(
            SNAPSHOT_OWNER, None, 0, RuntimeError("recorded"), snapshot_locked_started_ns=time.time_ns())
        status = Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME
        latest = status.with_name(status.name + LATEST_SUFFIX)
        original_open = Path.open
        opened = []

        def track_snapshot_open(path, *args, **kwargs):
            opened.append(path)
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", track_snapshot_open), \
                patch.object(Path, "iterdir", side_effect=AssertionError("health scanned directory")), \
                patch("os.scandir", side_effect=AssertionError("health scanned directory")):
            health = snapshot_retention_deferral_health(0)
        assert health["status"] == "RED"
        assert opened == [latest], opened


if __name__ == "__main__":
    test_snapshot_health_reads_only_latest_state_file()
