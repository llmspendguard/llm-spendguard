"""Lease lifecycle regressions for failed warm calls and recycled worker PIDs."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home("sg-lease-regression-")
import datetime
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

from _pytest_fixture_bridge import run_pytest_style


import psutil
import pytest

from spendguard import codex_daemon, config, delegate_jobs, warm_stdio_daemon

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
    delegate_jobs.replay_codex_session_lease_journal()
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


def prepare_lease_journal_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(delegate_jobs, "delegate_jobs_database_path", lambda: tmp_path / "jobs.db")
    with delegate_jobs._open_delegate_jobs_connection():
        pass


def journal_failed_lease_fixture(thread_id):
    with patch.object(delegate_jobs, "_open_delegate_jobs_connection",
                      side_effect=config.LedgerConnectionLimitError("fixture connection refusal")):
        delegate_jobs.register_codex_session_lease(thread_id, os.getpid())


def read_journal_lease_fixture(thread_id):
    with delegate_jobs._open_delegate_jobs_connection() as connection:
        return connection.execute("SELECT active FROM delegate_codex_session_leases WHERE thread_id=?",
                                  (thread_id,)).fetchall()


def test_connection_refusal_does_not_fail_warm_turn(tmp_path, monkeypatch):
    prepare_lease_journal_fixture(tmp_path, monkeypatch)
    worker = codex_daemon._CodexDaemon()

    def reply_to_journal_turn(process, message):
        waiter = worker._waiters[message["id"]]
        if message["method"] == "thread/resume":
            response = {"result": {"thread": {"id": LEASE_TEST_THREAD}, "sandbox": {"type": "readOnly"}}}
        else:
            response = {"result": {"turn": {"id": LEASE_TEST_THREAD}}}
            worker._on_response(waiter, response)
            waiter["texts"].append("fixture answer")
            worker._route_notification({"method": "turn/completed", "params": {
                "threadId": LEASE_TEST_THREAD, "turn": {"id": LEASE_TEST_THREAD, "status": "completed"}}})
        waiter["msg"] = response
        waiter["event"].set()

    with patch.object(worker, "ensure_running", return_value=SimpleNamespace(pid=os.getpid())), \
            patch.object(worker, "_write_rpc", side_effect=reply_to_journal_turn), \
            patch.object(worker, "_schedule_idle_shutdown"), \
            patch.object(delegate_jobs, "_open_delegate_jobs_connection",
                         side_effect=config.LedgerConnectionLimitError("fixture connection refusal")):
        result = worker.run_warm("fixture", thread=LEASE_TEST_THREAD, timeout=LEASE_TEST_TIMEOUT_S)
    assert result["text"] == "fixture answer" and result["error"] is None


def test_journal_pending_lease_prevents_reaping(tmp_path, monkeypatch):
    prepare_lease_journal_fixture(tmp_path, monkeypatch)
    job = delegate_jobs.create_delegate_job(kind="agentic", task_fingerprint=tmp_path.name,
                                             cwd=str(tmp_path), provider="codex", intent="test", dirty_before=set())
    delegate_jobs.finish_delegate_job(job, state="done", result_payload={"thread": LEASE_TEST_THREAD})
    journal_failed_lease_fixture(LEASE_TEST_THREAD)
    settings = {"enabled": True, "success_grace_s": 0, "failure_grace_s": 0,
                "max_per_pass": 1, "delete_timeout_s": 1, "max_delete_attempts": 1}
    with patch.object(config, "codex_session_reap_settings", return_value=settings), \
            patch.object(config, "lane_exec_env", return_value={}), \
            patch.object(delegate_jobs.subprocess, "run") as deletion:
        report = delegate_jobs.reap_terminal_codex_sessions(
            now=datetime.datetime.now(datetime.timezone.utc), executable="codex",
            owner_identity_state=warm_stdio_daemon._warm_owner_identity_state,
            dead_identity=warm_stdio_daemon.WARM_OWNER_IDENTITY_DEAD)
    assert not report["reaped"] and not report["errors"], report
    deletion.assert_not_called()


def test_journal_replay_does_not_resurrect_reaped_session(tmp_path, monkeypatch):
    prepare_lease_journal_fixture(tmp_path, monkeypatch)
    job = delegate_jobs.create_delegate_job(kind="agentic", task_fingerprint=tmp_path.name,
                                             cwd=str(tmp_path), provider="codex", intent="test", dirty_before=set())
    delegate_jobs.finish_delegate_job(job, state="done", result_payload={"thread": LEASE_TEST_THREAD})
    settings = {"enabled": True, "success_grace_s": 0, "failure_grace_s": 0,
                "max_per_pass": 1, "delete_timeout_s": 1, "max_delete_attempts": 1}
    with patch.object(config, "codex_session_reap_settings", return_value=settings), \
            patch.object(config, "lane_exec_env", return_value={}), \
            patch.object(delegate_jobs.subprocess, "run", return_value=SimpleNamespace(returncode=0, stderr="")):
        report = delegate_jobs.reap_terminal_codex_sessions(
            now=datetime.datetime.now(datetime.timezone.utc), executable="codex",
            owner_identity_state=warm_stdio_daemon._warm_owner_identity_state,
            dead_identity=warm_stdio_daemon.WARM_OWNER_IDENTITY_DEAD)
    assert report["reaped"] == [job], report
    journal_failed_lease_fixture(LEASE_TEST_THREAD)
    delegate_jobs.replay_codex_session_lease_journal()
    assert read_journal_lease_fixture(LEASE_TEST_THREAD) == []


def test_journal_replay_is_idempotent_and_preserves_settlement_order(tmp_path, monkeypatch):
    prepare_lease_journal_fixture(tmp_path, monkeypatch)
    journal_failed_lease_fixture(LEASE_TEST_THREAD)
    with patch.object(delegate_jobs, "_open_delegate_jobs_connection",
                      side_effect=config.LedgerConnectionLimitError("fixture connection refusal")):
        delegate_jobs.settle_codex_session_lease(LEASE_TEST_THREAD, os.getpid())
    delegate_jobs.replay_codex_session_lease_journal()
    assert read_journal_lease_fixture(LEASE_TEST_THREAD) == [(0,)]
    delegate_jobs.replay_codex_session_lease_journal()
    assert read_journal_lease_fixture(LEASE_TEST_THREAD) == [(0,)]


def test_lease_intents_use_existing_durable_spend_spool(tmp_path, monkeypatch):
    from spendguard.manage.admission.admission_accessors import resolve_spend_event_retry_paths

    prepare_lease_journal_fixture(tmp_path, monkeypatch)
    journal_failed_lease_fixture(LEASE_TEST_THREAD)
    spool = resolve_spend_event_retry_paths()[0]
    records = [json.loads(line) for line in spool.read_text().splitlines()]
    assert records[-1]["codex_session_lease"]["thread_id"] == LEASE_TEST_THREAD
    assert not (tmp_path / "codex-session-lease-retry.jsonl").exists()


def test_legacy_lease_journal_precedes_shared_journal(tmp_path, monkeypatch):
    prepare_lease_journal_fixture(tmp_path, monkeypatch)
    legacy = tmp_path / "codex-session-lease-retry.jsonl"
    worker = psutil.Process()
    hold = {"action": "hold", "thread_id": LEASE_TEST_THREAD, "worker_pid": os.getpid(),
            "worker_birth": worker.create_time(), "worker_version": psutil.__version__}
    settle = {"action": "settle", "thread_id": LEASE_TEST_THREAD, "worker_pid": os.getpid()}
    legacy.write_text("".join(json.dumps(event) + "\n" for event in (hold, settle)))
    delegate_jobs.register_codex_session_lease(LEASE_TEST_THREAD, os.getpid())
    delegate_jobs.replay_codex_session_lease_journal()
    assert read_journal_lease_fixture(LEASE_TEST_THREAD) == [(1,)]
    assert not legacy.exists()
    assert list(tmp_path.glob(legacy.name + ".migrated*"))


def test_legacy_torn_tail_blocks_reaping_and_newer_lease(tmp_path, monkeypatch):
    prepare_lease_journal_fixture(tmp_path, monkeypatch)
    job = delegate_jobs.create_delegate_job(kind="agentic", task_fingerprint=tmp_path.name,
                                           cwd=str(tmp_path), provider="codex", intent="test", dirty_before=set())
    delegate_jobs.finish_delegate_job(job, state="done", result_payload={"thread": LEASE_TEST_THREAD})
    legacy = tmp_path / "codex-session-lease-retry.jsonl"
    legacy.write_bytes(b'{"action":')
    journal_failed_lease_fixture(LEASE_TEST_THREAD)
    settings = {"enabled": True, "success_grace_s": 0, "failure_grace_s": 0,
                "max_per_pass": 1, "delete_timeout_s": 1, "max_delete_attempts": 1}
    with patch.object(config, "codex_session_reap_settings", return_value=settings), \
            patch.object(delegate_jobs.subprocess, "run") as deletion:
        report = delegate_jobs.reap_terminal_codex_sessions(
            executable="codex", owner_identity_state=warm_stdio_daemon._warm_owner_identity_state,
            dead_identity=warm_stdio_daemon.WARM_OWNER_IDENTITY_DEAD)
    assert not report["reaped"] and not report["errors"], report
    deletion.assert_not_called()
    assert read_journal_lease_fixture(LEASE_TEST_THREAD) == []
    legacy.write_bytes(b"")
    delegate_jobs.replay_codex_session_lease_journal()
    assert read_journal_lease_fixture(LEASE_TEST_THREAD) == [(1,)]
    assert list(tmp_path.glob(legacy.name + ".migrated*"))


if __name__ == "__main__":
    sys.exit(run_pytest_style(globals()))
