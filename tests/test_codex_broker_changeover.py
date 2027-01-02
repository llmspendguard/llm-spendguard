"""Offline changeover proofs through run_warm, real flock and Unix sockets."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-broker-changeover-")
from collections import Counter
from contextlib import contextmanager
import concurrent.futures
import contextvars
from functools import wraps
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
from unittest.mock import patch

from _private_module_time import private_module_time
from _runner_budget_calibration import effective_runner_budget_scale
from spendguard.manage.token_operations import codex_broker_owner, codex_daemon, codex_daemon_broker, execution_journal
from spendguard.manage.token_operations.lane_orphan_provenance import record_owned_lane_group
from spendguard.manage.token_operations.warm_stdio_daemon import _warm_owner_marker_env
from spendguard.platform import release

CHANGEOVER_RENDEZVOUS_S = 30 * effective_runner_budget_scale()
CHANGEOVER_CALLERS = 50
CHANGEOVER_TEARDOWN_CALLERS = 17
CHANGEOVER_TIMING_RUNS = 5
CHANGEOVER_PROMPT_PREFIX = "offline-changeover"
CHANGEOVER_PREVIOUS_TREE_ENV = "SPENDGUARD_CHANGEOVER_PREVIOUS_TREE"
CHANGEOVER_STUCK_CHILD_PROGRAM = "import sys; sys.stdin.buffer.read(1)"
CHANGEOVER_START_FAILURE = "offline replacement thread start refused"
CHANGEOVER_FAILED_CALLS = 6
CHANGEOVER_ANSWER_WRITE_S = 1.0
CHANGEOVER_SOCKET_BUFFER_BYTES = 4096
CHANGEOVER_FRAME_FRACTION = 2
CHANGEOVER_SUPPORT_ENV = "SPENDGUARD_CHANGEOVER_DEFAULT_SUPPORT"
CHANGEOVER_REVERSE_ENV = "SPENDGUARD_CHANGEOVER_REVERSE_ORDER"
CHANGEOVER_OWNER_MODE_ENV = "SPENDGUARD_CHANGEOVER_SUPERVISED_OWNER"


class ChangeoverStandinWorker:
    """Only the provider worker is replaced; admission and transport remain real."""

    def __init__(self, served, slow_start=None, shutdown_gate=None):
        self.served = served
        self.slow_start = slow_start
        self.shutdown_gate = shutdown_gate
        self.start_entered = threading.Event()
        self.stop_entered = threading.Event()
        self.ready = False

    def ensure_running(self):
        self.start_entered.set()
        if self.slow_start is not None:
            assert self.slow_start.wait(CHANGEOVER_RENDEZVOUS_S)
        self.ready = True
        return self

    def running(self):
        return self.ready

    def run_warm(self, prompt, admission_callback=None, **kwargs):
        self.ensure_running()
        if admission_callback is not None and admission_callback() is False:
            return {"reason": "dispatch_saturated", "error": "admission refused"}
        self.served.append(prompt)
        return {"text": prompt}

    def shutdown(self):
        self.stop_entered.set()
        if self.shutdown_gate is not None:
            self.shutdown_gate.wait()
        self.ready = False

    def seconds_since_last_activity(self):
        return 0


@contextmanager
def changeover_caller_facade(supervised):
    """Select ownership explicitly and clean even an accidentally acquired owner."""
    served = []
    pool = codex_daemon._CodexDaemonPool(lambda: ChangeoverStandinWorker(served), size=2)
    caller = codex_daemon_broker._CodexDaemonBroker(pool)
    caller._changeover_served = served
    with patch.object(codex_broker_owner, "launchd_codex_broker_owner_supported", return_value=supervised), \
            patch.object(codex_daemon, "_DAEMON", caller), \
            patch.object(codex_daemon, "run_warm", caller.broker_run_warm), \
            patch.object(codex_daemon, "read_rate_limits", caller.broker_read_rate_limits), \
            patch.object(codex_daemon, "_reap_codex_orphans"):
        try:
            yield caller
        finally:
            caller.broker_shutdown()


def changeover_ownership_case(*, supervised):
    def changeover_decorate_ownership(test):
        @wraps(test)
        def changeover_run_owned_case():
            with changeover_caller_facade(supervised):
                return test()
        return changeover_run_owned_case
    return changeover_decorate_ownership


def changeover_public_call(label):
    return codex_daemon.run_warm(label, timeout=CHANGEOVER_RENDEZVOUS_S,
                                 admission_timeout=CHANGEOVER_RENDEZVOUS_S,
                                 recycle_on_timeout=False)


@contextmanager
def changeover_real_owner(*, slow_start=None, shutdown_gate=None, start_helper=None, accept_gate=None,
                          supervised=True):
    served = []
    workers = []

    def changeover_worker_factory():
        worker = ChangeoverStandinWorker(served, slow_start if not workers else None, shutdown_gate)
        workers.append(worker)
        return worker

    pool = codex_daemon._CodexDaemonPool(changeover_worker_factory, size=2)
    owner = codex_daemon_broker._CodexDaemonBroker(
        pool, owner_marker=(_warm_owner_marker_env(codex_daemon_broker.CODEX_BROKER_OWNER_LANE)
                            if supervised else {}))
    errors = []
    accepting = threading.Event()
    bootstrapped = threading.Event()
    serve_connections = owner._serve_connections

    def changeover_observe_acceptance():
        accepting.set()
        if accept_gate is not None:
            assert accept_gate.wait(CHANGEOVER_RENDEZVOUS_S)
        serve_connections()

    def changeover_serve_owner():
        try:
            if not supervised:
                # The initial caller really acquires ownership through the public door.
                with patch.object(codex_daemon, "run_warm", owner.broker_run_warm):
                    assert changeover_public_call("owner-bootstrap").get("text") == "owner-bootstrap"
                bootstrapped.set()
            owner.broker_owner_serve_forever()
        except SystemExit as error:
            if error.code not in (None, 0):
                errors.append(error)
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=changeover_serve_owner, daemon=True)
    owner._changeover_owner_thread = thread
    with patch.object(codex_broker_owner, "launchd_codex_broker_owner_supported", return_value=supervised), \
            patch.object(codex_broker_owner, "ensure_codex_broker_owner_running",
                      side_effect=start_helper or AssertionError("offline proof must not contact launchd")), \
            patch.object(codex_daemon, "_reap_codex_orphans"), \
            patch.object(owner, "_serve_connections", side_effect=changeover_observe_acceptance):
        thread.start()
        try:
            assert workers[0].start_entered.wait(CHANGEOVER_RENDEZVOUS_S)
            if slow_start is None:
                assert accepting.wait(CHANGEOVER_RENDEZVOUS_S)
            if not supervised:
                assert bootstrapped.wait(CHANGEOVER_RENDEZVOUS_S)
            yield owner, pool, workers, served
        finally:
            if slow_start is not None:
                slow_start.set()
            if shutdown_gate is not None:
                shutdown_gate.set()
            if accept_gate is not None:
                accept_gate.set()
            owner.broker_shutdown()
            thread.join(CHANGEOVER_RENDEZVOUS_S)
            assert not thread.is_alive(), "owner loop did not stop"
            assert not errors, errors


@changeover_ownership_case(supervised=True)
def test_changeover_serves_ready_worker_while_other_start_is_held():
    release = threading.Event()
    with changeover_real_owner(slow_start=release) as (_, _, workers, served):
        assert workers[1].start_entered.wait(CHANGEOVER_RENDEZVOUS_S)
        result = changeover_public_call(CHANGEOVER_PROMPT_PREFIX)
        assert result.get("text") == CHANGEOVER_PROMPT_PREFIX, result
        assert not release.is_set(), "proof accidentally released the held starter"
        assert served == [CHANGEOVER_PROMPT_PREFIX]


def changeover_repair_during_execution(break_endpoint):
    entered = threading.Event()
    finish = threading.Event()
    running_label = f"{CHANGEOVER_PROMPT_PREFIX}-running"
    original = ChangeoverStandinWorker.run_warm

    def changeover_hold_admitted_worker(worker, prompt, **kwargs):
        result = original(worker, prompt, **kwargs)
        if prompt == running_label:
            entered.set()
            assert finish.wait(CHANGEOVER_RENDEZVOUS_S)
        return result

    with changeover_real_owner() as (owner, _, _, served), \
            patch.object(ChangeoverStandinWorker, "run_warm", changeover_hold_admitted_worker), \
            concurrent.futures.ThreadPoolExecutor(2) as executor:
        running = executor.submit(changeover_public_call, running_label)
        try:
            assert entered.wait(CHANGEOVER_RENDEZVOUS_S)
            break_endpoint(owner)
            result = changeover_public_call(CHANGEOVER_PROMPT_PREFIX)
            assert result.get("text") == CHANGEOVER_PROMPT_PREFIX, result
            assert not running.done()
        finally:
            finish.set()
        assert running.result(CHANGEOVER_RENDEZVOUS_S).get("text") == running_label
        assert Counter(served) == Counter((running_label, CHANGEOVER_PROMPT_PREFIX))


@changeover_ownership_case(supervised=True)
def test_changeover_recovers_removed_socket_without_dropping_call():
    changeover_repair_during_execution(lambda owner: codex_daemon_broker._socket_path().unlink())


@changeover_ownership_case(supervised=True)
def test_changeover_recovers_dead_accept_thread_without_dropping_call():
    def changeover_end_accept_thread(owner):
        thread = owner._serve_thread
        owner._listener.close()
        thread.join(CHANGEOVER_RENDEZVOUS_S)
        assert not thread.is_alive(), "fault injection did not stop acceptance"

    changeover_repair_during_execution(changeover_end_accept_thread)


def changeover_assert_failed_repair_drains(*, always=False, watch_error=False):
    entered, finish, fault, stopped = (threading.Event() for _ in range(4))
    original_start = threading.Thread.start
    original_run = ChangeoverStandinWorker.run_warm
    failures = []

    def changeover_hold_repair_call(worker, prompt, **kwargs):
        result = original_run(worker, prompt, **kwargs)
        entered.set()
        assert finish.wait(CHANGEOVER_RENDEZVOUS_S)
        return result

    with changeover_real_owner() as (owner, _, _, served):
        def changeover_fail_replacement_start(thread):
            if thread._target == owner._serve_connections and (always or not failures):
                failures.append(thread)
                fault.set()
                raise RuntimeError(CHANGEOVER_START_FAILURE)
            return original_start(thread)

        def changeover_fail_watch_probe():
            fault.set()
            raise ValueError(CHANGEOVER_START_FAILURE)

        def changeover_observe_failed_owner_exit():
            owner._changeover_owner_thread.join()
            stopped.set()

        with concurrent.futures.ThreadPoolExecutor(1) as executor, \
                patch.object(ChangeoverStandinWorker, "run_warm", changeover_hold_repair_call):
            running = executor.submit(changeover_public_call, CHANGEOVER_PROMPT_PREFIX)
            assert entered.wait(CHANGEOVER_RENDEZVOUS_S)
            observer = threading.Thread(target=changeover_observe_failed_owner_exit, daemon=True)
            observer.start()
            with patch.object(threading.Thread, "start", changeover_fail_replacement_start), \
                    patch.object(owner, "_broker_endpoint_answers", side_effect=(
                        changeover_fail_watch_probe if watch_error else lambda: False)):
                try:
                    codex_daemon_broker._socket_path().unlink()
                    assert fault.wait(CHANGEOVER_RENDEZVOUS_S)
                    assert owner._endpoint_failed.wait(CHANGEOVER_RENDEZVOUS_S), "watch died without exit latch"
                    assert not stopped.is_set(), "running call was discarded on endpoint failure"
                finally:
                    finish.set()
                assert running.result(CHANGEOVER_RENDEZVOUS_S).get("text") == CHANGEOVER_PROMPT_PREFIX
                assert stopped.wait(CHANGEOVER_RENDEZVOUS_S), "failed owner kept its lock"
            assert owner._broker_owner_lock_available()
            assert served == [CHANGEOVER_PROMPT_PREFIX]


@changeover_ownership_case(supervised=True)
def test_changeover_thread_start_failure_once_releases_owner_after_answer():
    changeover_assert_failed_repair_drains()


@changeover_ownership_case(supervised=True)
def test_changeover_thread_start_failure_always_releases_owner_after_answer():
    changeover_assert_failed_repair_drains(always=True)


@changeover_ownership_case(supervised=True)
def test_changeover_watch_exception_releases_owner_after_answer():
    changeover_assert_failed_repair_drains(watch_error=True)


@changeover_ownership_case(supervised=True)
def test_changeover_legacy_saturation_wire_retries_before_admission():
    # Recorded v1 refusal: the older helper sends no admission_retryable field.
    refusal = {"version": 1, "result": {"reason": "dispatch_saturated",
               "error": "codex broker waiter limit reached"}}
    token = codex_daemon_broker._BROKER_ATTACH_LIVE_CHECK.set(lambda: None)
    try:
        assert codex_daemon_broker._broker_handshake_refusal(refusal) is None
    finally:
        codex_daemon_broker._BROKER_ATTACH_LIVE_CHECK.reset(token)


def changeover_frozen_answer_request(peer, execution_id):
    deadline = time.monotonic() + CHANGEOVER_RENDEZVOUS_S
    codex_daemon_broker._negotiate_broker_admission(peer)
    codex_daemon_broker._send_frame(peer, {
        "version": 1, "method": "run_warm", "two_phase_admission": True,
        "task_deadlines": deadline, "execution": {"id": execution_id},
        "kwargs": {"prompt": CHANGEOVER_PROMPT_PREFIX, "timeout": CHANGEOVER_RENDEZVOUS_S,
                   "admission_deadline": deadline}})
    reserved = codex_daemon_broker._receive_frame(peer, deadline)
    assert reserved.get("admission_reserved"), reserved
    admitted = time.monotonic()
    codex_daemon_broker._send_frame(peer, {"version": 1, "admission_go": True,
        "admitted_at": admitted, "execution_deadline": admitted + CHANGEOVER_RENDEZVOUS_S})


@changeover_ownership_case(supervised=True)
def test_changeover_unread_answer_expires_without_holding_other_answers_or_replacement():
    sent, returned, stopped = (threading.Event() for _ in range(3))
    original_run = ChangeoverStandinWorker.run_warm
    original_send = codex_daemon_broker._send_frame
    large_text = "a" * (codex_daemon_broker._MAX_FRAME_BYTES // CHANGEOVER_FRAME_FRACTION)
    settings = {**codex_daemon_broker.config.codex_daemon_admission_settings(),
                "request_read_timeout_s": CHANGEOVER_ANSWER_WRITE_S}
    execution_id = execution_journal.begin_durable_execution()

    def changeover_return_large_answer(worker, prompt, **kwargs):
        result = original_run(worker, prompt, **kwargs)
        return {"text": large_text} if prompt == CHANGEOVER_PROMPT_PREFIX else result

    def changeover_observe_large_write(connection, value, *args, **kwargs):
        if value.get("result", {}).get("text") != large_text:
            return original_send(connection, value, *args, **kwargs)
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, CHANGEOVER_SOCKET_BUFFER_BYTES)
        sent.set()
        try:
            return original_send(connection, value, *args, **kwargs)
        finally:
            returned.set()

    try:
        with changeover_real_owner() as (owner, _, _, _), \
                patch.object(ChangeoverStandinWorker, "run_warm", changeover_return_large_answer), \
                patch.object(codex_daemon_broker, "_send_frame", changeover_observe_large_write), \
                patch.object(codex_daemon_broker.config, "codex_daemon_admission_settings", return_value=settings), \
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, CHANGEOVER_SOCKET_BUFFER_BYTES)
            peer.settimeout(CHANGEOVER_RENDEZVOUS_S)
            peer.connect(str(codex_daemon_broker._socket_path()))
            changeover_frozen_answer_request(peer, execution_id)
            assert sent.wait(CHANGEOVER_RENDEZVOUS_S)
            other = f"{CHANGEOVER_PROMPT_PREFIX}-other"
            assert changeover_public_call(other).get("text") == other

            def changeover_stop_after_unread_answer():
                owner.broker_shutdown()
                stopped.set()

            stopping = threading.Thread(target=changeover_stop_after_unread_answer, daemon=True)
            stopping.start()
            try:
                assert stopped.wait(CHANGEOVER_RENDEZVOUS_S / CHANGEOVER_FRAME_FRACTION), "unread answer held lock"
                assert returned.is_set()
                assert owner._broker_owner_lock_available()
                record, result = codex_daemon_broker._read_recorded_broker_worker_outcome(execution_id)
                assert result == {"text": large_text}
                assert "answer" in record.get("broker_transport_last_error", ""), record
                with changeover_real_owner():
                    assert changeover_public_call(other).get("text") == other
            finally:
                peer.close()
                stopping.join(CHANGEOVER_RENDEZVOUS_S)
    finally:
        execution_journal.terminalize_durable_execution(execution_id, "success")


@changeover_ownership_case(supervised=True)
def test_changeover_failed_worker_starts_keep_slots_and_later_serve():
    healthy = threading.Event()
    retry, retrying = threading.Event(), threading.Event()
    original_ensure = ChangeoverStandinWorker.ensure_running
    original_run = ChangeoverStandinWorker.run_warm

    def changeover_fail_until_healthy(worker):
        if not healthy.is_set():
            worker.start_entered.set()
            return None
        return original_ensure(worker)

    def changeover_control_failed_respawn(delay):
        if threading.current_thread() is pool._pool_monitor:
            return threading.Event.wait(pool._pool_stopping, delay)
        retrying.set()
        assert retry.wait(CHANGEOVER_RENDEZVOUS_S)
        return pool._pool_stopping.is_set()

    def changeover_refuse_failed_start(worker, prompt, **kwargs):
        if worker.ensure_running() is None:
            return {"error": "offline startup refusal"}
        return original_run(worker, prompt, **kwargs)

    with patch.object(ChangeoverStandinWorker, "ensure_running", changeover_fail_until_healthy), \
            changeover_real_owner() as (_, pool, _, served), \
            patch.object(ChangeoverStandinWorker, "run_warm", changeover_refuse_failed_start), \
            patch.object(pool._pool_stopping, "wait", side_effect=changeover_control_failed_respawn):
        try:
            with pool._pool_lock:
                assert pool._pool_lock.wait_for(lambda: len(pool._pool_degraded) == pool._size,
                                                CHANGEOVER_RENDEZVOUS_S)
            size = pool._size
            for _ in range(CHANGEOVER_FAILED_CALLS):
                result = changeover_public_call(CHANGEOVER_PROMPT_PREFIX)
                assert result.get("error"), result
                assert pool._size == size and len(pool._workers) == size, "failed starts expanded pool"
            healthy.set()
            retry.set()
            with pool._pool_lock:
                assert pool._pool_lock.wait_for(lambda: bool(pool._idle_workers), CHANGEOVER_RENDEZVOUS_S)
            assert changeover_public_call(CHANGEOVER_PROMPT_PREFIX).get("text") == CHANGEOVER_PROMPT_PREFIX
            assert pool._size == size and len(pool._workers) == size
            assert served == [CHANGEOVER_PROMPT_PREFIX]
        finally:
            healthy.set()
            retry.set()


@changeover_ownership_case(supervised=True)
def test_changeover_waits_on_held_owner_lock_then_serves_once():
    """All callers really connect during teardown, before the successor exists."""
    release = threading.Event()
    successor_ready = threading.Event()
    attempts = set()
    observed = threading.Condition()

    def changeover_wait_for_successor(**kwargs):
        assert successor_ready.wait(CHANGEOVER_RENDEZVOUS_S)

    with changeover_real_owner(shutdown_gate=release, start_helper=changeover_wait_for_successor) as (
            owner, _, workers, _):
        stopping = threading.Thread(target=owner.broker_shutdown, daemon=True)
        stopping.start()
        assert workers[0].stop_entered.wait(CHANGEOVER_RENDEZVOUS_S)
        original = codex_daemon_broker._connect_broker_with_missing_cache

        def changeover_observe_missing(connection, path):
            try:
                return original(connection, path)
            finally:
                with observed:
                    attempts.add(threading.get_ident())
                    observed.notify_all()

        with concurrent.futures.ThreadPoolExecutor(CHANGEOVER_TEARDOWN_CALLERS) as executor, \
                patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache",
                             side_effect=changeover_observe_missing):
            futures = [executor.submit(changeover_public_call, f"{CHANGEOVER_PROMPT_PREFIX}-{index}")
                       for index in range(CHANGEOVER_TEARDOWN_CALLERS)]
            with observed:
                assert observed.wait_for(lambda: len(attempts) == CHANGEOVER_TEARDOWN_CALLERS,
                                         CHANGEOVER_RENDEZVOUS_S)
            stopping.join(CHANGEOVER_RENDEZVOUS_S)
            assert not stopping.is_alive(), "held worker teardown retained owner lock"
            assert not release.is_set(), "test released the stuck worker to obtain success"
            with changeover_real_owner(start_helper=changeover_wait_for_successor) as (_, _, _, served):
                successor_ready.set()
                results = [future.result(CHANGEOVER_RENDEZVOUS_S) for future in futures]
                assert all(result.get("text") for result in results), results
                assert len(served) == CHANGEOVER_TEARDOWN_CALLERS
                assert max(Counter(served).values()) == 1


@changeover_ownership_case(supervised=True)
def test_changeover_ends_only_recorded_child_when_worker_teardown_is_stuck():
    """An unpublished handshake child and an unrelated identical program stay distinguishable."""
    children = [subprocess.Popen([sys.executable, "-c", CHANGEOVER_STUCK_CHILD_PROGRAM],
                                 stdin=subprocess.PIPE, start_new_session=True) for _ in range(2)]
    release = threading.Event()
    try:
        with changeover_real_owner(shutdown_gate=release) as (owner, _, workers, _):
            record_owned_lane_group(children[0], lane=codex_daemon_broker.CODEX_BROKER_OWNER_LANE,
                                    workdir=Path.cwd())
            assert changeover_public_call(CHANGEOVER_PROMPT_PREFIX).get("text")
            stopping = threading.Thread(target=owner.broker_shutdown, daemon=True)
            stopping.start()
            assert workers[0].stop_entered.wait(CHANGEOVER_RENDEZVOUS_S)
            try:
                stopping.join(CHANGEOVER_RENDEZVOUS_S)
                assert not stopping.is_alive(), "stuck child retained owner lock"
                assert children[0].wait(CHANGEOVER_RENDEZVOUS_S) == -signal.SIGKILL
                assert children[1].poll() is None, "unrecorded identical program was signalled"
            finally:
                release.set()
                stopping.join(CHANGEOVER_RENDEZVOUS_S)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait()


@changeover_ownership_case(supervised=True)
def test_changeover_full_backlog_and_held_warming_recover_without_resubmission():
    warming = threading.Event()
    acceptance = threading.Event()
    full = threading.Event()
    fillers = []
    original = codex_daemon_broker._connect_broker_with_missing_cache

    def changeover_observe_full_queue(connection, path):
        try:
            return original(connection, path)
        except (OSError, TimeoutError):
            full.set()
            raise

    try:
        with changeover_real_owner(slow_start=warming, accept_gate=acceptance) as (_, _, workers, served):
            assert workers[1].start_entered.wait(CHANGEOVER_RENDEZVOUS_S)
            while True:
                filler = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                fillers.append(filler)
                filler.setblocking(False)
                try:
                    filler.connect(str(codex_daemon_broker._socket_path()))
                except (BlockingIOError, ConnectionRefusedError):
                    assert len(fillers) > 1, "queue was never populated"
                    break
            with concurrent.futures.ThreadPoolExecutor(1) as executor, patch.object(
                    codex_daemon_broker, "_connect_broker_with_missing_cache",
                    side_effect=changeover_observe_full_queue):
                future = executor.submit(changeover_public_call, CHANGEOVER_PROMPT_PREFIX)
                assert full.wait(CHANGEOVER_RENDEZVOUS_S), "caller never encountered the full queue"
                acceptance.set()
                for filler in fillers:
                    filler.close()
                result = future.result(CHANGEOVER_RENDEZVOUS_S)
                assert result.get("text") == CHANGEOVER_PROMPT_PREFIX, result
                assert not warming.is_set()
                assert served == [CHANGEOVER_PROMPT_PREFIX]
    finally:
        acceptance.set()
        warming.set()
        for filler in fillers:
            filler.close()


@changeover_ownership_case(supervised=True)
def test_changeover_shutdown_preserves_successor_socket_identity():
    with changeover_real_owner() as (owner, _, _, _):
        owner._stopping.set()
        path = codex_daemon_broker._socket_path()
        path.unlink()
        successor = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            successor.bind(str(path))
            identity = path.stat()
            owner.broker_shutdown()
            assert path.stat() == identity
        finally:
            successor.close()
            path.unlink(missing_ok=True)


@changeover_ownership_case(supervised=True)
def test_changeover_stop_interrupts_unanswered_health_handshake():
    acceptance = threading.Event()
    attempted = threading.Event()
    original = codex_daemon_broker._connect_broker_with_missing_cache

    def changeover_observe_cancellable_connect(connection, path):
        result = original(connection, path)
        attempted.set()
        return result

    with changeover_real_owner(accept_gate=acceptance) as (_, _, _, served), \
            patch.object(codex_daemon._DAEMON, "_stopping", threading.Event()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache",
                         side_effect=changeover_observe_cancellable_connect):
        with concurrent.futures.ThreadPoolExecutor(1) as executor:
            future = executor.submit(changeover_public_call, CHANGEOVER_PROMPT_PREFIX)
            try:
                assert attempted.wait(CHANGEOVER_RENDEZVOUS_S)
                codex_daemon._DAEMON._stopping.set()
                result = future.result(CHANGEOVER_RENDEZVOUS_S)
                assert "caller stopped" in result.get("error", ""), result
                assert not acceptance.is_set()
                assert not served
            finally:
                acceptance.set()


@changeover_ownership_case(supervised=True)
def test_changeover_stop_interrupts_held_supervisor_startup():
    entered = threading.Event()
    release = threading.Event()

    def changeover_hold_supervisor_start(**kwargs):
        entered.set()
        assert release.wait(CHANGEOVER_RENDEZVOUS_S)

    with patch.object(codex_daemon._DAEMON, "_stopping", threading.Event()), \
            patch.object(codex_broker_owner, "ensure_codex_broker_owner_running",
                         side_effect=changeover_hold_supervisor_start):
        with concurrent.futures.ThreadPoolExecutor(1) as executor:
            future = executor.submit(changeover_public_call, CHANGEOVER_PROMPT_PREFIX)
            try:
                assert entered.wait(CHANGEOVER_RENDEZVOUS_S)
                codex_daemon._DAEMON._stopping.set()
                result = future.result(CHANGEOVER_RENDEZVOUS_S)
                assert "caller stopped" in result.get("error", ""), result
                assert not release.is_set()
            finally:
                release.set()


@changeover_ownership_case(supervised=True)
def test_changeover_attaches_while_supervisor_startup_is_held():
    entered = threading.Event()
    release_startup = threading.Event()

    def changeover_hold_serving_supervisor_start(**kwargs):
        entered.set()
        assert release_startup.wait(CHANGEOVER_RENDEZVOUS_S)

    with patch.object(codex_broker_owner, "ensure_codex_broker_owner_running",
                      side_effect=changeover_hold_serving_supervisor_start), \
            concurrent.futures.ThreadPoolExecutor(1) as executor:
        future = executor.submit(changeover_public_call, CHANGEOVER_PROMPT_PREFIX)
        try:
            assert entered.wait(CHANGEOVER_RENDEZVOUS_S)
            with changeover_real_owner(start_helper=changeover_hold_serving_supervisor_start) as (_, _, _, served):
                result = future.result(CHANGEOVER_RENDEZVOUS_S)
                assert result.get("text") == CHANGEOVER_PROMPT_PREFIX, result
                assert not release_startup.is_set()
                assert served == [CHANGEOVER_PROMPT_PREFIX]
        finally:
            release_startup.set()


@changeover_ownership_case(supervised=True)
def test_changeover_health_read_expires_on_original_attach_clock():
    acceptance = threading.Event()
    reading = threading.Event()
    expire = threading.Event()
    now = [time.monotonic()]
    receive_frame = codex_daemon_broker._receive_frame

    def changeover_read_after_admission_expiry(*args, **kwargs):
        reading.set()
        assert expire.wait(CHANGEOVER_RENDEZVOUS_S)
        return receive_frame(*args, **kwargs)

    with changeover_real_owner(accept_gate=acceptance) as (_, _, _, served), \
            patch.object(codex_daemon_broker, "time", private_module_time(
                codex_daemon_broker, monotonic=lambda: now[0])), \
            patch.object(codex_daemon_broker, "_receive_frame",
                         side_effect=changeover_read_after_admission_expiry), \
            concurrent.futures.ThreadPoolExecutor(1) as executor:
        future = executor.submit(codex_daemon.read_rate_limits,
                                 timeout=codex_daemon_broker.config.LEDGER_REQUEST_DISCONNECT_POLL_S)
        try:
            assert reading.wait(CHANGEOVER_RENDEZVOUS_S)
            now[0] += max(CHANGEOVER_RENDEZVOUS_S, codex_daemon_broker._ATTACH_TIMEOUT_S)
            expire.set()
            result = future.result(CHANGEOVER_RENDEZVOUS_S)
            assert result.get("reason") == "dispatch_saturated", result
            assert result["waited_s"] >= codex_daemon_broker._ATTACH_TIMEOUT_S
            assert not acceptance.is_set() and not served
        finally:
            expire.set()
            acceptance.set()


@changeover_ownership_case(supervised=True)
def test_changeover_cancel_interrupts_unanswered_health_handshake():
    from spendguard.store.spend_search.ledger_read import LedgerRequestAbandoned, ledger_request_scope

    acceptance = threading.Event()
    attempted = threading.Event()
    original = codex_daemon_broker._connect_broker_with_missing_cache

    def changeover_observe_cancelled_connect(connection, path):
        result = original(connection, path)
        attempted.set()
        return result

    with changeover_real_owner(accept_gate=acceptance) as (_, _, _, served), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache",
                         side_effect=changeover_observe_cancelled_connect), \
            ledger_request_scope(deadline_s=CHANGEOVER_RENDEZVOUS_S) as request_scope:
        with concurrent.futures.ThreadPoolExecutor(1) as executor:
            future = executor.submit(contextvars.copy_context().run, changeover_public_call,
                                     CHANGEOVER_PROMPT_PREFIX)
            try:
                assert attempted.wait(CHANGEOVER_RENDEZVOUS_S)
                request_scope.cancel_ledger_request()
                try:
                    future.result(CHANGEOVER_RENDEZVOUS_S)
                except LedgerRequestAbandoned:
                    pass
                else:
                    raise AssertionError("caller cancellation did not escape admission")
                assert not acceptance.is_set()
                assert not served
            finally:
                acceptance.set()


@changeover_ownership_case(supervised=True)
def test_changeover_cancel_interrupts_refused_admission_before_handover():
    from spendguard.store.spend_search.ledger_read import LedgerRequestAbandoned, ledger_request_scope

    refused = threading.Event()
    release_reply = threading.Event()

    def changeover_hold_refused_reply(worker, admission_callback=None, **kwargs):
        assert admission_callback is not None and admission_callback() is False
        refused.set()
        assert release_reply.wait(CHANGEOVER_RENDEZVOUS_S)
        return {"reason": "dispatch_saturated", "error": "admission refused"}

    with changeover_real_owner() as (_, _, _, served), \
            patch.object(ChangeoverStandinWorker, "run_warm", changeover_hold_refused_reply), \
            ledger_request_scope(deadline_s=CHANGEOVER_RENDEZVOUS_S) as request_scope:
        with concurrent.futures.ThreadPoolExecutor(1) as executor:
            future = executor.submit(contextvars.copy_context().run, codex_daemon.run_warm,
                                     CHANGEOVER_PROMPT_PREFIX, admission_callback=lambda: False,
                                     admission_timeout=CHANGEOVER_RENDEZVOUS_S, recycle_on_timeout=False)
            try:
                assert refused.wait(CHANGEOVER_RENDEZVOUS_S)
                request_scope.cancel_ledger_request()
                try:
                    future.result(CHANGEOVER_RENDEZVOUS_S)
                except LedgerRequestAbandoned:
                    pass
                else:
                    raise AssertionError("refused admission disabled caller cancellation")
                assert not served
            finally:
                release_reply.set()


def changeover_child_owner_main():
    """A real helper process; only its provider workers are stand-ins."""
    output_lock = threading.Lock()
    execute = threading.Event()
    execute.set()
    version_changed = threading.Event()
    teardown_release = threading.Event()
    owner_exit_release = threading.Event()
    supervised = os.environ[CHANGEOVER_OWNER_MODE_ENV] == "True"
    if not supervised:
        teardown_release.set()

    def changeover_child_emit(kind, **fields):
        with output_lock:
            print(json.dumps({"event": kind, **fields}), flush=True)

    original_run = ChangeoverStandinWorker.run_warm
    original_shutdown = ChangeoverStandinWorker.shutdown
    original_drain = codex_daemon_broker._CodexDaemonBroker._broker_drain_handlers

    def changeover_child_hold_drained_owner(broker, owned):
        original_drain(broker, owned)
        if not supervised and version_changed.is_set():
            changeover_child_emit("owner-drained")
            assert owner_exit_release.wait(CHANGEOVER_RENDEZVOUS_S)

    def changeover_declared_version_decision():
        return {"should_respawn": version_changed.is_set(), "running_identity": "previous-source",
                "target_identity": "successor-source", "target_label": "source"}

    def changeover_child_stop_worker(worker):
        if version_changed.is_set():
            changeover_child_emit("teardown")
            assert teardown_release.wait(CHANGEOVER_RENDEZVOUS_S)
        original_shutdown(worker)

    def changeover_child_execute(worker, prompt, **kwargs):
        result = original_run(worker, prompt, **kwargs)
        if result.get("text"):
            changeover_child_emit("executed", prompt=prompt)
            assert execute.wait(CHANGEOVER_RENDEZVOUS_S)
        return result

    with patch.object(ChangeoverStandinWorker, "run_warm", changeover_child_execute), \
            patch.object(ChangeoverStandinWorker, "shutdown", changeover_child_stop_worker), \
            patch.object(codex_daemon_broker._CodexDaemonBroker, "_broker_drain_handlers",
                         changeover_child_hold_drained_owner), \
            patch.object(release, "current_respawn_decision", side_effect=changeover_declared_version_decision), \
            changeover_real_owner(supervised=os.environ[CHANGEOVER_OWNER_MODE_ENV] == "True") as (owner, _, _, _):
        def changeover_child_commands():
            for line in sys.stdin:
                command = json.loads(line)
                if command == "hold":
                    execute.clear()
                    changeover_child_emit("held")
                elif command == "release":
                    execute.set()
                elif command == "drain":
                    version_changed.set()
                    changeover_child_emit("draining")
                elif command == "release-teardown":
                    teardown_release.set()
                elif command == "release-owner":
                    owner_exit_release.set()
                else:
                    raise AssertionError(command)

        threading.Thread(target=changeover_child_commands, daemon=True).start()
        changeover_child_emit("ready", pid=os.getpid())
        owner._changeover_owner_thread.join()
        changeover_child_emit("stopped")


class ChangeoverChildOwner:
    def __init__(self, source_tree, *, supervised=True):
        environment = dict(os.environ)
        environment[CHANGEOVER_OWNER_MODE_ENV] = str(supervised)
        environment["PYTHONPATH"] = str(source_tree / "src")
        self.events = []
        self.output = []
        self.condition = threading.Condition()
        self.expected_returncode = 0
        self.process = subprocess.Popen([sys.executable, __file__, "--changeover-owner"],
                                        env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True)
        threading.Thread(target=self.changeover_read_events, daemon=True).start()
        try:
            self.changeover_wait_event("ready")
        except BaseException:
            self.process.kill()
            self.process.wait()
            raise

    def changeover_read_events(self):
        for line in self.process.stdout:
            with self.condition:
                try:
                    self.events.append(json.loads(line))
                except ValueError:
                    self.output.append(line)
                self.condition.notify_all()

    def changeover_wait_event(self, kind, count=1):
        with self.condition:
            assert self.condition.wait_for(
                lambda: sum(event.get("event") == kind for event in self.events) >= count,
                CHANGEOVER_RENDEZVOUS_S), (kind, self.events, self.output, self.process.poll())

    def changeover_send_command(self, command):
        self.process.stdin.write(json.dumps(command) + "\n")
        self.process.stdin.flush()

    def changeover_stop_child(self):
        if self.process.poll() is None:
            self.changeover_send_command("release")
            self.changeover_send_command("release-teardown")
            self.changeover_send_command("release-owner")
            self.changeover_send_command("drain")
            try:
                self.process.wait(CHANGEOVER_RENDEZVOUS_S)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        diagnostics = self.process.stderr.read()
        assert self.process.returncode == self.expected_returncode, (
            self.process.returncode, self.expected_returncode, self.events, self.output, diagnostics)


def changeover_time_serving_call(tree, label):
    environment = dict(os.environ, PYTHONPATH=str(tree / "src"))
    environment[CHANGEOVER_OWNER_MODE_ENV] = "True"
    call = subprocess.run([sys.executable, __file__, "--changeover-timed-call", label],
                          env=environment, capture_output=True, text=True,
                          timeout=CHANGEOVER_RENDEZVOUS_S)
    assert call.returncode == 0, call.stderr
    measured = json.loads(call.stdout)
    assert measured["result"].get("text") == label, measured
    return measured["elapsed_s"]


def changeover_prove_one_replacement(current, previous, run):
    old = ChangeoverChildOwner(previous)
    successor = []
    ready = threading.Event()
    observed = threading.Condition()
    attempted = set()
    labels = {f"{CHANGEOVER_PROMPT_PREFIX}-{run}-{index}" for index in range(CHANGEOVER_CALLERS)}
    replacement = {}

    def changeover_wait_for_new_process(**kwargs):
        assert ready.wait(CHANGEOVER_RENDEZVOUS_S)

    original_call = codex_daemon_broker._CodexDaemonBroker._call_owner

    def changeover_observe_old_refusal(broker, kwargs, *args, **options):
        result = original_call(broker, kwargs, *args, **options)
        if kwargs.get("prompt") in labels:
            with observed:
                attempted.add(kwargs["prompt"])
                observed.notify_all()
        return result

    def changeover_replace_process():
        old.process.wait(CHANGEOVER_RENDEZVOUS_S)
        replacement["stopped_at"] = time.monotonic()
        successor.append(ChangeoverChildOwner(current))
        ready.set()

    def changeover_timed_call(label):
        result = changeover_public_call(label)
        return result, time.monotonic()

    try:
        before = changeover_time_serving_call(previous, f"healthy-before-{run}")
        old.changeover_send_command("hold")
        old.changeover_wait_event("held")
        with concurrent.futures.ThreadPoolExecutor(CHANGEOVER_CALLERS) as executor, \
                patch.object(codex_broker_owner, "ensure_codex_broker_owner_running",
                             side_effect=changeover_wait_for_new_process), \
                patch.object(codex_daemon_broker._CodexDaemonBroker, "_call_owner",
                             changeover_observe_old_refusal):
            running = [executor.submit(changeover_public_call, f"running-{run}-{index}")
                       for index in range(2)]
            old.changeover_wait_event("executed", 3)
            old.changeover_send_command("drain")
            old.changeover_wait_event("draining")
            old.changeover_send_command("release")
            assert all(future.result(CHANGEOVER_RENDEZVOUS_S).get("text") for future in running)
            old.changeover_wait_event("teardown")
            waiting = [executor.submit(changeover_timed_call, label) for label in labels]
            with observed:
                assert observed.wait_for(lambda: attempted == labels, CHANGEOVER_RENDEZVOUS_S)
            replacing = threading.Thread(target=changeover_replace_process, daemon=True)
            replacing.start()
            old.changeover_send_command("release-teardown")
            results = [future.result(CHANGEOVER_RENDEZVOUS_S) for future in waiting]
            assert all(result.get("text") for result, _ in results), results
            replacing.join(CHANGEOVER_RENDEZVOUS_S)
            assert ready.is_set()
        after = changeover_time_serving_call(current, f"healthy-after-{run}")
        environment = dict(os.environ, PYTHONPATH=str(previous / "src"))
        environment[CHANGEOVER_OWNER_MODE_ENV] = "True"
        legacy = subprocess.run([sys.executable, __file__, "--changeover-call"], env=environment,
                                capture_output=True, text=True, timeout=CHANGEOVER_RENDEZVOUS_S)
        assert legacy.returncode == 0, legacy.stderr
        assert json.loads(legacy.stdout).get("text") == CHANGEOVER_PROMPT_PREFIX
        executed = [event["prompt"] for child in [old, *successor] for event in child.events
                    if event.get("event") == "executed"]
        expected = labels | {f"healthy-before-{run}", f"healthy-after-{run}", CHANGEOVER_PROMPT_PREFIX,
                             *(f"running-{run}-{index}" for index in range(2))}
        assert Counter(executed) == Counter(expected), Counter(executed)
        assert old.process.poll() == 0 and successor[0].process.poll() is None
        probe = codex_daemon_broker._CodexDaemonBroker(None)
        assert probe._broker_owner_lock_available() is False
        return {"gap_s": min(at for _, at in results) - replacement["stopped_at"],
                        "healthy_before_s": before, "healthy_after_s": after}
    finally:
        old.changeover_stop_child()
        for child in successor:
            child.changeover_stop_child()


@changeover_ownership_case(supervised=True)
def test_changeover_fifty_callers_cross_real_version_replacement_once():
    current = Path(__file__).resolve().parents[1]
    previous = Path(os.environ.get(CHANGEOVER_PREVIOUS_TREE_ENV, current))
    samples = [changeover_prove_one_replacement(current, previous, run)
               for run in range(CHANGEOVER_TIMING_RUNS)]
    print(json.dumps({"changeover_timings": samples}), flush=True)
    output = os.environ.get("SPENDGUARD_CHANGEOVER_TIMING_OUTPUT")
    if output:
        Path(output).write_text(json.dumps(samples, indent=2) + "\n")


def changeover_prove_caller_owned_replacement(*, kill_after_answers):
    """Unsupervised: a real first caller owns each generation, never launchd."""
    current = Path(__file__).resolve().parents[1]
    old = ChangeoverChildOwner(current, supervised=False)
    caller = codex_daemon._DAEMON
    observed = threading.Condition()
    attempted = set()
    labels = {f"{CHANGEOVER_PROMPT_PREFIX}-unsupervised-{index}" for index in range(CHANGEOVER_CALLERS)}
    original = codex_daemon_broker._CodexDaemonBroker._call_owner

    def changeover_observe_unsupervised_wait(broker, kwargs, *args, **options):
        if kwargs.get("prompt") in labels:
            with observed:
                attempted.add(kwargs["prompt"])
                observed.notify_all()
        return original(broker, kwargs, *args, **options)

    try:
        old.changeover_send_command("hold")
        old.changeover_wait_event("held")
        with concurrent.futures.ThreadPoolExecutor(CHANGEOVER_CALLERS) as executor, \
                patch.object(codex_daemon_broker._CodexDaemonBroker, "_call_owner",
                             changeover_observe_unsupervised_wait), \
                patch.object(codex_broker_owner, "ensure_codex_broker_owner_running",
                             return_value=False):
            running_labels = {f"unsupervised-running-{index}" for index in range(2)}
            running = [executor.submit(changeover_public_call, label) for label in running_labels]
            old.changeover_wait_event("executed", len(running_labels) + 1)
            old.changeover_send_command("drain")
            old.changeover_wait_event("draining")
            old.changeover_send_command("release")
            assert Counter(future.result(CHANGEOVER_RENDEZVOUS_S).get("text")
                           for future in running) == Counter(running_labels)
            old.changeover_wait_event("owner-drained")
            waiting = [executor.submit(changeover_public_call, label) for label in labels]
            try:
                with observed:
                    assert observed.wait_for(lambda: attempted == labels, CHANGEOVER_RENDEZVOUS_S)
                assert not any(future.done() for future in waiting)
                if kill_after_answers:
                    old.expected_returncode = -signal.SIGKILL
                    old.process.kill()
                else:
                    old.changeover_send_command("release-owner")
                assert old.process.wait(CHANGEOVER_RENDEZVOUS_S) == (
                    -signal.SIGKILL if kill_after_answers else 0)
                results = [future.result(CHANGEOVER_RENDEZVOUS_S) for future in waiting]
                assert Counter(result.get("text") for result in results) == Counter(labels), results
                assert Counter(caller._changeover_served) == Counter(labels)
                assert Counter(event["prompt"] for event in old.events if event.get("event") == "executed") == (
                    Counter(running_labels | {"owner-bootstrap"}))
                assert caller._owner_pid == os.getpid()
                assert caller._serve_thread.is_alive()
                assert caller._broker_owner_lock_available() is False
                assert codex_daemon_broker._broker_socket_identity(codex_daemon_broker._socket_path()) == (
                    caller._socket_identity)
            finally:
                old.changeover_stop_child()
    finally:
        old.changeover_stop_child()


@changeover_ownership_case(supervised=False)
def test_changeover_first_caller_replaces_orderly_owner_for_fifty_waiters():
    changeover_prove_caller_owned_replacement(kill_after_answers=False)


@changeover_ownership_case(supervised=False)
def test_changeover_first_caller_replaces_killed_owner_after_running_answers():
    changeover_prove_caller_owned_replacement(kill_after_answers=True)


if __name__ == "__main__":
    changeover_default_support = os.environ.get(CHANGEOVER_SUPPORT_ENV, "True") == "True"
    if any(option in sys.argv for option in ("--changeover-owner", "--changeover-call", "--changeover-timed-call")):
        changeover_default_support = os.environ[CHANGEOVER_OWNER_MODE_ENV] == "True"
    patch.object(codex_broker_owner, "launchd_codex_broker_owner_supported",
                 return_value=changeover_default_support).start()
    if "--changeover-owner" in sys.argv:
        changeover_child_owner_main()
        raise SystemExit(0)
    if "--changeover-call" in sys.argv:
        print(json.dumps(changeover_public_call(CHANGEOVER_PROMPT_PREFIX)), flush=True)
        raise SystemExit(0)
    if "--changeover-timed-call" in sys.argv:
        began = time.monotonic()
        result = changeover_public_call(sys.argv[-1])
        print(json.dumps({"result": result, "elapsed_s": time.monotonic() - began}), flush=True)
        raise SystemExit(0)
    changeover_failures = []
    changeover_cases = (
        test_changeover_serves_ready_worker_while_other_start_is_held,
        test_changeover_recovers_removed_socket_without_dropping_call,
        test_changeover_recovers_dead_accept_thread_without_dropping_call,
        test_changeover_thread_start_failure_once_releases_owner_after_answer,
        test_changeover_thread_start_failure_always_releases_owner_after_answer,
        test_changeover_watch_exception_releases_owner_after_answer,
        test_changeover_legacy_saturation_wire_retries_before_admission,
        test_changeover_unread_answer_expires_without_holding_other_answers_or_replacement,
        test_changeover_failed_worker_starts_keep_slots_and_later_serve,
        test_changeover_waits_on_held_owner_lock_then_serves_once,
        test_changeover_ends_only_recorded_child_when_worker_teardown_is_stuck,
        test_changeover_full_backlog_and_held_warming_recover_without_resubmission,
        test_changeover_shutdown_preserves_successor_socket_identity,
        test_changeover_stop_interrupts_unanswered_health_handshake,
        test_changeover_stop_interrupts_held_supervisor_startup,
        test_changeover_attaches_while_supervisor_startup_is_held,
        test_changeover_health_read_expires_on_original_attach_clock,
        test_changeover_cancel_interrupts_unanswered_health_handshake,
        test_changeover_cancel_interrupts_refused_admission_before_handover,
        test_changeover_fifty_callers_cross_real_version_replacement_once,
        test_changeover_first_caller_replaces_orderly_owner_for_fifty_waiters,
        test_changeover_first_caller_replaces_killed_owner_after_running_answers,
    )
    if os.environ.get(CHANGEOVER_REVERSE_ENV) == "True":
        changeover_cases = tuple(reversed(changeover_cases))
    for changeover_test in changeover_cases:
        try:
            changeover_test()
            print(f"PASS {changeover_test.__name__}", flush=True)
        except Exception as changeover_error:
            changeover_failures.append((changeover_test.__name__, repr(changeover_error)))
            print(f"FAIL {changeover_test.__name__}: {changeover_error}", flush=True)
    assert not changeover_failures, changeover_failures
