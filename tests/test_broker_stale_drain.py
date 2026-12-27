"""A stale broker must finish its admitted lease before supervised cutover."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-broker-stale-drain-")

import os
import json
import queue
import threading
from unittest.mock import patch

from spendguard.manage.token_operations import codex_daemon, codex_daemon_broker
from spendguard.platform import release
from spendguard.store.configuration import config


TEST_WAIT_S = 10.0
TEST_HEALTH_INTERVAL_S = 1.0
TEST_EXECUTION_BUDGET_S = 60.0
TEST_PROMPT = "broker drain fixture"
TEST_ANSWER = "completed answer"
TEST_RUNNING_IDENTITY = "running-source"
TEST_TARGET_IDENTITY = "target-source"
TEST_NEXT_TARGET_IDENTITY = "next-target-source"


class WaitingBrokerWorker:
    def __init__(self):
        self.entered = threading.Event()
        self.finish = threading.Event()
        self.calls = 0

    def running(self):
        return True

    def shutdown(self):
        return None

    def run_warm(self, **kwargs):
        self.calls += 1
        callback = kwargs.get("admission_callback")
        if callback is not None:
            assert callback() is not False
        self.entered.set()
        assert self.finish.wait(TEST_WAIT_S)
        return {"text": TEST_ANSWER, "error": None}


class DrivenBrokerTicks:
    def __init__(self):
        self.ticks = queue.Queue()
        self.next_tick = threading.Event()
        self.wait_count = 0

    def wait(self, _interval):
        self.wait_count += 1
        if self.wait_count > 1:
            self.next_tick.set()
        return self.ticks.get(timeout=TEST_WAIT_S)

    def set(self):
        self.ticks.put(True)

    def is_set(self):
        return False

    def tick(self):
        self.ticks.put(False)


def _run_owner_drain(*, source_stale, resource_exhausted):
    worker = WaitingBrokerWorker()
    settings = {"size": 1, "isolate_homes": False, "health_interval_s": TEST_HEALTH_INTERVAL_S,
                "respawn_backoff_s": TEST_HEALTH_INTERVAL_S}
    admission = {"max_waiters": 1, "recycle_on_timeout": False, "lease_idle_s": TEST_HEALTH_INTERVAL_S,
                 "lease_max_s": TEST_EXECUTION_BUDGET_S}
    decision = {"should_respawn": source_stale, "running_identity": TEST_RUNNING_IDENTITY,
                "target_identity": TEST_TARGET_IDENTITY, "target_label": "source"}
    decisions_seen = queue.Queue()
    restart_requested = threading.Event()
    answer = {}
    exit_result = {}

    def stale_decision():
        decisions_seen.put(True)
        return decision

    with patch.object(config, "codex_daemon_pool_settings", return_value=settings), \
         patch.object(config, "codex_daemon_admission_settings", return_value=admission), \
         patch.object(release, "current_respawn_decision", side_effect=stale_decision):
        pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
        pool.pool_restart_requested = restart_requested.is_set
        broker = codex_daemon_broker._CodexDaemonBroker(pool)
        ticks = DrivenBrokerTicks()
        broker._stopping = ticks
        broker._owner_pid = os.getpid()

        def run_owner():
            try:
                exit_result["return"] = broker.broker_owner_serve_forever()
            except SystemExit as exc:
                exit_result["code"] = exc.code
            finally:
                exit_result["finished"] = True

        with patch.object(broker, "_become_owner_if_available", return_value=True):
            owner = threading.Thread(target=run_owner)
            turn = threading.Thread(target=lambda: answer.update(
                broker.broker_run_warm(TEST_PROMPT, timeout=TEST_EXECUTION_BUDGET_S,
                                       recycle_on_timeout=False)))
            try:
                owner.start()
                turn.start()
                assert worker.entered.wait(TEST_WAIT_S)
                if resource_exhausted:
                    restart_requested.set()
                ticks.tick()
                assert decisions_seen.get(timeout=TEST_WAIT_S)
                assert ticks.next_tick.wait(TEST_WAIT_S)
                assert "finished" not in exit_result
                if source_stale:
                    status = broker.broker_pool_lifecycle_status()
                    assert status["pending_update"]["running_identity"] == TEST_RUNNING_IDENTITY
                    assert status["pending_update"]["target_identity"] == TEST_TARGET_IDENTITY
                    assert status["pending_update"]["age_s"] >= 0
                ticks.tick()
                assert decisions_seen.get(timeout=TEST_WAIT_S)
                assert "finished" not in exit_result
                if resource_exhausted:
                    refused = broker.broker_run_warm(TEST_PROMPT, timeout=TEST_EXECUTION_BUDGET_S)
                    assert refused["reason"] == "dispatch_saturated", refused
                worker.finish.set()
                turn.join(TEST_WAIT_S)
                assert not turn.is_alive()
                assert answer["text"] == TEST_ANSWER
                if source_stale:
                    later_answer = broker.broker_run_warm(
                        TEST_PROMPT, timeout=TEST_EXECUTION_BUDGET_S, recycle_on_timeout=False)
                    assert later_answer.get("text") == TEST_ANSWER, later_answer
                    assert worker.calls == 2
                else:
                    assert worker.calls == 1
                ticks.tick()
                owner.join(TEST_WAIT_S)
                assert not owner.is_alive()
                if source_stale:
                    assert exit_result["code"] == 0
                else:
                    assert exit_result["return"] is False
            finally:
                worker.finish.set()
                ticks.set()
                turn.join(TEST_WAIT_S)
                owner.join(TEST_WAIT_S)


def test_stale_owner_serves_active_turn_then_exits():
    _run_owner_drain(source_stale=True, resource_exhausted=False)


def test_resource_exhaustion_waits_for_active_turn():
    _run_owner_drain(source_stale=False, resource_exhausted=True)


def test_pending_source_update_logs_once_per_target():
    pool = codex_daemon._CodexDaemonPool(lambda: WaitingBrokerWorker(), size=1)
    broker = codex_daemon_broker._CodexDaemonBroker(pool)
    decision = {"should_respawn": True, "running_identity": TEST_RUNNING_IDENTITY,
                "target_identity": TEST_TARGET_IDENTITY, "target_label": "source"}
    with patch.object(config, "warn_once") as log:
        broker._record_broker_source_decision(decision)
        first = broker._broker_status_with_pending_update({})["pending_update"]
        broker._record_broker_source_decision(decision)
        again = broker._broker_status_with_pending_update({})["pending_update"]
        assert first["since"] == again["since"]
        assert log.call_count == 1
        broker._record_broker_source_decision({**decision, "target_identity": TEST_NEXT_TARGET_IDENTITY})
        assert log.call_count == 2
        assert broker._broker_status_with_pending_update({})["pending_update"]["target_identity"] == (
            TEST_NEXT_TARGET_IDENTITY)


def test_idle_exit_closes_acceptance_atomically():
    class WaitingListener:
        def __init__(self):
            self.accepting = threading.Event()
            self.delivered = threading.Event()
            self.requests = queue.Queue()

        def accept(self):
            self.accepting.set()
            request = self.requests.get(timeout=TEST_WAIT_S)
            self.delivered.set()
            return request, None

    class ClosingConnection:
        def __init__(self):
            self.closed = threading.Event()
            self.sent = bytearray()

        def setblocking(self, _enabled):
            return None

        def sendall(self, data):
            self.sent.extend(data)

        def close(self):
            self.closed.set()

    class TrackingRoleLock:
        def __init__(self):
            self.lock = threading.RLock()
            self.acceptor_attempt = queue.Queue()

        def __enter__(self):
            if threading.current_thread() is acceptor:
                if self.lock.acquire(blocking=False):
                    self.acceptor_attempt.put("acquired")
                else:
                    self.acceptor_attempt.put("blocked")
                    self.lock.acquire()
            else:
                self.lock.acquire()
            return self

        def __exit__(self, *_exc):
            self.lock.release()

    pool = codex_daemon._CodexDaemonPool(lambda: WaitingBrokerWorker(), size=1)
    broker = codex_daemon_broker._CodexDaemonBroker(pool)
    role_lock = TrackingRoleLock()
    broker._role_lock = role_lock
    listener = WaitingListener()
    broker._listener = listener
    checking = threading.Event()
    release_check = threading.Event()
    served = threading.Event()
    outcome = {}

    def check_leases():
        checking.set()
        assert release_check.wait(TEST_WAIT_S)
        return False

    def close_idle():
        outcome["closed"] = broker._prepare_broker_idle_exit()

    broker._local.pool_has_active_leases = check_leases
    broker._serve_one = lambda _connection: served.set()
    acceptor = threading.Thread(target=broker._serve_connections)
    closer = threading.Thread(target=close_idle)
    request = ClosingConnection()
    try:
        acceptor.start()
        assert listener.accepting.wait(TEST_WAIT_S)
        closer.start()
        assert checking.wait(TEST_WAIT_S)
        listener.requests.put(request)
        assert listener.delivered.wait(TEST_WAIT_S)
        assert role_lock.acceptor_attempt.get(timeout=TEST_WAIT_S) == "blocked"
        release_check.set()
        closer.join(TEST_WAIT_S)
        assert not served.is_set(), "request crossed the idle admission boundary"
        acceptor.join(TEST_WAIT_S)
        assert not closer.is_alive() and not acceptor.is_alive()
        assert outcome["closed"] is True
        assert request.closed.is_set()
        frame_size = codex_daemon_broker._FRAME_HEADER.size
        refusal = json.loads(request.sent[frame_size:].decode("utf-8"))
        assert refusal["result"]["reason"] == "dispatch_saturated"
    finally:
        release_check.set()
        listener.requests.put(request)
        broker._stopping.set()
        closer.join(TEST_WAIT_S)
        acceptor.join(TEST_WAIT_S)


if __name__ == "__main__":
    test_stale_owner_serves_active_turn_then_exits()
    test_resource_exhaustion_waits_for_active_turn()
    test_pending_source_update_logs_once_per_target()
    test_idle_exit_closes_acceptance_atomically()
