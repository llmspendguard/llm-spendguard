"""Independent snapshot failure records survive process concurrency."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import json
import multiprocessing
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue

WRITER_COUNT = 12
SNAPSHOT_OWNER = "full_snapshot_retention"
FAILURES_SUFFIX = ".snapshot-failures"


def _write_snapshot_failure_for_process_test(index, barrier):
    barrier.wait()
    lane_queue.record_background_maintenance_outcome(
        SNAPSHOT_OWNER, None, 0, {"class": "LockFailure", "message": str(index)})


def test_snapshot_process_writers_preserve_each_failure_file():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        context = multiprocessing.get_context("fork")
        barrier = context.Barrier(WRITER_COUNT)
        processes = [context.Process(target=_write_snapshot_failure_for_process_test, args=(index, barrier))
                     for index in range(WRITER_COUNT)]
        try:
            for process in processes:
                process.start()
            for process in processes:
                process.join()
                assert process.exitcode == 0, process.exitcode
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join()
        status = Path(home) / lane_queue.MAINTENANCE_STATUS_FILENAME
        failures = status.with_name(status.name + FAILURES_SUFFIX)
        events = [json.loads(path.read_text()) for path in failures.iterdir()]
        assert sorted(int(event["error"]["message"]) for event in events) == list(range(WRITER_COUNT))


def test_snapshot_failure_file_preserves_oversized_detail():
    with tempfile.TemporaryDirectory() as home, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(home)):
        detail = "detail" * os.pathconf(home, "PC_PIPE_BUF")
        lane_queue.record_background_maintenance_outcome(SNAPSHOT_OWNER, None, 0, RuntimeError(detail))
        status = Path(home) / lane_queue.MAINTENANCE_STATUS_FILENAME
        failures = list(status.with_name(status.name + FAILURES_SUFFIX).iterdir())
        assert len(failures) == 1
        assert json.loads(failures[0].read_text())["error"]["message"] == detail


if __name__ == "__main__":
    test_snapshot_process_writers_preserve_each_failure_file()
    test_snapshot_failure_file_preserves_oversized_detail()
