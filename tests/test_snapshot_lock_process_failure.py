"""A broken snapshot owner lock must fail the background process."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard import platform

BackgroundOwnerLockError = getattr(platform, "BackgroundOwnerLockError", RuntimeError)


def test_snapshot_lock_mechanism_failure_raises_without_snapshot_records():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
                patch.object(lane_queue, "_release_drain_lock"), \
                patch.object(lane_queue, "_acquire_queue_file_lock", side_effect=OSError("lock broken")), \
                patch.object(lane_queue, "maintain_ledger_space_report"), \
                patch.object(lane_queue, "record_background_maintenance_outcome"), \
                patch.object(lane_queue, "run_recorded_background_maintenance", return_value={}):
            try:
                lane_queue.run_queue_background_maintenance(deadline_at=float("inf"))
            except BackgroundOwnerLockError as error:
                assert "lock broken" in str(error)
            else:
                raise AssertionError("lock failure must propagate")
        assert not list(home.iterdir())


def test_snapshot_lock_error_escapes_queue_tick():
    with patch.object(lane_queue, "queue_management_plan", return_value={"ready_pending": 0}), \
            patch.object(lane_queue, "_overloaded", return_value=False), \
            patch.object(lane_queue, "run_queue_background_maintenance", side_effect=BackgroundOwnerLockError("lock broken")), \
            patch.object(lane_queue, "record_background_maintenance_outcome"), \
            patch.object(lane_queue, "reclaim_expired_leases", return_value={}), \
            patch.object(lane_queue, "purge", return_value={}):
        try:
            lane_queue.manage_queue_tick(execute=True, process=False, background_maintenance=True)
        except RuntimeError as error:
            assert "lock broken" in str(error)
        else:
            raise AssertionError("lock failure must escape queue tick")


if __name__ == "__main__":
    test_snapshot_lock_mechanism_failure_raises_without_snapshot_records()
    test_snapshot_lock_error_escapes_queue_tick()
