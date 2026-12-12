"""Direct regression checks for session deletion claims and writer contention."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home("sg-reap-claims-")
import datetime
import os
import multiprocessing
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import patch
import uuid
import psutil


os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
from spendguard import config, delegate_jobs, warm_stdio_daemon  # noqa: E402

REAP_CLAIM_WAIT_S = 2
REAP_CLAIM_BUSY_MS = 100
REAP_CLAIM_SETTINGS = {"enabled": True, "success_grace_s": 0, "failure_grace_s": 0,
                       "max_per_pass": 10, "delete_timeout_s": 10, "max_delete_attempts": 3}


def create_reap_claim_fixture():
    thread_id = str(uuid.uuid4())
    job_id = delegate_jobs.create_delegate_job(kind="agentic", task_fingerprint=uuid.uuid4().hex,
                                                cwd=os.fspath(Path.cwd()), provider="codex",
                                                intent="reap-claim-test", dirty_before=set())
    delegate_jobs.finish_delegate_job(job_id, state="done", result_payload={"execution": {"thread": thread_id}})
    return job_id, thread_id


def invoke_reap_claim_fixture():
    return delegate_jobs.reap_terminal_codex_sessions(
        now=datetime.datetime.now(datetime.timezone.utc), executable=os.fspath(Path.cwd()),
        owner_identity_state=warm_stdio_daemon._warm_owner_identity_state,
        dead_identity=warm_stdio_daemon.WARM_OWNER_IDENTITY_DEAD)


def check_reap_claim_concurrent_leases():
    job_id, target = create_reap_claim_fixture()
    other = str(uuid.uuid4())
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    results = {}

    def slow_claim_deletion(*_args, **_kwargs):
        entered.set()
        assert release.wait(REAP_CLAIM_WAIT_S), "test did not release deletion"
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def run_claim_reaper():
        results["report"] = invoke_reap_claim_fixture()

    def register_other_claim_thread():
        try:
            delegate_jobs.register_codex_session_lease(other, os.getpid())
        except Exception as error:
            results["other_error"] = error
        finally:
            finished.set()

    original_get = config._cfg_get

    def claim_contention_config(section, key, default=None):
        if (section, key) == ("delegate_jobs", "busy_timeout_ms"):
            return REAP_CLAIM_BUSY_MS
        return original_get(section, key, default)

    with patch.object(config, "codex_session_reap_settings", return_value=REAP_CLAIM_SETTINGS), \
            patch.object(config, "_cfg_get", side_effect=claim_contention_config), \
            patch.object(config, "lane_exec_env", return_value={}), \
            patch.object(delegate_jobs.subprocess, "run", side_effect=slow_claim_deletion):
        reaper = threading.Thread(target=run_claim_reaper)
        reaper.start()
        try:
            assert entered.wait(REAP_CLAIM_WAIT_S), "deletion did not start"
            writer = threading.Thread(target=register_other_claim_thread)
            writer.start()
            completed_during_delete = finished.wait(REAP_CLAIM_WAIT_S / 2)
            try:
                delegate_jobs.register_codex_session_lease(target, os.getpid())
            except RuntimeError as error:
                same_error = str(error)
            else:
                same_error = None
        finally:
            release.set()
            reaper.join(REAP_CLAIM_WAIT_S)
            writer.join(REAP_CLAIM_WAIT_S)
        assert completed_during_delete, "different-thread lease waited for deletion"
        assert "other_error" not in results, results.get("other_error")
        assert same_error and "reaping" in same_error, same_error
        assert results["report"]["reaped"] == [job_id], results
        assert not results["report"]["errors"], results
        delegate_jobs.settle_codex_session_lease(other, os.getpid(), release=True)
    print("PASS concurrent deletion: unrelated lease completes; same-thread lease refused; no database lock")


def install_claim_before_reaper_is_killed(target, ready):
    pid = os.getpid()
    with delegate_jobs._open_delegate_jobs_connection() as connection:
        connection.execute("INSERT INTO delegate_codex_session_reap_claims "
                           "(thread_id,owner_pid,owner_birth,owner_psutil_version) VALUES(?,?,?,?)",
                           (target, pid, psutil.Process(pid).create_time(), psutil.__version__))
    ready.set()
    threading.Event().wait(REAP_CLAIM_WAIT_S * 2)


def check_reap_claim_dead_owner_recovery():
    job_id, target = create_reap_claim_fixture()
    ready = multiprocessing.Event()
    owner = multiprocessing.Process(target=install_claim_before_reaper_is_killed, args=(target, ready))
    owner.start()
    try:
        assert ready.wait(REAP_CLAIM_WAIT_S), "claim owner did not start"
    finally:
        owner.terminate()
        owner.join(REAP_CLAIM_WAIT_S)
    assert not owner.is_alive(), "claim owner did not terminate"
    with patch.object(config, "codex_session_reap_settings", return_value=REAP_CLAIM_SETTINGS), \
            patch.object(config, "lane_exec_env", return_value={}), \
            patch.object(delegate_jobs.subprocess, "run", return_value=SimpleNamespace(
                returncode=0, stdout="", stderr="")):
        report = invoke_reap_claim_fixture()
    assert report["reaped"] == [job_id], report
    assert not report["errors"], report
    with delegate_jobs._open_delegate_jobs_connection() as connection:
        assert connection.execute("SELECT 1 FROM delegate_codex_session_reap_claims WHERE thread_id=?",
                                  (target,)).fetchone() is None
    print("PASS killed reaper claim recovered and cleared")


if __name__ == "__main__":
    check_reap_claim_concurrent_leases()
    check_reap_claim_dead_owner_recovery()
