"""An admitted delegate survives loss of its broker response transport."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-delegate-broker-survival-")

import contextlib
import json
import os
import threading
import time
from unittest.mock import Mock, patch

from spendguard.manage.routing import TaskDeadlines
from spendguard.manage.token_operations import codex_daemon_broker, delegate_jobs, delegate_router, execution_journal
from spendguard.store.reference_data import lane_registry

BROKER_SURVIVAL_WAIT_S = 20
BROKER_SURVIVAL_ESTIMATE_TOKENS = 1
BROKER_SURVIVAL_RESULT = "stand-in worker completed its result"
BROKER_SURVIVAL_OTHER_RESULT = "independent worker completed"
BROKER_SURVIVAL_FAILURE_REASON = "delegate_execution_post_admission_failed"
BROKER_SURVIVAL_PARTIAL_PATCH = "stand-in partial patch"


def run_broker_survival_fixture(*, worker_result):
    plan = next(spec["lane"] for spec in lane_registry.LANES if spec.get("agentic"))
    job_id = delegate_jobs.create_delegate_job(
        kind="agentic", task_fingerprint=__name__ + str(worker_result), cwd=os.getcwd(),
        provider=plan, intent=__name__, dirty_before=set())
    other_id = delegate_jobs.create_delegate_job(
        kind="agentic", task_fingerprint=__name__ + "other" + str(worker_result), cwd=os.getcwd(),
        provider=plan, intent=__name__, dirty_before=set())
    execution_id = delegate_jobs.read_delegate_job(job_id)["execution_id"]
    admitted = threading.Event()
    release_worker = threading.Event()
    worker_exited = threading.Event()
    retry_recorded = threading.Event()
    reply_count = 0
    version = codex_daemon_broker._PROTOCOL_VERSION
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=BROKER_SURVIVAL_WAIT_S, STARTUP_TIMEOUT_S=BROKER_SURVIVAL_WAIT_S))

    def broker_reply(_connection, _deadline=None):
        nonlocal reply_count
        reply_count += 1
        if reply_count == 1:
            admitted.set()
            return {"version": version, "admission_supported": True, "two_phase_admission": True}
        if reply_count == 2:
            return {"version": version, "admission_reserved": True}
        raise TimeoutError("stand-in response transport timed out")

    def stand_in_broker_worker():
        assert admitted.wait(BROKER_SURVIVAL_WAIT_S)
        assert release_worker.wait(BROKER_SURVIVAL_WAIT_S)
        if worker_result is None:
            codex_daemon_broker._record_admitted_broker_worker_evidence(
                execution_id, worker_state="failed", worker_error="worker exited without a result")
        else:
            broker_result = worker_result if isinstance(worker_result, dict) else {"text": worker_result}
            execution_journal.persist_durable_execution_payload(
                execution_id, envelope=json.dumps({"broker_result": broker_result}))
        worker_exited.set()

    def route_stand_in(plan_name, prompt, model, timeout, cwd, **kwargs):
        if prompt == "other":
            return {"text": BROKER_SURVIVAL_OTHER_RESULT, "execution_started": True,
                    "turn_completion": "completed"}
        now = time.monotonic()
        deadlines = TaskDeadlines(now + BROKER_SURVIVAL_WAIT_S)
        deadlines.publish_admission(now, BROKER_SURVIVAL_WAIT_S)
        with patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
                patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
                patch.object(codex_daemon_broker, "_send_frame"), \
                patch.object(codex_daemon_broker, "_receive_frame", side_effect=broker_reply):
            outcome = broker._call_owner({"admission_timeout": BROKER_SURVIVAL_WAIT_S},
                                         task_deadlines=deadlines, admission_callback=lambda: True)
        return ({**outcome, "execution_started": True, "turn_completion": "completed"}
                if outcome.get("text") else outcome)

    def finish_job(selected_id, prompt):
        delegate_router._run_delegate_job_to_completion(
            selected_id, plan, prompt, None, None, os.getcwd(), set(),
            result={"status": "estimate"}, classification={"kind": "agentic", "why": "fixture"},
            estimate={"plan": plan, "model": plan,
                      "input_tokens": BROKER_SURVIVAL_ESTIMATE_TOKENS,
                      "output_tokens": BROKER_SURVIVAL_ESTIMATE_TOKENS}, intent=__name__)

    original_recorder = getattr(codex_daemon_broker, "_record_admitted_broker_worker_evidence", None)

    def observe_transport(*args, **kwargs):
        result = original_recorder(*args, **kwargs)
        if kwargs.get("transport_error") is not None:
            retry_recorded.set()
        return result

    worker = threading.Thread(target=stand_in_broker_worker)
    job = threading.Thread(target=finish_job, args=(job_id, "broker"))
    other = threading.Thread(target=finish_job, args=(other_id, "other"))
    worker.start()
    try:
        with patch.object(delegate_router, "_route_agentic", side_effect=route_stand_in), \
                patch.object(delegate_router, "_measured_claude_overage_ratio", return_value=None), \
                patch.object(delegate_router.pricing, "realtime_cost", return_value=0), \
                patch.object(delegate_router.guard, "record_decision"), \
                patch.object(delegate_router.guard, "record_saving"), \
                patch.object(delegate_router, "_schedule_terminal_delegate_workspace_reclaim"), \
                patch.object(codex_daemon_broker, "_record_admitted_broker_worker_evidence",
                             side_effect=observe_transport, create=True):
            job.start()
            assert admitted.wait(BROKER_SURVIVAL_WAIT_S)
            assert retry_recorded.wait(BROKER_SURVIVAL_WAIT_S), delegate_jobs.read_delegate_job(job_id)
            status_during_retry = delegate_jobs.read_delegate_job(job_id)
            other.start()
            other.join(BROKER_SURVIVAL_WAIT_S)
            assert not other.is_alive()
            other_result = delegate_jobs.read_delegate_job_result(other_id)
            release_worker.set()
            assert worker_exited.wait(BROKER_SURVIVAL_WAIT_S)
            status_after_worker_exit = delegate_jobs.read_delegate_job(job_id)
            job.join(BROKER_SURVIVAL_WAIT_S)
            assert not job.is_alive()
    finally:
        release_worker.set()
        worker.join(BROKER_SURVIVAL_WAIT_S)
        if job.ident is not None:
            job.join(BROKER_SURVIVAL_WAIT_S)
        if other.ident is not None:
            other.join(BROKER_SURVIVAL_WAIT_S)
    return (status_during_retry, status_after_worker_exit, delegate_jobs.read_delegate_job(job_id),
            delegate_jobs.read_delegate_job_result(job_id), other_result)


def test_admitted_broker_timeout_preserves_result_and_other_job():
    status, after_exit, terminal, collected, other = run_broker_survival_fixture(worker_result=BROKER_SURVIVAL_RESULT)
    assert status["state"] == "running", status
    assert status["transport_reattaching"] is True, status
    assert status["transport_reattach_count"] >= 1, status
    assert "timed out" in status["transport_last_error"], status
    assert terminal["state"] == "done", terminal
    assert after_exit["state"] in {"running", "done"}, after_exit
    assert collected["execution"]["text"] == BROKER_SURVIVAL_RESULT, collected
    assert other["state"] == "done", other
    assert other["execution"]["text"] == BROKER_SURVIVAL_OTHER_RESULT, other


def test_admitted_broker_worker_exit_is_visible_as_post_admission_failure():
    status, after_exit, terminal, collected, other = run_broker_survival_fixture(worker_result=None)
    assert status["state"] == "running", status
    assert after_exit["state"] == "failed", after_exit
    assert after_exit["terminal_reason"] == BROKER_SURVIVAL_FAILURE_REASON, after_exit
    assert after_exit["error"] == "worker exited without a result", after_exit
    assert terminal["state"] == "failed", terminal
    assert terminal["terminal_reason"] == BROKER_SURVIVAL_FAILURE_REASON, terminal
    assert collected["reason"] == BROKER_SURVIVAL_FAILURE_REASON, collected
    assert other["state"] == "done", other


def test_admitted_broker_error_keeps_partial_patch_collectable():
    worker_result = {"error": "stand-in worker exited", "partial_patch": BROKER_SURVIVAL_PARTIAL_PATCH}
    status, _after_exit, terminal, collected, other = run_broker_survival_fixture(worker_result=worker_result)
    assert status["state"] == "running", status
    assert terminal["state"] == "failed", terminal
    assert terminal["terminal_reason"] == BROKER_SURVIVAL_FAILURE_REASON, terminal
    assert collected["execution"]["partial_patch"] == BROKER_SURVIVAL_PARTIAL_PATCH, collected
    assert other["state"] == "done", other


def test_broker_server_captures_worker_outcome_after_admission():
    plan = next(spec["lane"] for spec in lane_registry.LANES if spec.get("agentic"))
    job_id = delegate_jobs.create_delegate_job(
        kind="agentic", task_fingerprint=__name__ + "server", cwd=os.getcwd(),
        provider=plan, intent=__name__, dirty_before=set())
    execution_id = delegate_jobs.read_delegate_job(job_id)["execution_id"]
    local = Mock()
    def stand_in_server_worker(**kwargs):
        kwargs["admission_callback"]()
        return {"text": BROKER_SURVIVAL_RESULT}
    local.run_warm.side_effect = stand_in_server_worker
    with patch.object(codex_daemon_broker, "_broker_request_ledger_lifetime",
                      return_value=contextlib.nullcontext(Mock())), \
            patch.object(codex_daemon_broker, "_send_frame"), \
            patch.object(codex_daemon_broker.select, "select", return_value=([], [], [])):
        result = codex_daemon_broker._run_broker_request_with_socket_owner(
            Mock(), local, "run_warm", {"admission_timeout": BROKER_SURVIVAL_WAIT_S},
            {"id": execution_id, "two_phase_admission": False}, BROKER_SURVIVAL_WAIT_S)
    assert result["text"] == BROKER_SURVIVAL_RESULT, result
    record, stored = codex_daemon_broker._read_recorded_broker_worker_outcome(execution_id)
    assert record["broker_worker_state"] == "done", record
    assert stored == result, stored


def test_broker_server_records_worker_exit_without_result():
    plan = next(spec["lane"] for spec in lane_registry.LANES if spec.get("agentic"))
    for worker_result in (None, {}):
        job_id = delegate_jobs.create_delegate_job(
            kind="agentic", task_fingerprint=__name__ + "no-result-server" + str(worker_result),
            cwd=os.getcwd(), provider=plan, intent=__name__, dirty_before=set())
        execution_id = delegate_jobs.read_delegate_job(job_id)["execution_id"]
        local = Mock()

        def stand_in_server_worker_without_result(*, outcome=worker_result, **kwargs):
            kwargs["admission_callback"]()
            return outcome

        local.run_warm.side_effect = stand_in_server_worker_without_result
        with patch.object(codex_daemon_broker, "_broker_request_ledger_lifetime",
                          return_value=contextlib.nullcontext(Mock())), \
                patch.object(codex_daemon_broker, "_send_frame"), \
                patch.object(codex_daemon_broker.select, "select", return_value=([], [], [])):
            result = codex_daemon_broker._run_broker_request_with_socket_owner(
                Mock(), local, "run_warm", {"admission_timeout": BROKER_SURVIVAL_WAIT_S},
                {"id": execution_id, "two_phase_admission": False}, BROKER_SURVIVAL_WAIT_S)
        assert result == worker_result
        record, stored = codex_daemon_broker._read_recorded_broker_worker_outcome(execution_id)
        assert record["broker_worker_state"] == "failed", record
        assert stored == worker_result
        status = delegate_jobs.read_delegate_job(job_id)
        assert status["state"] == "failed", status
        assert status["terminal_reason"] == BROKER_SURVIVAL_FAILURE_REASON, status
        assert status["error"] == "codex broker worker exited without a result", status


def test_broker_transport_preserves_worker_error_and_partial_patch():
    plan = next(spec["lane"] for spec in lane_registry.LANES if spec.get("agentic"))
    job_id = delegate_jobs.create_delegate_job(
        kind="agentic", task_fingerprint=__name__ + "partial-server", cwd=os.getcwd(),
        provider=plan, intent=__name__, dirty_before=set())
    execution_id = delegate_jobs.read_delegate_job(job_id)["execution_id"]
    worker_result = {"error": "stand-in worker exited", "partial_patch": BROKER_SURVIVAL_PARTIAL_PATCH}
    local = Mock()

    def stand_in_server_worker_with_partial_patch(**kwargs):
        kwargs["admission_callback"]()
        return worker_result

    local.run_warm.side_effect = stand_in_server_worker_with_partial_patch
    with patch.object(codex_daemon_broker, "_broker_request_ledger_lifetime",
                      return_value=contextlib.nullcontext(Mock())), \
            patch.object(codex_daemon_broker, "_send_frame"), \
            patch.object(codex_daemon_broker.select, "select", return_value=([], [], [])):
        assert codex_daemon_broker._run_broker_request_with_socket_owner(
            Mock(), local, "run_warm", {"admission_timeout": BROKER_SURVIVAL_WAIT_S},
            {"id": execution_id, "two_phase_admission": False}, BROKER_SURVIVAL_WAIT_S) == worker_result
    now = time.monotonic()
    deadlines = TaskDeadlines(now + BROKER_SURVIVAL_WAIT_S)
    deadlines.publish_admission(now, BROKER_SURVIVAL_WAIT_S)
    with execution_journal.durable_execution_scope(execution_id):
        recovered = codex_daemon_broker._recover_admitted_broker_worker(deadlines, "transport dropped")
    assert recovered["reason"] == BROKER_SURVIVAL_FAILURE_REASON, recovered
    assert recovered["partial_patch"] == BROKER_SURVIVAL_PARTIAL_PATCH, recovered
    status = delegate_jobs.read_delegate_job(job_id)
    assert status["state"] == "failed", status
    assert status["error"] == worker_result["error"], status


def test_disconnected_broker_handler_releases_slot_while_worker_finishes():
    plan = next(spec["lane"] for spec in lane_registry.LANES if spec.get("agentic"))
    job_id = delegate_jobs.create_delegate_job(
        kind="agentic", task_fingerprint=__name__ + "detached-server", cwd=os.getcwd(),
        provider=plan, intent=__name__, dirty_before=set())
    execution_id = delegate_jobs.read_delegate_job(job_id)["execution_id"]
    release_worker = threading.Event()
    handler_returned = threading.Event()
    result_persisted = threading.Event()
    handler_errors = []
    local = Mock()

    def stand_in_detached_worker(**kwargs):
        kwargs["admission_callback"]()
        assert release_worker.wait(BROKER_SURVIVAL_WAIT_S)
        return {"text": BROKER_SURVIVAL_RESULT}

    local.run_warm.side_effect = stand_in_detached_worker
    original_recorder = codex_daemon_broker._record_admitted_broker_worker_evidence

    def observe_recording(*args, **kwargs):
        original_recorder(*args, **kwargs)
        if kwargs.get("worker_state") == "done":
            result_persisted.set()

    connection = Mock()
    connection.recv.return_value = b""

    def run_detached_handler():
        try:
            result = codex_daemon_broker._run_broker_request_with_socket_owner(
                connection, local, "run_warm", {"admission_timeout": BROKER_SURVIVAL_WAIT_S},
                {"id": execution_id, "two_phase_admission": False}, BROKER_SURVIVAL_WAIT_S)
            assert result is codex_daemon_broker._DETACHED_BROKER_WORKER
        except BaseException as error:
            handler_errors.append(error)
        finally:
            handler_returned.set()

    handler = threading.Thread(target=run_detached_handler)
    with patch.object(codex_daemon_broker, "_broker_request_ledger_lifetime",
                      return_value=contextlib.nullcontext(Mock())), \
            patch.object(codex_daemon_broker, "_send_frame"), \
            patch.object(codex_daemon_broker.select, "select",
                         return_value=([connection], [], [])), \
            patch.object(codex_daemon_broker, "_record_admitted_broker_worker_evidence",
                         side_effect=observe_recording):
        handler.start()
        try:
            assert handler_returned.wait(BROKER_SURVIVAL_WAIT_S)
            assert not result_persisted.is_set()
        finally:
            release_worker.set()
        assert result_persisted.wait(BROKER_SURVIVAL_WAIT_S)
        handler.join(BROKER_SURVIVAL_WAIT_S)
    assert not handler_errors, handler_errors
    record, stored = codex_daemon_broker._read_recorded_broker_worker_outcome(execution_id)
    assert record["broker_worker_state"] == "done", record
    assert stored["text"] == BROKER_SURVIVAL_RESULT, stored


def test_admitted_broker_error_response_has_post_admission_reason():
    now = time.monotonic()
    deadlines = TaskDeadlines(now + BROKER_SURVIVAL_WAIT_S)
    deadlines.publish_admission(now, BROKER_SURVIVAL_WAIT_S)
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=BROKER_SURVIVAL_WAIT_S, STARTUP_TIMEOUT_S=BROKER_SURVIVAL_WAIT_S))
    version = codex_daemon_broker._PROTOCOL_VERSION
    replies = [
        {"version": version, "admission_supported": True, "two_phase_admission": True},
        {"version": version, "admission_reserved": True},
        {"version": version, "result": {"error": "stand-in worker failed",
                                        "partial_patch": BROKER_SURVIVAL_PARTIAL_PATCH}},
    ]
    with patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame"), \
            patch.object(codex_daemon_broker, "_receive_frame", side_effect=replies):
        outcome = broker._call_owner({"admission_timeout": BROKER_SURVIVAL_WAIT_S},
                                     task_deadlines=deadlines, admission_callback=lambda: True)
    assert outcome["reason"] == BROKER_SURVIVAL_FAILURE_REASON, outcome
    assert outcome["partial_patch"] == BROKER_SURVIVAL_PARTIAL_PATCH, outcome


if __name__ == "__main__":
    test_admitted_broker_timeout_preserves_result_and_other_job()
    test_admitted_broker_worker_exit_is_visible_as_post_admission_failure()
    test_admitted_broker_error_keeps_partial_patch_collectable()
    test_broker_server_captures_worker_outcome_after_admission()
    test_broker_server_records_worker_exit_without_result()
    test_broker_transport_preserves_worker_error_and_partial_patch()
    test_disconnected_broker_handler_releases_slot_while_worker_finishes()
    test_admitted_broker_error_response_has_post_admission_reason()
