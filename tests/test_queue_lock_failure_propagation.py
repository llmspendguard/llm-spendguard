"""Background queue lock mechanism failures are process failures, not deferrals."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import errno
import fcntl
import os
import subprocess
import sys
import time
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform import BackgroundOwnerLockError
from spendguard.platform import fleet

LOCK_FAILURE_MESSAGE = "injected lock mechanism failure"


def assert_queue_lock_failure(operation):
    try:
        operation()
    except BackgroundOwnerLockError as error:
        assert LOCK_FAILURE_MESSAGE in str(error), str(error)
    else:
        raise AssertionError("lock mechanism failure was swallowed")


def test_shared_status_lock_failure_escapes_regular_maintenance():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "_acquire_queue_file_lock", return_value=None), \
            patch.object(fcntl, "flock", side_effect=OSError(errno.ENOLCK, LOCK_FAILURE_MESSAGE)):
        assert_queue_lock_failure(lambda: lane_queue.run_queue_background_maintenance(deadline_at=float("inf")))


def test_shared_status_lock_failure_escapes_snapshot_publication():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
            patch.object(lane_queue, "_release_drain_lock"), \
            patch.object(lane_queue, "_acquire_queue_file_lock", return_value=2), \
            patch.object(lane_queue, "_release_queue_file_lock"), \
            patch.object(lane_queue, "maintain_ledger_space_report"), \
            patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=lambda name, operation, **kwargs: operation() if name == "full_snapshot_retention" else {}), \
            patch("spendguard.manage.admission.retain_verified_full_snapshots", side_effect=lambda **kwargs: lane_queue.record_background_maintenance_outcome("full_snapshot_retention", {}, 0, snapshot_locked_started_ns=1)), \
            patch.object(fcntl, "flock", side_effect=OSError(errno.ENOLCK, LOCK_FAILURE_MESSAGE)):
        assert_queue_lock_failure(lambda: lane_queue.run_queue_background_maintenance(deadline_at=float("inf")))


def test_drain_lock_failure_escapes_tick_and_contention_defers():
    with patch.object(lane_queue, "queue_management_plan", return_value={"ready_pending": 0}), \
            patch.object(lane_queue, "_overloaded", return_value=False), \
            patch.object(lane_queue, "_acquire_queue_file_lock", side_effect=BackgroundOwnerLockError(LOCK_FAILURE_MESSAGE)), \
            patch.object(lane_queue, "record_background_maintenance_outcome"):
        assert_queue_lock_failure(lambda: lane_queue.manage_queue_tick(execute=True, process=False, background_maintenance=True))
    with patch.object(lane_queue, "_acquire_drain_lock", return_value=None):
        assert lane_queue.run_queue_background_maintenance() == []


def test_recorded_operation_does_not_mask_lock_failure():
    with patch.object(lane_queue, "record_background_maintenance_outcome", side_effect=RuntimeError("recording failed")):
        def fail_operation():
            raise BackgroundOwnerLockError(LOCK_FAILURE_MESSAGE)
        assert_queue_lock_failure(lambda: lane_queue.run_recorded_background_maintenance("ledger", fail_operation))


def test_later_ledger_lock_failure_is_not_masked_by_earlier_error():
    connection = MagicMock(in_transaction=False)
    with tempfile.TemporaryDirectory() as directory, \
            patch.object(lane_queue.config, "db_path", return_value=Path(directory)), \
            patch.object(lane_queue.config, "open_ledger_maintenance_connection", return_value=connection), \
            patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=[
                ValueError("earlier failure"), BackgroundOwnerLockError(LOCK_FAILURE_MESSAGE)]):
        assert_queue_lock_failure(lambda: lane_queue.maintain_retired_ledger_storage(deadline_at=float("inf")))


def test_queue_lock_release_failure_propagates():
    with patch("os.close", side_effect=OSError(errno.EIO, LOCK_FAILURE_MESSAGE)):
        assert_queue_lock_failure(lambda: lane_queue._release_queue_file_lock(1))


def test_launchd_cli_lock_failure_is_red_in_health():
    with tempfile.TemporaryDirectory() as directory:
        environment = dict(os.environ, HOME=directory, SPENDGUARD_HOME=directory,
                           PYTHONUSERBASE=directory, QUEUE_LOCK_FAILURE=LOCK_FAILURE_MESSAGE)
        program = """
import errno, fcntl, os, pathlib, runpy, sys
from spendguard.manage.token_operations import lane_queue
from spendguard.platform import fleet
lane_queue._queue_db().close()
original_flock = fcntl.flock
status_lock = pathlib.Path(os.environ['SPENDGUARD_HOME']) / (lane_queue.MAINTENANCE_STATUS_FILENAME + '.lock')
failed = False
def fail_status_lock(descriptor, operation):
    global failed
    try:
        same = os.path.samestat(os.fstat(descriptor if isinstance(descriptor, int) else descriptor.fileno()), status_lock.stat())
    except FileNotFoundError:
        same = False
    if same and not failed:
        failed = True
        raise OSError(errno.ENOLCK, os.environ['QUEUE_LOCK_FAILURE'])
    return original_flock(descriptor, operation)
fcntl.flock = fail_status_lock
sys.argv = [fleet.FLEET_CLI_MODULE, *fleet.QUEUE_MANAGE_LAUNCHD_COMMAND_ARGUMENTS]
runpy.run_module(fleet.FLEET_CLI_MODULE, run_name='__main__')
"""
        process = subprocess.run([sys.executable, "-c", program], env=environment,
                                 capture_output=True, text=True, check=False)
        assert process.returncode != 0, (process.stdout, process.stderr)
        assert LOCK_FAILURE_MESSAGE in process.stderr, (process.returncode, process.stdout, process.stderr)
        assert "maintenance status lock:" in process.stderr, process.stderr
        with patch.object(fleet, "launchd_health_exit_and_pid", return_value=(process.returncode, None, None)), \
                patch.object(fleet, "launchd_health_record_run_observation", return_value=None), \
                patch.object(fleet, "launchd_health_recorded_skip", return_value=None):
            health = fleet.launchd_health_inspect_job(
                fleet.QUEUE_MANAGE_LAUNCHD_LABEL, {"ProgramArguments": [sys.executable]},
                os.getuid(), time.time(), 1)
        assert health["status"] == "RED", health
        assert str(process.returncode) in health["detail"], health


if __name__ == "__main__":
    test_shared_status_lock_failure_escapes_regular_maintenance()
    test_shared_status_lock_failure_escapes_snapshot_publication()
    test_drain_lock_failure_escapes_tick_and_contention_defers()
    test_recorded_operation_does_not_mask_lock_failure()
    test_later_ledger_lock_failure_is_not_masked_by_earlier_error()
    test_queue_lock_release_failure_propagates()
    test_launchd_cli_lock_failure_is_red_in_health()
