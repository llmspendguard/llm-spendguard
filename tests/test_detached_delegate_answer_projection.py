"""Offline, ordered stand-in proofs for detached answer projection and owner safety."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-detached-answer-projection-")

import os
import json
import subprocess
import sys
import threading
import datetime
import contextlib
import io
from pathlib import Path
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.store.reference_data import lane_registry
from spendguard.generate.execution import (
    antigravity_exec, codex_exec, grok_exec, kimi_exec, zcode_exec)
from spendguard.manage.token_operations import delegate_jobs, delegate_router, execution_journal

# One explicit entry per agentic lane transport, keyed the way lane_registry.LANES names it; an
# agentic lane added to the registry without an entry here fails answer_projection_adapter_module.
ANSWER_PROJECTION_ADAPTER_MODULES = {
    "codex_exec": codex_exec,
    "antigravity_exec": antigravity_exec,
    "zcode_exec": zcode_exec,
    "kimi_exec": kimi_exec,
    "grok_exec": grok_exec,
}


def answer_projection_adapter_module(spec):
    transport_kind = spec.get("agentic_exec") or spec["exec"]
    assert transport_kind in ANSWER_PROJECTION_ADAPTER_MODULES, (
        f"agentic lane adapter missing from ANSWER_PROJECTION_ADAPTER_MODULES: {transport_kind}")
    return ANSWER_PROJECTION_ADAPTER_MODULES[transport_kind]

ANSWER_PROJECTION_TEXT = "stand-in executor answer"
ANSWER_PROJECTION_COMPLETED_TURN = {"turn_completion": "completed"}
ANSWER_PROJECTION_EXECUTED_STATUS = "executed"
ANSWER_PROJECTION_UNRECOVERABLE_REASON = "executor-exited-before-complete-result-was-stored"
ANSWER_PROJECTION_OWNER_CODE = "import sys; sys.stdin.read()"
ANSWER_PROJECTION_WAIT_S = 10
ANSWER_PROJECTION_ESTIMATE_TOKENS = 1
ANSWER_PROJECTION_ZERO_COST = 0
ANSWER_PROJECTION_IMMEDIATE_GRACE_S = 0
ANSWER_PROJECTION_OLD_JOB_DAYS = 1
ANSWER_PROJECTION_YOUNG_ORPHAN_GRACE_DAYS = ANSWER_PROJECTION_OLD_JOB_DAYS + 1
ANSWER_PROJECTION_HANDOFF_PENDING_KEY = "worker_handoff_pending"
ANSWER_PROJECTION_LONGER_LINE_LIMIT = 15
ANSWER_PROJECTION_LONG_TEXT = "\n".join(
    f"finding {index}" for index in range(ANSWER_PROJECTION_LONGER_LINE_LIMIT))


def answer_projection_longer_limit_exceeds_source_default():
    assert ANSWER_PROJECTION_LONGER_LINE_LIMIT > delegate_router._delegate_result_line_limit()


def create_answer_projection_job(provider=None, owner_pid=None, max_lines=None):
    options = {"max_lines": max_lines} if max_lines is not None else {}
    job_id = delegate_jobs.create_delegate_job(
        kind="agentic", task_fingerprint=__name__, cwd=os.getcwd(), provider=provider,
        intent=None, dirty_before=set(), owner_pid=owner_pid, **options)
    return job_id, delegate_jobs._delegate_job_row(job_id)["execution_id"]


def answer_projection_payload(provider=None):
    return {"status": "executed", "execution": {"text": ANSWER_PROJECTION_TEXT, **ANSWER_PROJECTION_COMPLETED_TURN},
            "receipt": {"plan": provider}}


def complete_answer_projection_job(job_id, execution_id, payload):
    execution_journal.persist_durable_execution_payload(execution_id, result=payload, exit_code=0)
    delegate_jobs.finish_delegate_job(job_id, state=delegate_jobs.DELEGATE_JOB_DONE_STATE,
                                      result_payload=payload)


def test_aged_idless_job_is_reclaimed_after_orphan_grace():
    job_id, _ = create_answer_projection_job()
    old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=ANSWER_PROJECTION_OLD_JOB_DAYS)
    with delegate_jobs._open_delegate_jobs_connection(job_id=job_id) as connection:
        connection.execute("UPDATE delegate_jobs SET execution_id=NULL,updated_ts=? WHERE job_id=?",
                           (old.isoformat(), job_id))
    settings = {**delegate_jobs._delegate_jobs_maintenance_settings(),
                "stale_running_grace_s": ANSWER_PROJECTION_IMMEDIATE_GRACE_S,
                "orphan_running_grace_s": ANSWER_PROJECTION_IMMEDIATE_GRACE_S}
    with patch.object(delegate_jobs, "_delegate_jobs_maintenance_settings", return_value=settings), \
            patch.object(delegate_jobs, "_vacuum_delegate_job_free_pages", return_value="not-needed"):
        report = delegate_jobs.maintain_delegate_job_lifecycle(execute=True, retain_payloads=False)
    row = delegate_jobs._delegate_job_row(job_id)
    assert job_id in report["reclaimed"], report
    assert row["state"] == delegate_jobs.DELEGATE_JOB_RECLAIMED_STATE, dict(row)
    assert row["terminal_reason"] == delegate_jobs.DELEGATE_JOB_ORPHAN_REASON, dict(row)


def test_aged_empty_execution_id_is_reclaimed_after_orphan_grace():
    job_id, _ = create_answer_projection_job()
    old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=ANSWER_PROJECTION_OLD_JOB_DAYS)
    with delegate_jobs._open_delegate_jobs_connection(job_id=job_id) as connection:
        connection.execute("UPDATE delegate_jobs SET execution_id='',updated_ts=? WHERE job_id=?",
                           (old.isoformat(), job_id))
    settings = {**delegate_jobs._delegate_jobs_maintenance_settings(),
                "stale_running_grace_s": ANSWER_PROJECTION_IMMEDIATE_GRACE_S,
                "orphan_running_grace_s": ANSWER_PROJECTION_IMMEDIATE_GRACE_S}
    with patch.object(delegate_jobs, "_delegate_jobs_maintenance_settings", return_value=settings), \
            patch.object(delegate_jobs, "_vacuum_delegate_job_free_pages", return_value="not-needed"):
        report = delegate_jobs.maintain_delegate_job_lifecycle(execute=True, retain_payloads=False)
    row = delegate_jobs._delegate_job_row(job_id)
    assert job_id in report["reclaimed"], report
    assert row["state"] == delegate_jobs.DELEGATE_JOB_RECLAIMED_STATE, dict(row)
    assert row["terminal_reason"] == delegate_jobs.DELEGATE_JOB_ORPHAN_REASON, dict(row)


def test_idless_job_inside_orphan_grace_stays_running():
    job_id, _ = create_answer_projection_job()
    old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=ANSWER_PROJECTION_OLD_JOB_DAYS)
    with delegate_jobs._open_delegate_jobs_connection(job_id=job_id) as connection:
        connection.execute("UPDATE delegate_jobs SET execution_id=NULL,updated_ts=? WHERE job_id=?",
                           (old.isoformat(), job_id))
    settings = {**delegate_jobs._delegate_jobs_maintenance_settings(),
                "stale_running_grace_s": ANSWER_PROJECTION_IMMEDIATE_GRACE_S,
                "orphan_running_grace_s": datetime.timedelta(
                    days=ANSWER_PROJECTION_YOUNG_ORPHAN_GRACE_DAYS).total_seconds()}
    with patch.object(delegate_jobs, "_delegate_jobs_maintenance_settings", return_value=settings), \
            patch.object(delegate_jobs, "_vacuum_delegate_job_free_pages", return_value="not-needed"):
        report = delegate_jobs.maintain_delegate_job_lifecycle(execute=True, retain_payloads=False)
    assert job_id in report["skipped"], report
    assert delegate_jobs._delegate_job_row(job_id)["state"] == delegate_jobs.DELEGATE_JOB_RUNNING_STATE


def test_dead_unadopted_handoff_is_settled_from_journal_identity():
    with subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                          stdin=subprocess.PIPE) as launcher:
        job_id, execution_id = create_answer_projection_job(owner_pid=launcher.pid)
        with execution_journal.locked_durable_execution_worker_handoff(execution_id):
            pass
        launcher.kill()
        launcher.wait(ANSWER_PROJECTION_WAIT_S)
    old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=ANSWER_PROJECTION_OLD_JOB_DAYS)
    with delegate_jobs._open_delegate_jobs_connection(job_id=job_id) as connection:
        connection.execute("UPDATE delegate_jobs SET updated_ts=? WHERE job_id=?", (old.isoformat(), job_id))
    settings = {**delegate_jobs._delegate_jobs_maintenance_settings(),
                "stale_running_grace_s": ANSWER_PROJECTION_IMMEDIATE_GRACE_S}
    with patch.object(delegate_jobs, "_delegate_jobs_maintenance_settings", return_value=settings), \
            patch.object(delegate_jobs, "_vacuum_delegate_job_free_pages", return_value="not-needed"):
        report = delegate_jobs.maintain_delegate_job_lifecycle(execute=True, retain_payloads=False)
    row = delegate_jobs._delegate_job_row(job_id)
    assert job_id in report["recovered"], report
    assert row["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE, dict(row)


def test_live_executor_reader_cannot_take_answer():
    job_id, execution_id = create_answer_projection_job()
    release_executor = threading.Event()
    reader_finished = threading.Event()
    executor_finished = threading.Event()
    payload = answer_projection_payload()
    execution_journal.terminalize_durable_execution(execution_id, "lost")

    def finish_after_reader():
        assert release_executor.wait(scaled_test_hang_guard_seconds())
        assert reader_finished.is_set(), "executor was released before the reader completed"
        complete_answer_projection_job(job_id, execution_id, payload)
        executor_finished.set()

    executor = threading.Thread(target=finish_after_reader)
    executor.start()
    try:
        between = delegate_jobs.read_delegate_job_result(job_id)
        assert between["state"] == delegate_jobs.DELEGATE_JOB_RUNNING_STATE, between
        reader_finished.set()
    finally:
        release_executor.set()
        executor.join(scaled_test_hang_guard_seconds())
    assert not executor.is_alive()
    assert executor_finished.is_set()
    final = delegate_jobs.read_delegate_job_result(job_id)
    assert final == {**payload, "state": delegate_jobs.DELEGATE_JOB_DONE_STATE}, final


def test_pooled_owner_remains_live_for_reader():
    job_id, execution_id = create_answer_projection_job(owner_pid=os.getpid())
    sibling_id, sibling_execution_id = create_answer_projection_job(owner_pid=os.getpid())
    assert execution_journal.recover_durable_execution(execution_id)["owner_pid"] == os.getpid()
    assert execution_journal.recover_durable_execution(sibling_execution_id)["owner_pid"] == os.getpid()
    execution_journal.terminalize_durable_execution(execution_id, "lost")
    between = delegate_jobs.read_delegate_job(job_id)
    assert between["state"] == delegate_jobs.DELEGATE_JOB_RUNNING_STATE, between
    payload = answer_projection_payload()
    complete_answer_projection_job(job_id, execution_id, payload)
    complete_answer_projection_job(sibling_id, sibling_execution_id, payload)
    assert delegate_jobs.read_delegate_job_result(job_id)["execution"]["text"] == ANSWER_PROJECTION_TEXT
    assert delegate_jobs.read_delegate_job_result(sibling_id)["execution"]["text"] == ANSWER_PROJECTION_TEXT


def test_dead_executor_without_stored_answer_is_lost_with_reason():
    with subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                          stdin=subprocess.PIPE) as owner:
        try:
            job_id, execution_id = create_answer_projection_job(owner_pid=owner.pid)
            execution_journal.terminalize_durable_execution(execution_id, "success")
        finally:
            owner.kill()
            owner.wait(ANSWER_PROJECTION_WAIT_S)
    result = delegate_jobs.read_delegate_job_result(job_id)
    assert result["state"] in (delegate_jobs.DELEGATE_JOB_FAILED_STATE,
                                delegate_jobs.DELEGATE_JOB_LOST_STATE), result
    assert result["terminal_reason"] == ANSWER_PROJECTION_UNRECOVERABLE_REASON, result


def test_legacy_terminal_row_without_answer_is_reported_lost():
    job_id, _ = create_answer_projection_job()
    with delegate_jobs._open_delegate_jobs_connection(job_id=job_id) as connection:
        connection.execute("UPDATE delegate_jobs SET state=? WHERE job_id=?",
                           (delegate_jobs.DELEGATE_JOB_DONE_STATE, job_id))
    for result in (delegate_jobs.read_delegate_job(job_id), delegate_jobs.read_delegate_job_result(job_id)):
        assert result["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE, result
        assert result["terminal_reason"] == ANSWER_PROJECTION_UNRECOVERABLE_REASON, result


def test_terminal_row_with_empty_execution_text_is_reported_lost():
    job_id, _ = create_answer_projection_job()
    payload = {"status": "executed", "execution": {"text": ""}, "receipt": {}}
    with delegate_jobs._open_delegate_jobs_connection(job_id=job_id) as connection:
        connection.execute("UPDATE delegate_jobs SET state=?,result_payload=? WHERE job_id=?",
                           (delegate_jobs.DELEGATE_JOB_DONE_STATE, json.dumps(payload), job_id))
    for result in (delegate_jobs.read_delegate_job(job_id), delegate_jobs.read_delegate_job_result(job_id)):
        assert result["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE, result
        assert result["terminal_reason"] == ANSWER_PROJECTION_UNRECOVERABLE_REASON, result


def test_maintenance_cannot_reclaim_live_executor_after_journal_success():
    job_id, execution_id = create_answer_projection_job(owner_pid=os.getpid())
    payload = answer_projection_payload()
    execution_journal.terminalize_durable_execution(execution_id, "success")
    with delegate_jobs._open_delegate_jobs_connection(job_id=job_id) as connection:
        connection.execute("UPDATE delegate_jobs SET updated_ts=? WHERE job_id=?",
                           ((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
                               days=ANSWER_PROJECTION_OLD_JOB_DAYS)).isoformat(), job_id))
    settings = {**delegate_jobs._delegate_jobs_maintenance_settings(),
                "stale_running_grace_s": ANSWER_PROJECTION_IMMEDIATE_GRACE_S,
                "orphan_running_grace_s": ANSWER_PROJECTION_IMMEDIATE_GRACE_S}
    with patch.object(delegate_jobs, "_delegate_jobs_maintenance_settings", return_value=settings), \
            patch.object(delegate_jobs, "_vacuum_delegate_job_free_pages", return_value="not-needed"):
        report = delegate_jobs.maintain_delegate_job_lifecycle(execute=True, retain_payloads=False)
    assert job_id in report["skipped"], report
    complete_answer_projection_job(job_id, execution_id, payload)
    assert delegate_jobs.read_delegate_job_result(job_id)["execution"]["text"] == ANSWER_PROJECTION_TEXT


def test_dead_owner_journal_envelope_text_is_recovered():
    with subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                          stdin=subprocess.PIPE) as owner:
        try:
            job_id, execution_id = create_answer_projection_job(owner_pid=owner.pid)
            execution_journal.persist_durable_execution_payload(
                execution_id, envelope=json.dumps(
                    {"text": ANSWER_PROJECTION_TEXT, "exit_code": 0, **ANSWER_PROJECTION_COMPLETED_TURN}))
            execution_journal.terminalize_durable_execution(execution_id, "success")
        finally:
            owner.kill()
            owner.wait(ANSWER_PROJECTION_WAIT_S)
    result = delegate_jobs.read_delegate_job_result(job_id)
    assert result["state"] == delegate_jobs.DELEGATE_JOB_DONE_STATE, result
    assert result["execution"]["text"] == ANSWER_PROJECTION_TEXT, result
    assert isinstance(result["receipt"], dict), result


def test_dead_owner_journal_result_text_is_recovered():
    # A captured answer that does not say the agent completed its turn is kept, but its job is not done.
    for captured, state in (
            ({"text": ANSWER_PROJECTION_TEXT, **ANSWER_PROJECTION_COMPLETED_TURN}, delegate_jobs.DELEGATE_JOB_DONE_STATE),
            ({"text": ANSWER_PROJECTION_TEXT}, delegate_jobs.DELEGATE_JOB_FAILED_STATE),
            (ANSWER_PROJECTION_TEXT, delegate_jobs.DELEGATE_JOB_FAILED_STATE)):
        with subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                              stdin=subprocess.PIPE) as owner:
            try:
                job_id, execution_id = create_answer_projection_job(owner_pid=owner.pid)
                execution_journal.persist_durable_execution_payload(execution_id, result=captured)
                execution_journal.terminalize_durable_execution(execution_id, "success")
            finally:
                owner.kill()
                owner.wait(ANSWER_PROJECTION_WAIT_S)
        result = delegate_jobs.read_delegate_job_result(job_id)
        assert result["state"] == state, result
        assert result["execution"]["text"] == ANSWER_PROJECTION_TEXT, result
        assert result["receipt"]["status"] == "unavailable", result


def test_dead_owner_journal_complete_payload_is_preserved():
    with subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                          stdin=subprocess.PIPE) as owner:
        try:
            job_id, execution_id = create_answer_projection_job(owner_pid=owner.pid)
            payload = answer_projection_payload()
            execution_journal.persist_durable_execution_payload(execution_id, result=payload)
            execution_journal.terminalize_durable_execution(execution_id, "success")
        finally:
            owner.kill()
            owner.wait(ANSWER_PROJECTION_WAIT_S)
    result = delegate_jobs.read_delegate_job_result(job_id)
    assert result == {**payload, "state": delegate_jobs.DELEGATE_JOB_DONE_STATE}, result


def test_unadopted_live_worker_keeps_answer_during_reader_handoff():
    with subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                          stdin=subprocess.PIPE) as owner:
        job_id, execution_id = create_answer_projection_job(owner_pid=owner.pid)
        worker = None
        between = None
        original_adopt = execution_journal.adopt_durable_execution_owner

        def spawn_waiting_worker(command, **kwargs):
            nonlocal worker
            worker = subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                                      stdin=subprocess.PIPE, pass_fds=kwargs.get("pass_fds", ()))
            owner.kill()
            owner.wait(ANSWER_PROJECTION_WAIT_S)
            return worker

        def inspect_before_adoption(execution_id, pid):
            nonlocal between
            between = delegate_jobs.read_delegate_job_result(job_id)
            return original_adopt(execution_id, pid=pid)

        from spendguard.manage.token_operations import process_group_reaper
        try:
            with patch.object(process_group_reaper, "spawn_recorded_lane_process", side_effect=spawn_waiting_worker), \
                    patch.object(execution_journal, "adopt_durable_execution_owner", side_effect=inspect_before_adoption):
                delegate_router._launch_detached_delegate_worker(
                    job_id, (job_id,), {"result": answer_projection_payload()})
            assert between["state"] == delegate_jobs.DELEGATE_JOB_RUNNING_STATE, between
            complete_answer_projection_job(job_id, execution_id, answer_projection_payload())
            assert delegate_jobs.read_delegate_job_result(job_id)["execution"]["text"] == ANSWER_PROJECTION_TEXT
        finally:
            if worker is not None:
                worker.communicate(timeout=ANSWER_PROJECTION_WAIT_S)


def test_reader_snapshot_before_handoff_cannot_terminalize_new_owner():
    _, execution_id = create_answer_projection_job()

    def mark_handoff_after_reader_snapshot(record, *, root=None):
        with execution_journal._locked_durable_execution(execution_id) as directory:
            state = json.loads((directory / execution_journal.EXECUTION_STATE_FILENAME).read_text())
            state[ANSWER_PROJECTION_HANDOFF_PENDING_KEY] = True
            execution_journal._write_durable_execution_state(directory, state)
        return False

    with patch.object(execution_journal, "_durable_execution_has_live_process",
                      side_effect=mark_handoff_after_reader_snapshot):
        recovered = execution_journal.recover_durable_execution(execution_id)
    assert recovered["state"] == "running", recovered
    assert recovered[ANSWER_PROJECTION_HANDOFF_PENDING_KEY] is True, recovered


def test_adoption_exception_after_spawn_cannot_fail_live_worker():
    job_id, execution_id = create_answer_projection_job()
    worker = None

    def spawn_waiting_worker(command, **kwargs):
        nonlocal worker
        worker = subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                                  stdin=subprocess.PIPE, pass_fds=kwargs.get("pass_fds", ()))
        return worker

    prepared = {"status": "estimate", "classification": {"kind": "agentic"},
                "estimate": {"plan": __name__, "model": __name__}}
    from spendguard.manage.token_operations import process_group_reaper
    try:
        with patch.object(delegate_router, "delegate_task", return_value=prepared), \
                patch.object(delegate_router, "_worktree_state", return_value=(None, set())), \
                patch.object(delegate_router, "delegate_route_fingerprint", return_value=__name__), \
                patch.object(delegate_jobs, "create_delegate_job", return_value=job_id), \
                patch.object(process_group_reaper, "spawn_recorded_lane_process", side_effect=spawn_waiting_worker), \
                patch.object(execution_journal, "adopt_durable_execution_owner", side_effect=OSError(__name__)):
            launched = delegate_router.start_delegate_job(ANSWER_PROJECTION_TEXT, cwd=os.getcwd(), detached=True)
        assert launched["state"] == delegate_jobs.DELEGATE_JOB_RUNNING_STATE, launched
        assert delegate_jobs.read_delegate_job_result(job_id)["state"] == delegate_jobs.DELEGATE_JOB_RUNNING_STATE
        with delegate_jobs._open_delegate_jobs_connection(job_id=job_id) as connection:
            connection.execute("UPDATE delegate_jobs SET updated_ts=? WHERE job_id=?",
                               ((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
                                   days=ANSWER_PROJECTION_OLD_JOB_DAYS)).isoformat(), job_id))
        settings = {**delegate_jobs._delegate_jobs_maintenance_settings(),
                    "stale_running_grace_s": ANSWER_PROJECTION_IMMEDIATE_GRACE_S,
                    "orphan_running_grace_s": ANSWER_PROJECTION_IMMEDIATE_GRACE_S}
        with patch.object(delegate_jobs, "_delegate_jobs_maintenance_settings", return_value=settings), \
                patch.object(delegate_jobs, "_vacuum_delegate_job_free_pages", return_value="not-needed"):
            report = delegate_jobs.maintain_delegate_job_lifecycle(execute=True, retain_payloads=False)
        assert job_id in report["skipped"], report
        complete_answer_projection_job(job_id, execution_id, answer_projection_payload())
        assert delegate_jobs.read_delegate_job_result(job_id)["execution"]["text"] == ANSWER_PROJECTION_TEXT
    finally:
        if worker is not None:
            worker.communicate(timeout=ANSWER_PROJECTION_WAIT_S)


def test_recovery_keeps_over_contract_answer_done_and_complete():
    answer_projection_longer_limit_exceeds_source_default()
    with subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                          stdin=subprocess.PIPE) as owner:
        job_id, execution_id = create_answer_projection_job(owner_pid=owner.pid)
        execution_journal.persist_durable_execution_payload(
            execution_id, envelope=json.dumps(
                {"text": ANSWER_PROJECTION_LONG_TEXT + "\nextra", **ANSWER_PROJECTION_COMPLETED_TURN}))
        execution_journal.terminalize_durable_execution(execution_id, "success")
        owner.kill()
        owner.wait(ANSWER_PROJECTION_WAIT_S)
    configured = delegate_router.config._cfg_get
    with patch.object(delegate_router.config, "_cfg_get", side_effect=lambda section, key, default=None:
                      ANSWER_PROJECTION_LONGER_LINE_LIMIT if (section, key) == ("delegate", "result_max_lines")
                      else configured(section, key, default)):
        result = delegate_jobs.read_delegate_job_result(job_id)
    assert result["state"] == delegate_jobs.DELEGATE_JOB_DONE_STATE, result
    assert result["status"] == ANSWER_PROJECTION_EXECUTED_STATUS, result
    assert result["execution"]["text"] == ANSWER_PROJECTION_LONG_TEXT + "\nextra", result


def test_recovered_failure_retains_named_reason_and_error_status():
    with subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                          stdin=subprocess.PIPE) as owner:
        job_id, execution_id = create_answer_projection_job(owner_pid=owner.pid)
        execution_journal.persist_durable_execution_payload(
            execution_id, envelope=json.dumps({"text": ANSWER_PROJECTION_TEXT, "error": __name__}))
        execution_journal.terminalize_durable_execution(execution_id, "failure", terminal_reason=__name__)
        owner.kill()
        owner.wait(ANSWER_PROJECTION_WAIT_S)
    result = delegate_jobs.read_delegate_job_result(job_id)
    assert result["state"] == delegate_jobs.DELEGATE_JOB_FAILED_STATE, result
    assert result["status"] == "error", result
    assert result["terminal_reason"] == __name__, result


def test_legacy_done_null_payload_recovers_complete_journal_answer():
    with subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                          stdin=subprocess.PIPE) as owner:
        job_id, execution_id = create_answer_projection_job(owner_pid=owner.pid)
        execution_journal.persist_durable_execution_payload(execution_id, result=answer_projection_payload())
        execution_journal.terminalize_durable_execution(execution_id, "success")
        with delegate_jobs._open_delegate_jobs_connection(job_id=job_id) as connection:
            connection.execute("UPDATE delegate_jobs SET state=? WHERE job_id=?",
                               (delegate_jobs.DELEGATE_JOB_DONE_STATE, job_id))
        owner.kill()
        owner.wait(ANSWER_PROJECTION_WAIT_S)
    result = delegate_jobs.read_delegate_job_result(job_id)
    assert result["state"] == delegate_jobs.DELEGATE_JOB_DONE_STATE, result
    assert result["execution"]["text"] == ANSWER_PROJECTION_TEXT, result


def test_live_owner_done_null_payload_recovers_complete_journal_answer():
    with subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                          stdin=subprocess.PIPE) as owner:
        try:
            job_id, execution_id = create_answer_projection_job(owner_pid=owner.pid)
            execution_journal.persist_durable_execution_payload(
                execution_id, result=answer_projection_payload())
            execution_journal.terminalize_durable_execution(execution_id, "success")
            with delegate_jobs._open_delegate_jobs_connection(job_id=job_id) as connection:
                connection.execute("UPDATE delegate_jobs SET state=? WHERE job_id=?",
                                   (delegate_jobs.DELEGATE_JOB_DONE_STATE, job_id))
            result = delegate_jobs.read_delegate_job_result(job_id)
        finally:
            owner.kill()
            owner.wait(ANSWER_PROJECTION_WAIT_S)
    assert result["state"] == delegate_jobs.DELEGATE_JOB_DONE_STATE, result
    assert result["execution"]["text"] == ANSWER_PROJECTION_TEXT, result


def test_live_owner_done_null_payload_without_journal_answer_stays_lost():
    with subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                          stdin=subprocess.PIPE) as owner:
        try:
            job_id, execution_id = create_answer_projection_job(owner_pid=owner.pid)
            execution_journal.terminalize_durable_execution(execution_id, "success")
            with delegate_jobs._open_delegate_jobs_connection(job_id=job_id) as connection:
                connection.execute("UPDATE delegate_jobs SET state=? WHERE job_id=?",
                                   (delegate_jobs.DELEGATE_JOB_DONE_STATE, job_id))
            result = delegate_jobs.read_delegate_job_result(job_id)
        finally:
            owner.kill()
            owner.wait(ANSWER_PROJECTION_WAIT_S)
    assert result["state"] == delegate_jobs.DELEGATE_JOB_LOST_STATE, result
    assert result["terminal_reason"] == ANSWER_PROJECTION_UNRECOVERABLE_REASON, result


def test_dead_codex_owner_child_completion_has_execution_and_receipt():
    with subprocess.Popen([sys.executable, "-c", ANSWER_PROJECTION_OWNER_CODE],
                          stdin=subprocess.PIPE) as owner:
        try:
            job_id, execution_id = create_answer_projection_job(
                provider=delegate_jobs.DELEGATE_JOB_CHILD_COMPLETION_PROVIDER, owner_pid=owner.pid)
        finally:
            owner.kill()
            owner.wait(ANSWER_PROJECTION_WAIT_S)
    execution_journal.terminalize_durable_execution(execution_id, "lost")
    row = delegate_jobs._delegate_job_row(job_id)
    recovered = execution_journal.recover_durable_execution(execution_id)
    recovered["terminal_authority"] = execution_journal.EXECUTION_INFERENTIAL_AUTHORITY
    recovered["stdout"] = ""
    child = {"text": ANSWER_PROJECTION_TEXT, "thread": __name__, "in_tok":
             ANSWER_PROJECTION_ESTIMATE_TOKENS, "out_tok": ANSWER_PROJECTION_ESTIMATE_TOKENS}
    with patch.object(delegate_jobs, "read_codex_warm_child_completion", return_value=child), \
            patch.object(delegate_jobs, "recover_delegate_worktree_capture_serialized", return_value={}):
        assert delegate_jobs.promote_lost_delegate_job_from_child_completion(row, recovered)
    final = delegate_jobs.read_delegate_job_result(job_id)
    assert final["state"] == delegate_jobs.DELEGATE_JOB_DONE_STATE, final
    assert final["execution"]["text"] == ANSWER_PROJECTION_TEXT, final
    assert isinstance(final["receipt"], dict), final


def test_live_codex_owner_cannot_be_promoted_from_child_completion():
    job_id, execution_id = create_answer_projection_job(
        provider=delegate_jobs.DELEGATE_JOB_CHILD_COMPLETION_PROVIDER, owner_pid=os.getpid())
    execution_journal.terminalize_durable_execution(execution_id, "lost")
    row = delegate_jobs._delegate_job_row(job_id)
    recovered = execution_journal.recover_durable_execution(execution_id)
    recovered["terminal_authority"] = execution_journal.EXECUTION_INFERENTIAL_AUTHORITY
    with patch.object(delegate_jobs, "read_codex_warm_child_completion",
                      return_value={"text": ANSWER_PROJECTION_TEXT}) as completed:
        assert not delegate_jobs.promote_lost_delegate_job_from_child_completion(row, recovered)
    completed.assert_not_called()
    complete_answer_projection_job(job_id, execution_id, answer_projection_payload())
    assert delegate_jobs.read_delegate_job_result(job_id)["execution"]["text"] == ANSWER_PROJECTION_TEXT


def test_cancel_does_not_settle_live_owner_terminal_journal():
    job_id, execution_id = create_answer_projection_job(owner_pid=os.getpid())
    execution_journal.terminalize_durable_execution(execution_id, "success")
    between = delegate_jobs.cancel_delegate_job(job_id)
    assert between["state"] == delegate_jobs.DELEGATE_JOB_RUNNING_STATE, between
    complete_answer_projection_job(job_id, execution_id, answer_projection_payload())
    assert delegate_jobs.read_delegate_job_result(job_id)["execution"]["text"] == ANSWER_PROJECTION_TEXT


def test_caller_requested_long_answer_is_accepted_and_reported():
    answer_projection_longer_limit_exceeds_source_default()
    plan = next(spec["lane"] for spec in lane_registry.LANES if spec.get("agentic") and spec["exec"] != "codex_exec")
    classification = {"kind": "agentic", "why": __name__}
    estimate = {"plan": plan, "model": plan, "input_tokens": ANSWER_PROJECTION_ESTIMATE_TOKENS,
                "output_tokens": ANSWER_PROJECTION_ESTIMATE_TOKENS}
    execution = {"text": ANSWER_PROJECTION_LONG_TEXT, "execution_started": True, **ANSWER_PROJECTION_COMPLETED_TURN}
    with patch.object(delegate_router, "_measured_claude_overage_ratio", return_value=None), \
            patch.object(delegate_router.pricing, "realtime_cost", return_value=ANSWER_PROJECTION_ZERO_COST), \
            patch.object(delegate_router.guard, "record_decision"), \
            patch.object(delegate_router.guard, "record_saving"), \
            patch.object(delegate_router, "_schedule_terminal_delegate_workspace_reclaim"):
        final = delegate_router._assemble_delegate_execution_result(
            execution, result={"status": "estimate"}, classification=classification,
            estimate=estimate, intent=__name__, changed_files=None,
            max_lines=ANSWER_PROJECTION_LONGER_LINE_LIMIT)
    assert final["status"] == ANSWER_PROJECTION_EXECUTED_STATUS, final
    assert final["execution"]["text"] == ANSWER_PROJECTION_LONG_TEXT, final
    assert final["max_lines"] == ANSWER_PROJECTION_LONGER_LINE_LIMIT, final
    classification.update({"self_contained": True, "provider": plan})
    estimate["real_api_usd"] = ANSWER_PROJECTION_ZERO_COST
    with patch.object(delegate_router, "classify_task", return_value=classification), \
            patch.object(delegate_router, "delegation_lanes_ready", return_value={"ready": [plan]}), \
            patch.object(delegate_router, "_estimate_route", return_value=estimate), \
            patch.object(delegate_router, "_worktree_state", return_value=(None, set())), \
            patch.object(delegate_router.config, "intent_cap", return_value=None), \
            patch.object(delegate_router, "_route_agentic", return_value=execution) as transport, \
            patch.object(delegate_router, "_measured_claude_overage_ratio", return_value=None), \
            patch.object(delegate_router.pricing, "realtime_cost", return_value=ANSWER_PROJECTION_ZERO_COST), \
            patch.object(delegate_router.guard, "record_decision"), \
            patch.object(delegate_router.guard, "record_saving"), \
            patch.object(delegate_router, "_schedule_terminal_delegate_workspace_reclaim"):
        caller_result = delegate_router.delegate_task(
            ANSWER_PROJECTION_TEXT, execute=True, cwd=os.getcwd(),
            max_lines=ANSWER_PROJECTION_LONGER_LINE_LIMIT)
    assert transport.call_args.kwargs["max_lines"] == ANSWER_PROJECTION_LONGER_LINE_LIMIT
    assert caller_result["status"] == ANSWER_PROJECTION_EXECUTED_STATUS, caller_result
    assert caller_result["execution"]["text"] == ANSWER_PROJECTION_LONG_TEXT, caller_result
    assert caller_result["max_lines"] == ANSWER_PROJECTION_LONGER_LINE_LIMIT, caller_result


def test_configured_answer_limit_is_visible_on_cli_api_and_mcp():
    from spendguard.interface import mcp_server
    from inspect import signature

    configured = lambda section, key, default=None: (ANSWER_PROJECTION_LONGER_LINE_LIMIT
                                                     if (section, key) == ("delegate", "result_max_lines")
                                                     else default)
    with patch.object(delegate_router.config, "_cfg_get", side_effect=configured):
        assert delegate_router._delegate_result_line_limit() == ANSWER_PROJECTION_LONGER_LINE_LIMIT
        assert delegate_router._delegate_result_line_limit(ANSWER_PROJECTION_LONGER_LINE_LIMIT) \
            == ANSWER_PROJECTION_LONGER_LINE_LIMIT
    assert f"Return no more than {ANSWER_PROJECTION_LONGER_LINE_LIMIT} lines" in \
        delegate_router._delegate_worktree_author_constraints(ANSWER_PROJECTION_LONGER_LINE_LIMIT)
    assert "max_lines" in signature(delegate_router.delegate_task).parameters
    assert "max_lines" in signature(delegate_router.start_delegate_job).parameters
    cli_help = io.StringIO()
    with contextlib.redirect_stdout(cli_help):
        try:
            delegate_router.delegate_cli(["--help"])
        except SystemExit as completed:
            assert completed.code == 0
    assert "--max-lines" in cli_help.getvalue()
    tools = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    delegate = next(tool for tool in tools if tool["name"] == "spendguard_delegate")
    assert "max_lines" in delegate["inputSchema"]["properties"]


def test_declared_answer_default_flows_to_router_cli_api_and_mcp():
    from spendguard.store.configuration import config_schema
    from spendguard.interface import mcp_server
    setting = next(item for item in config_schema.SETTINGS
                   if item["section"] == "delegate" and item["key"] == "result_max_lines")
    original = setting["default"]
    changed = original + ANSWER_PROJECTION_ESTIMATE_TOKENS
    try:
        setting["default"] = changed
        with patch.object(delegate_router.config, "_cfg_get", side_effect=lambda section, key, default=None: default):
            assert delegate_router._delegate_result_line_limit() == changed
            assert delegate_router._delegate_result_line_limit(None) == changed
            with patch.object(delegate_router, "delegate_task", return_value={"status": "estimate"}) as task, \
                    patch.object(delegate_router, "_delegate_release_state_warning", return_value=None):
                delegate_router.delegate_cli([ANSWER_PROJECTION_TEXT])
                assert task.call_args.kwargs["max_lines"] == changed
            rebuilt, _ = mcp_server.build_registry_mcp_tool_dispatch()
            tools = mcp_server._capture_mcp_request_handler(rebuilt)(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
            delegate = next(tool for tool in tools if tool["name"] == "spendguard_delegate")
            assert delegate["inputSchema"]["properties"]["max_lines"]["default"] == changed
    finally:
        setting["default"] = original


def test_agentic_lane_catalogue_has_identical_answer_shape():
    lanes = [spec for spec in lane_registry.LANES if spec.get("agentic")]
    assert lanes
    result_keys = None
    receipt_keys = None
    for spec in lanes:
        lane = spec["lane"]
        expected_text = f"{ANSWER_PROJECTION_TEXT} {lane}"
        job_id, execution_id = create_answer_projection_job(provider=lane)
        between = delegate_jobs.read_delegate_job_result(job_id)
        assert between["state"] == delegate_jobs.DELEGATE_JOB_RUNNING_STATE, (lane, between)
        from spendguard.manage.token_operations import token_operations_accessors
        with patch.object(delegate_router, "_run_isolated_agentic_provider",
                          side_effect=lambda executor, cwd: executor(cwd)), \
                patch.object(token_operations_accessors, "resolve_acquire_explicit_lane"), \
                patch.object(token_operations_accessors, "resolve_release_explicit_lane"), \
                patch.object(delegate_router, "_measured_claude_overage_ratio", return_value=None), \
                patch.object(delegate_router.pricing, "realtime_cost", return_value=ANSWER_PROJECTION_ZERO_COST), \
                patch.object(delegate_router.guard, "record_decision"), \
                patch.object(delegate_router.guard, "record_saving"), \
                patch.object(delegate_router, "_schedule_terminal_delegate_workspace_reclaim"):
            answer_projection_adapter_execution(spec, answer_text=expected_text,
                                                invoke=lambda job_id=job_id, lane=lane: delegate_router._run_delegate_job_to_completion(
                job_id, lane, ANSWER_PROJECTION_TEXT, None, None, os.getcwd(), set(),
                result={"status": "estimate"}, classification={"kind": "agentic", "why": __name__},
                estimate={"plan": lane, "model": lane,
                          "input_tokens": ANSWER_PROJECTION_ESTIMATE_TOKENS,
                          "output_tokens": ANSWER_PROJECTION_ESTIMATE_TOKENS}, intent=__name__))
        final = delegate_jobs.read_delegate_job_result(job_id)
        assert final["state"] == delegate_jobs.DELEGATE_JOB_DONE_STATE, (lane, final)
        assert final["status"] == ANSWER_PROJECTION_EXECUTED_STATUS, (lane, final)
        assert final["execution"]["text"] == expected_text, (lane, final)
        assert final["receipt"]["plan"] == lane, (lane, final)
        result_keys = set(final) if result_keys is None else result_keys
        receipt_keys = set(final["receipt"]) if receipt_keys is None else receipt_keys
        assert set(final) == result_keys, (lane, final)
        assert set(final["receipt"]) == receipt_keys, (lane, final)
    print("agentic lanes:", ", ".join(spec["lane"] for spec in lanes))


def test_each_agentic_lane_adapter_returns_answer_from_its_transport():
    lanes = [spec for spec in lane_registry.LANES if spec.get("agentic")]
    assert lanes
    for spec in lanes:
        execution = answer_projection_adapter_execution(spec)
        assert execution.get("text") == ANSWER_PROJECTION_TEXT, (spec["lane"], execution)


def test_lane_table_detects_a_single_adapter_missing_answer():
    for spec in lane_registry.LANES:
        if not spec.get("agentic"):
            continue
        lane = spec["lane"]
        module = answer_projection_adapter_module(spec)
        with patch.object(module, "run_prompt", return_value={"text": ""}):
            try:
                test_agentic_lane_catalogue_has_identical_answer_shape()
            except AssertionError as error:
                assert lane in str(error), error
            else:
                raise AssertionError(f"lane table missed empty answer from {lane} adapter")


def test_lane_table_detects_wrong_router_adapter():
    from types import SimpleNamespace
    lane = next(spec["lane"] for spec in lane_registry.LANES if spec.get("agentic"))
    actual_import = delegate_router.importlib.import_module

    def wrong_adapter(name):
        if name.endswith(answer_projection_adapter_module(lane_registry.lane_spec(lane)).__name__.split(".")[-1]):
            return SimpleNamespace(run_prompt=lambda *args, **kwargs: {"text": "wrong adapter",
                                                                      "execution_started": True})
        return actual_import(name)

    with patch.object(delegate_router.importlib, "import_module", side_effect=wrong_adapter):
        try:
            test_agentic_lane_catalogue_has_identical_answer_shape()
        except AssertionError as error:
            assert lane in str(error), error
        else:
            raise AssertionError(f"lane table missed wrong adapter for {lane}")


def answer_projection_adapter_execution(spec, invoke=None, answer_text=ANSWER_PROJECTION_TEXT):
    module = answer_projection_adapter_module(spec)
    transport_kind = spec.get("agentic_exec") or spec["exec"]
    with contextlib.ExitStack() as patches:
        patches.enter_context(patch.object(module, "_bin", return_value=sys.executable))
        patches.enter_context(patch.object(delegate_router.config, "lane_exec_env", return_value={}))
        if transport_kind == "codex_exec":
            from spendguard.manage.token_operations import token_operations_accessors
            patches.enter_context(patch.object(token_operations_accessors,
                                               "resolve_codex_delegate_sandbox", return_value={}))
            patches.enter_context(patch.object(module, "_codex_delegate_read_only_tool_approval_arguments",
                                               return_value=[]))
            patches.enter_context(patch.object(module, "_mcp_disable_flags", return_value=[]))

            def codex_transport(command, timeout, environment, workspace):
                answer_path = Path(command[command.index("--output-last-message") + 1])
                answer_path.write_text(answer_text)
                return subprocess.CompletedProcess(
                    command, 0, stdout=json.dumps({"type": "turn.completed", "usage": {}}) + "\n", stderr="")

            patches.enter_context(patch.object(module, "_run_cold_codex_with_reaper",
                                               side_effect=codex_transport))
        else:
            if transport_kind == "antigravity_exec":
                stdout = json.dumps({"status": "SUCCESS", "response": answer_text})
            elif transport_kind == "zcode_exec":
                stdout = "\n".join(map(json.dumps, (
                    {"type": "turn.completed", "turnId": __name__, "payload": {"resultType": "success"}},
                    {"type": "result", "turnId": __name__, "response": answer_text, "usage": {}})))
            elif transport_kind == "kimi_exec":
                stdout = "\n".join(map(json.dumps, (
                    {"role": "assistant", "content": answer_text}, {"role": "meta", "type": "session.resume_hint"})))
            elif transport_kind == "grok_exec":
                stdout = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                     "stopReason": "end_turn", "result": answer_text})
            else:
                raise AssertionError(f"unhandled agentic lane adapter: {transport_kind}")
            completed = subprocess.CompletedProcess([sys.executable], 0, stdout=stdout, stderr="")
            patches.enter_context(patch.object(module, "run_owned_lane_subprocess", return_value=completed))
            patches.enter_context(patch.object(execution_journal, "run_durable_delegate_subprocess",
                                               return_value=completed))
        execution = (invoke() if invoke is not None else
                     module.run_prompt(ANSWER_PROJECTION_TEXT, model=None, cwd=os.getcwd(),
                                       **({"sandbox": "workspace-write", "delegate_context": True}
                                          if transport_kind == "codex_exec" else {"agentic": True})))
    return execution


def test_postroute_validation_failure_keeps_executor_evidence():
    job_id, execution_id = create_answer_projection_job()
    execution = {"text": ANSWER_PROJECTION_TEXT}
    validation_reason = delegate_router.DELEGATE_EXECUTION_NO_RESULT

    def complete_route(*args, **kwargs):
        execution_journal.persist_durable_execution_payload(execution_id, envelope=json.dumps(execution))
        execution_journal.terminalize_durable_execution(execution_id, "success")
        return execution

    def reject_result(*args, **kwargs):
        return {"status": "error", "reason": validation_reason, "execution": execution}

    with patch.object(delegate_router, "_route_agentic", side_effect=complete_route), \
            patch.object(delegate_router, "_assemble_delegate_execution_result", side_effect=reject_result):
        delegate_router._run_delegate_job_to_completion(
            job_id, None, ANSWER_PROJECTION_TEXT, None, None, os.getcwd(), set(),
            result={"status": "estimate"}, classification={"kind": "agentic"},
            estimate={}, intent=None)
    final = delegate_jobs.read_delegate_job_result(job_id)
    assert final["state"] == delegate_jobs.DELEGATE_JOB_FAILED_STATE, final
    assert final["reason"] == validation_reason, final
    assert final["execution"]["text"] == ANSWER_PROJECTION_TEXT, final


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    sys.exit(run_pytest_style(globals()))
