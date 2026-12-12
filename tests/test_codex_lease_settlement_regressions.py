"""Lease lifecycle regressions for failed warm calls and recycled worker PIDs."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home("sg-lease-regression-")
import datetime
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

from _pytest_fixture_bridge import run_pytest_style


import psutil
import pytest

from spendguard import codex_daemon, delegate_jobs, warm_stdio_daemon

LEASE_TEST_TIMEOUT_S = 0.01
LEASE_TEST_THREAD = "lease-regression-thread"
LEASE_TEST_AGE_S = 120
LEASE_TEST_BIRTH_SHIFT_S = 10


@pytest.mark.parametrize("failure", ["timeout", "dead_pipe"])
def test_warm_failed_call_settles_registered_lease(failure):
    worker = codex_daemon._CodexDaemon()
    def lease_failure_write(process, message):
        if failure == "dead_pipe":
            raise BrokenPipeError()
    with patch.object(worker, "ensure_running", return_value=SimpleNamespace(pid=os.getpid())), \
            patch.object(worker, "_write_rpc", side_effect=lease_failure_write), \
            patch.object(worker, "shutdown"), patch.object(worker, "_schedule_idle_shutdown"), \
            patch("spendguard.delegate_jobs.register_codex_session_lease"), \
            patch("spendguard.delegate_jobs.settle_codex_session_lease") as settle:
        result = worker.run_warm("fixture", thread=LEASE_TEST_THREAD, timeout=LEASE_TEST_TIMEOUT_S)
    assert result["error"]
    settle.assert_called_with(LEASE_TEST_THREAD, os.getpid(), release=False)


def test_reaper_releases_lease_when_pid_birth_differs(tmp_path, monkeypatch):
    monkeypatch.setattr(delegate_jobs, "delegate_jobs_database_path", lambda: tmp_path / "jobs.db")
    now = datetime.datetime.now(datetime.timezone.utc)
    settings = {"enabled": True, "success_grace_s": 0, "failure_grace_s": 0,
                "max_per_pass": 1, "delete_timeout_s": 1, "max_delete_attempts": 1}
    job = delegate_jobs.create_delegate_job(kind="agentic", task_fingerprint=tmp_path.name,
                                             cwd=str(tmp_path), provider="codex", intent="test", dirty_before=set())
    delegate_jobs.finish_delegate_job(job, state="done", result_payload={"thread": LEASE_TEST_THREAD})
    delegate_jobs.register_codex_session_lease(LEASE_TEST_THREAD, os.getpid())
    with delegate_jobs._open_delegate_jobs_connection() as connection:
        connection.execute("UPDATE delegate_jobs SET updated_ts=? WHERE job_id=?",
                           ((now - datetime.timedelta(seconds=LEASE_TEST_AGE_S)).isoformat(), job))
        connection.execute("UPDATE delegate_codex_session_leases SET worker_birth=? WHERE thread_id=?",
                           (psutil.Process().create_time() - LEASE_TEST_BIRTH_SHIFT_S, LEASE_TEST_THREAD))
    with patch.object(delegate_jobs.config, "codex_session_reap_settings", return_value=settings), \
            patch.object(delegate_jobs.config, "lane_exec_env", return_value={}), \
            patch.object(delegate_jobs.subprocess, "run", return_value=SimpleNamespace(returncode=0, stderr="")):
        result = delegate_jobs.reap_terminal_codex_sessions(
            now=now, executable="codex", owner_identity_state=warm_stdio_daemon._warm_owner_identity_state,
            dead_identity=warm_stdio_daemon.WARM_OWNER_IDENTITY_DEAD)
    assert result["reaped"] == [job], result


if __name__ == "__main__":
    sys.exit(run_pytest_style(globals()))
