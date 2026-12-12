"""Lease owners observed with a different psutil version remain protected."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home("sg-lease-version-")
import datetime
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

from _pytest_fixture_bridge import run_pytest_style


import psutil

from spendguard import delegate_jobs, warm_stdio_daemon

LEASE_VERSION_THREAD = "lease-version-thread"
LEASE_VERSION_FOREIGN = "different-version"
LEASE_VERSION_AGE_S = 120
LEASE_VERSION_BIRTH_SHIFT_S = 10
LEASE_VERSION_SETTINGS = {"enabled": True, "success_grace_s": 0, "failure_grace_s": 0,
                          "max_per_pass": 1, "delete_timeout_s": 1, "max_delete_attempts": 1}


def test_lease_reaper_preserves_owner_under_psutil_version_skew(tmp_path, monkeypatch):
    monkeypatch.setattr(delegate_jobs, "delegate_jobs_database_path", lambda: tmp_path / "jobs.db")
    now = datetime.datetime.now(datetime.timezone.utc)
    job = delegate_jobs.create_delegate_job(kind="agentic", task_fingerprint=tmp_path.name,
                                             cwd=str(tmp_path), provider="codex", intent="test", dirty_before=set())
    delegate_jobs.finish_delegate_job(job, state="done", result_payload={"thread": LEASE_VERSION_THREAD})
    delegate_jobs.register_codex_session_lease(LEASE_VERSION_THREAD, os.getpid())
    with delegate_jobs._open_delegate_jobs_connection() as connection:
        connection.execute("UPDATE delegate_jobs SET updated_ts=? WHERE job_id=?",
                           ((now - datetime.timedelta(seconds=LEASE_VERSION_AGE_S)).isoformat(), job))
        connection.execute("UPDATE delegate_codex_session_leases SET worker_birth=?,worker_psutil_version=? "
                           "WHERE thread_id=?", (psutil.Process().create_time() - LEASE_VERSION_BIRTH_SHIFT_S,
                                                LEASE_VERSION_FOREIGN, LEASE_VERSION_THREAD))
    with patch.object(delegate_jobs.config, "codex_session_reap_settings", return_value=LEASE_VERSION_SETTINGS), \
            patch.object(delegate_jobs.config, "lane_exec_env", return_value={}), \
            patch.object(delegate_jobs.subprocess, "run", return_value=SimpleNamespace(returncode=0, stderr="")) as delete:
        result = delegate_jobs.reap_terminal_codex_sessions(
            now=now, executable="codex", owner_identity_state=warm_stdio_daemon._warm_owner_identity_state,
            dead_identity=warm_stdio_daemon.WARM_OWNER_IDENTITY_DEAD)
    assert not result["reaped"], result
    delete.assert_not_called()


if __name__ == "__main__":
    status = run_pytest_style(globals())
    if not status:
        print("PASS: lease owner protected across psutil versions")
    sys.exit(status)
