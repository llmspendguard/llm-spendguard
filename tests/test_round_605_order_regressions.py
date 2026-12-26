"""Regression coverage for serialized outcomes, lock failures, and launchd evidence."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)

import json
import errno
import fcntl
import tempfile
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard.manage.token_operations import lane_queue
from spendguard.platform import fleet, BackgroundOwnerLockError
from spendguard.platform.full_snapshot_retention import publish_snapshot_maintenance_outcome, read_snapshot_maintenance_status


def test_round605_snapshot_clock_reversal_keeps_latest():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'status.json'
        publish_snapshot_maintenance_outcome(path, {'timestamp': 200, 'result': {'status': 'complete'}})
        publish_snapshot_maintenance_outcome(path, {'timestamp': 100, 'error': {'message': 'new failure'}})
        latest = read_snapshot_maintenance_status(path)['latest']['full_snapshot_retention']
        assert latest.get('error', {}).get('message') == 'new failure'
        assert latest['sequence'] == 2


def test_round605_status_lock_close_failure_is_lock_error():
    with tempfile.TemporaryDirectory() as directory, patch('spendguard.store.configuration.home_dir', return_value=Path(directory)):
        original_open = Path.open
        class BrokenClose:
            def __init__(self, stream):
                self.stream = stream
            def fileno(self):
                return self.stream.fileno()
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.stream.close()
                raise OSError('close failed')
            def close(self):
                self.stream.close()
                raise OSError('close failed')
        def open_with_broken_close(path, *args, **kwargs):
            stream = original_open(path, *args, **kwargs)
            return BrokenClose(stream) if path.suffix == '.lock' else stream
        with patch.object(Path, 'open', open_with_broken_close):
            try:
                lane_queue.record_background_maintenance_outcome('fixture', {}, 0)
            except BackgroundOwnerLockError:
                pass
            else:
                raise AssertionError('close failure must propagate as lock error')


def run_round605_close_failure_cli_child():
    from spendguard.interface.cli import manage_lane_queue_cli
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch.object(lane_queue, "queue_management_plan", return_value={"ready_pending": 0}), \
            patch.object(lane_queue, "_overloaded", return_value=False), \
            patch.object(lane_queue, "run_queue_background_maintenance", side_effect=lambda **_: lane_queue.record_background_maintenance_outcome("fixture", {}, 0)), \
            patch.object(lane_queue, "reclaim_expired_leases", return_value={}), \
            patch.object(lane_queue, "purge", return_value={}), \
            patch.object(lane_queue, "queue_depth", return_value={}):
        original_open = Path.open
        close_failures = []
        class CloseFailureFile:
            def __init__(self, stream):
                self.stream = stream
            def fileno(self):
                return self.stream.fileno()
            def close(self):
                self.stream.close()
                if not close_failures:
                    close_failures.append(True)
                    raise OSError("close failed")
            def __enter__(self):
                return self
            def __exit__(self, *_):
                self.close()
        def broken_lock_open(path, *args, **kwargs):
            stream = original_open(path, *args, **kwargs)
            return CloseFailureFile(stream) if path.suffix == ".lock" else stream
        with patch.object(Path, "open", broken_lock_open):
            return manage_lane_queue_cli(["--execute", "--no-process", "--json"])


def test_round605_close_failure_exits_nonzero():
    process = subprocess.run([sys.executable, __file__, "close-failure-child"], capture_output=True, text=True)
    assert process.returncode != 0, process.stdout + process.stderr
    assert "close failed" in process.stderr, process.stdout + process.stderr


def test_round605_status_lock_contention_defers_at_deadline():
    with tempfile.TemporaryDirectory() as directory, patch('spendguard.store.configuration.home_dir', return_value=Path(directory)), \
            patch.object(fcntl, 'flock', side_effect=BlockingIOError(errno.EAGAIN, 'held')):
        lane_queue.record_background_maintenance_outcome('fixture', {}, 0, deadline_at=time.monotonic())
        assert not (Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME).exists()


def test_round605_status_lock_does_not_retry_after_deadline():
    with tempfile.TemporaryDirectory() as directory, patch('spendguard.store.configuration.home_dir', return_value=Path(directory)), \
            patch.object(fcntl, 'flock', side_effect=BlockingIOError(errno.EAGAIN, 'held')) as acquire, \
            patch.object(lane_queue, "time", private_module_time(lane_queue, monotonic=Mock(side_effect=[0, 2]))), \
            patch.object(lane_queue, "time", private_module_time(lane_queue, sleep=Mock())):
        lane_queue.record_background_maintenance_outcome('fixture', {}, 0, deadline_at=1)
        assert acquire.call_count == 1
        assert not (Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME).exists()


def test_round605_nonobject_observation_keeps_nonzero_exit_red():
    with tempfile.TemporaryDirectory() as directory, patch.object(fleet.config, 'HOME', Path(directory)), \
            patch.object(fleet, 'launchd_health_exit_and_pid', return_value=(7, None, None, 1)):
        (Path(directory) / fleet.LAUNCHD_HEALTH_OBSERVATIONS_FILENAME).write_text('[]')
        result = fleet.launchd_health_inspect_job('fixture', {'ProgramArguments': [__file__]}, 1, time.time(), 1)
        assert result['status'] == 'RED' and result['last_exit_code'] == 7
        assert 'observation' in result.get('observation_error', '').lower()


def test_round605_malformed_observation_fields_keep_nonzero_exit_red():
    with tempfile.TemporaryDirectory() as directory, patch.object(fleet.config, 'HOME', Path(directory)), \
            patch.object(fleet, 'launchd_health_exit_and_pid', return_value=(7, None, None, 1)):
        path = Path(directory) / fleet.LAUNCHD_HEALTH_OBSERVATIONS_FILENAME
        for field, value in (("pid_at", "invalid"), ("window_at", 10 ** 1000)):
            observation = {"runs": 1, "observed_at": 1, "activity_at": 1, "window_at": 1,
                           "window_runs": 1, "pid": None, "pid_at": 1, "last_restart_at": 1}
            observation[field] = value
            path.write_text(json.dumps({"1:fixture": observation}))
            result = fleet.launchd_health_inspect_job('fixture', {'ProgramArguments': [__file__]}, 1, 2, 1)
            assert result['status'] == 'RED' and result['last_exit_code'] == 7, result
            assert field in result.get('observation_error', ''), result
        path.write_text(json.dumps({"1:fixture": None}))
        result = fleet.launchd_health_inspect_job('fixture', {'ProgramArguments': [__file__]}, 1, 2, 1)
        assert result['status'] == 'RED' and result['last_exit_code'] == 7, result
        assert 'entry' in result.get('observation_error', ''), result


if __name__ == '__main__' and len(sys.argv) > 1:
    sys.exit(run_round605_close_failure_cli_child())

if __name__ == '__main__':
    import traceback
    failures = []
    for test in (test_round605_snapshot_clock_reversal_keeps_latest,
                 test_round605_status_lock_close_failure_is_lock_error,
                 test_round605_close_failure_exits_nonzero,
                 test_round605_status_lock_contention_defers_at_deadline,
                 test_round605_status_lock_does_not_retry_after_deadline,
                 test_round605_nonobject_observation_keeps_nonzero_exit_red,
                 test_round605_malformed_observation_fields_keep_nonzero_exit_red):
        try:
            test()
        except Exception:
            failures.append(test.__name__)
            traceback.print_exc()
    if failures:
        raise AssertionError(f"Failed: {failures}")
