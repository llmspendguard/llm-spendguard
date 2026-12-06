"""Exercise orphan cancellation with Darwin zombie-group OS behavior."""
import errno
import os
from pathlib import Path
import sys
from unittest import mock

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home("sg-darwin-orphan-cancel-")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from spendguard.manage.token_operations import delegate_jobs, execution_journal, process_group_reaper  # noqa: E402

DARWIN_ORPHAN_TEST_PID = os.getpid()
DARWIN_ORPHAN_TEST_JOB = "darwin-orphan-test"


def assert_darwin_orphan_cancel_reaps():
    job = {"state": "running", "execution_id": DARWIN_ORPHAN_TEST_JOB}
    execution = {"state": "running", "worker_pid": DARWIN_ORPHAN_TEST_PID}
    signals = []
    def darwin_orphan_group_signal(_group, sig):
        signals.append(sig)
        if sig == process_group_reaper.PROCESS_GROUP_LIVENESS_PROBE_SIGNAL and len(signals) > 1:
            raise PermissionError(errno.EPERM, "zombie group")
    with mock.patch.object(process_group_reaper.sys, "platform", "darwin"), \
         mock.patch.object(delegate_jobs, "read_delegate_job", return_value=job), \
         mock.patch.object(execution_journal, "recover_durable_execution", return_value=execution), \
         mock.patch.object(process_group_reaper.psutil, "Process", side_effect=process_group_reaper.psutil.NoSuchProcess(DARWIN_ORPHAN_TEST_PID)), \
         mock.patch.object(process_group_reaper.psutil, "process_iter", return_value=[mock.Mock(pid=DARWIN_ORPHAN_TEST_PID)]), \
         mock.patch.object(process_group_reaper.os, "getpgid", side_effect=ProcessLookupError(errno.ESRCH, "zombie")), \
         mock.patch.object(process_group_reaper.os, "killpg", side_effect=darwin_orphan_group_signal), \
         mock.patch.object(execution_journal, "claim_durable_execution_cancellation", return_value={"state": "cancelling"}), \
         mock.patch.object(execution_journal, "terminalize_durable_execution", return_value={"state": "killed"}), \
         mock.patch.object(delegate_jobs, "finish_delegate_job"), \
         mock.patch.object(delegate_jobs, "read_delegate_job_result", return_value={"state": "killed"}):
        assert delegate_jobs.cancel_delegate_job(DARWIN_ORPHAN_TEST_JOB)["state"] == "killed"
        assert len(signals) >= 3


def assert_darwin_orphan_recovery_preserves_live_group():
    record = {"worker_pid": DARWIN_ORPHAN_TEST_PID}
    with mock.patch.object(execution_journal, "_durable_execution_owner_alive", return_value=False), \
         mock.patch.object(process_group_reaper.os, "killpg", return_value=None):
        assert execution_journal._durable_execution_has_live_process(record)


def assert_darwin_vanished_group_is_not_killed():
    warnings = []
    with mock.patch.object(process_group_reaper.os, "killpg", side_effect=ProcessLookupError):
        assert not process_group_reaper.reap_process_group_bounded(
            DARWIN_ORPHAN_TEST_PID, 0, 0, 0, DARWIN_ORPHAN_TEST_JOB,
            emit_warning=warnings.append, require_signal=True)


if __name__ == "__main__":
    assert_darwin_orphan_recovery_preserves_live_group()
    assert_darwin_vanished_group_is_not_killed()
    # Exercise the Darwin simulation even when this script runs on Linux CI.
    with mock.patch.object(process_group_reaper.sys, "platform", "linux"):
        assert_darwin_orphan_cancel_reaps()
    print("Darwin orphan cancel guard: passed")
