"""Direct regression checks for session deletion claims and writer contention."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home("sg-reap-claims-")
import datetime
import os
import multiprocessing
from multiprocessing.connection import wait
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch
import uuid
import psutil
from _runner_budget_calibration import scaled_test_hang_guard_seconds


os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
from spendguard import config, delegate_jobs, warm_stdio_daemon  # noqa: E402

REAP_CLAIM_WAIT_S = 2
REAP_CLAIM_BUSY_MS = 100
REAP_CLAIM_NO_STARTUP_BUDGET = 0
REAP_CLAIM_OWNER_FAILURE = "claim owner failure sentinel"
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
        # Outlast the wait for the other thread below, so a lease that waited for this deletion is caught.
        assert release.wait(scaled_test_hang_guard_seconds() * 10), "test did not release deletion"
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
            assert entered.wait(scaled_test_hang_guard_seconds()), "deletion did not start"
            writer = threading.Thread(target=register_other_claim_thread)
            writer.start()
            completed_during_delete = finished.wait(scaled_test_hang_guard_seconds())
            try:
                delegate_jobs.register_codex_session_lease(target, os.getpid())
            except RuntimeError as error:
                same_error = str(error)
            else:
                same_error = None
        finally:
            release.set()
            reaper.join(scaled_test_hang_guard_seconds())
            writer.join(scaled_test_hang_guard_seconds())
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
    ready.send(True)
    threading.Event().wait()


def start_reap_claim_owner_capturing_stderr(owner, stderr_path):
    stderr_fd = sys.__stderr__.fileno()
    saved_stderr_fd = os.dup(stderr_fd)
    try:
        with open(stderr_path, "w", encoding="utf-8") as stderr_file:
            os.dup2(stderr_file.fileno(), stderr_fd)
            owner.start()
    finally:
        os.dup2(saved_stderr_fd, stderr_fd)
        os.close(saved_stderr_fd)


def await_reap_claim_owner(owner, ready, stderr_path):
    wait([ready, owner.sentinel])
    if ready.poll():
        try:
            if ready.recv():
                return
        except EOFError:
            pass
    owner.join()
    stderr = Path(stderr_path).read_text(encoding="utf-8") if Path(stderr_path).exists() else ""
    raise AssertionError(f"claim owner exited before starting (exit code {owner.exitcode}); stderr:\n{stderr}")


def check_reap_claim_dead_owner_recovery():
    job_id, target = create_reap_claim_fixture()
    with tempfile.TemporaryDirectory() as directory:
        stderr_path = Path(directory) / "owner-stderr"
        context = multiprocessing.get_context("spawn")
        ready, sender = context.Pipe(duplex=False)
        owner = context.Process(target=install_claim_before_reaper_is_killed,
                                        args=(target, sender))
        start_reap_claim_owner_capturing_stderr(owner, stderr_path)
        sender.close()
        try:
            await_reap_claim_owner(owner, ready, stderr_path)
        finally:
            if owner.is_alive():
                owner.terminate()
            owner.join()
            ready.close()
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


def check_reap_claim_owner_without_startup_budget():
    with patch.dict(globals(), {"REAP_CLAIM_WAIT_S": REAP_CLAIM_NO_STARTUP_BUDGET}):
        check_reap_claim_dead_owner_recovery()


def fail_reap_claim_owner_for_stderr(stderr_path, sender):
    raise RuntimeError(REAP_CLAIM_OWNER_FAILURE)


def check_reap_claim_owner_exit_reports_stderr():
    with tempfile.TemporaryDirectory() as directory:
        stderr_path = Path(directory) / "owner-stderr"
        context = multiprocessing.get_context("spawn")
        ready, sender = context.Pipe(duplex=False)
        owner = context.Process(target=fail_reap_claim_owner_for_stderr, args=(stderr_path, sender))
        start_reap_claim_owner_capturing_stderr(owner, stderr_path)
        sender.close()
        try:
            try:
                await_reap_claim_owner(owner, ready, stderr_path)
            except AssertionError as error:
                assert REAP_CLAIM_OWNER_FAILURE in str(error), str(error)
            else:
                raise AssertionError("exited claim owner was accepted as started")
        finally:
            if owner.is_alive():
                owner.terminate()
            owner.join()
            ready.close()


def reject_reap_claim_owner_bootstrap():
    raise RuntimeError(REAP_CLAIM_OWNER_FAILURE)


class ReapClaimOwnerBootstrapFailure:
    def __reduce__(self):
        return reject_reap_claim_owner_bootstrap, ()


def check_reap_claim_owner_bootstrap_stderr():
    with tempfile.TemporaryDirectory() as directory:
        stderr_path = Path(directory) / "owner-stderr"
        context = multiprocessing.get_context("spawn")
        ready, sender = context.Pipe(duplex=False)
        owner = context.Process(target=fail_reap_claim_owner_for_stderr,
                                args=(ReapClaimOwnerBootstrapFailure(), sender))
        start_reap_claim_owner_capturing_stderr(owner, stderr_path)
        sender.close()
        try:
            try:
                await_reap_claim_owner(owner, ready, stderr_path)
            except AssertionError as error:
                assert REAP_CLAIM_OWNER_FAILURE in str(error), str(error)
            else:
                raise AssertionError("failed bootstrap was accepted as started")
        finally:
            if owner.is_alive():
                owner.terminate()
            owner.join()
            ready.close()


if __name__ == "__main__":
    check_reap_claim_concurrent_leases()
    check_reap_claim_owner_without_startup_budget()
    check_reap_claim_owner_exit_reports_stderr()
    check_reap_claim_owner_bootstrap_stderr()
