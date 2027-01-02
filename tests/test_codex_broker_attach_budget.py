"""Offline owner-lock and independent startup-budget regression."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-broker-attach-budget-")
from contextlib import contextmanager
import socket
import threading
import time
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard import codex_daemon_broker
from spendguard.manage.token_operations import codex_broker_owner

ATTACH_TEST_TIME = 100.0
ATTACH_TEST_START_BUDGET = 11.0
ATTACH_TEST_ADMISSION_BUDGET = 19.0
ATTACH_TEST_STALLED_COMMIT_BUDGET = 0.2
ATTACH_TEST_BLOCKED_REQUEST_BYTES = 4 * 1024 * 1024
ATTACH_TEST_DRAIN_BYTES = 65536

@contextmanager
def attach_test_owner_lock(available):
    yield available


def assert_attach_waited_until_saturation(result, budget):
    assert "attach timed out" in result["error"]
    assert result["reason"] == "dispatch_saturated"
    assert result["waited_s"] >= budget


def test_broker_held_lock_reports_attach_timeout_without_starting():
    broker = codex_daemon_broker._CodexDaemonBroker(Mock())
    now = [ATTACH_TEST_TIME]

    def advance_broker_admission_pause(pause, deadline):
        now[0] += pause

    with patch.object(broker, "_become_owner_if_available", return_value=False), \
         patch.object(broker, "_call_owner", return_value=None), \
         patch.object(broker, "_broker_pause_attach", side_effect=advance_broker_admission_pause, create=True), \
         patch.object(codex_daemon_broker, "time", private_module_time(
             codex_daemon_broker, monotonic=lambda: now[0])), \
         patch.object(codex_daemon_broker.config, "single_instance_lock", side_effect=lambda _: attach_test_owner_lock(False)), \
         patch.object(codex_broker_owner, "ensure_codex_broker_owner_running") as start:
        result = broker.broker_run_warm("fixture", admission_timeout=ATTACH_TEST_ADMISSION_BUDGET)
    assert_attach_waited_until_saturation(result, ATTACH_TEST_ADMISSION_BUDGET)
    start.assert_not_called()


def test_broker_absent_owner_start_reuses_call_admission_deadline():
    broker = codex_daemon_broker._CodexDaemonBroker(Mock())
    with patch.object(broker, "_become_owner_if_available", return_value=False), \
         patch.object(broker, "_call_owner", side_effect=[None, {"text": "served"}]), \
         patch.object(broker, "_broker_pause_attach", create=True), \
         patch.object(codex_daemon_broker.config, "single_instance_lock", side_effect=lambda _: attach_test_owner_lock(True)), \
         patch.object(codex_daemon_broker, "time", private_module_time(
                 codex_daemon_broker, monotonic=Mock(return_value=ATTACH_TEST_TIME))), \
         patch.object(codex_daemon_broker, "_OWNER_START_TIMEOUT_S", ATTACH_TEST_START_BUDGET, create=True), \
         patch.object(codex_broker_owner, "ensure_codex_broker_owner_running") as start:
        assert broker.broker_run_warm("fixture", admission_timeout=ATTACH_TEST_ADMISSION_BUDGET)["text"] == "served"
    assert start.call_args.kwargs["deadline"] == ATTACH_TEST_TIME + ATTACH_TEST_ADMISSION_BUDGET


def test_broker_local_fan_passes_admission_signal_to_pool():
    local = Mock()
    broker = codex_daemon_broker._CodexDaemonBroker(local)
    callback = Mock()
    with patch.object(broker, "_become_owner_if_available", return_value=True):
        broker.broker_run_warm("fixture", admission_timeout=ATTACH_TEST_ADMISSION_BUDGET,
                               admission_callback=callback)
    assert local.run_warm.call_args.kwargs["admission_timeout"] == ATTACH_TEST_ADMISSION_BUDGET
    assert local.run_warm.call_args.kwargs["admission_callback"]() is True
    callback.assert_called_once_with()
    assert local.run_warm.call_args.kwargs["task_deadlines"].execution_deadline is not None


def test_broker_remote_fan_reports_pool_admission_before_result():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    callback = Mock()
    version = codex_daemon_broker._PROTOCOL_VERSION
    frames = [{"version": version, "admission_supported": True, "two_phase_admission": True},
              {"version": version, "admission_reserved": True},
              {"version": version, "result": {"text": "served"}}]
    with patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame"), \
            patch.object(codex_daemon_broker, "_receive_frame", side_effect=frames):
        result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET},
                                    admission_callback=callback)
    assert result["text"] == "served"
    callback.assert_called_once_with()


def test_broker_server_emits_pool_admission_before_result():
    local = Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET)
    local.run_warm.side_effect = lambda **kwargs: (kwargs["admission_callback"]() or {"text": "served"})
    broker = codex_daemon_broker._CodexDaemonBroker(local)
    assert broker._handler_slots.acquire(blocking=False)
    request = {"version": codex_daemon_broker._PROTOCOL_VERSION, "method": "run_warm",
               "kwargs": {"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET}}
    with patch.object(codex_daemon_broker, "_receive_frame", return_value=request), \
            patch.object(codex_daemon_broker, "_send_frame", return_value=None) as send, \
            patch.object(codex_daemon_broker, "_broker_request_ledger_lifetime",
                         side_effect=lambda *args, **kwargs: attach_test_owner_lock(True)):
        broker._serve_one(Mock())
    frames = [call.args[1] for call in send.call_args_list]
    assert frames[0]["admitted"] is True
    assert frames[1]["result"]["text"] == "served"

def test_broker_legacy_owner_reconnects_without_admission_kwargs():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    version = codex_daemon_broker._PROTOCOL_VERSION
    with patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame", return_value=None) as send, \
            patch.object(codex_daemon_broker, "_receive_frame",
                         side_effect=[{"version": version, "protocol_error": True},
                                      {"version": version, "result": {"text": "served"}}]):
        result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET})
    assert result["text"] == "served"
    assert all("admission_timeout" not in frame.args[1].get("kwargs", {}) for frame in send.call_args_list)


def test_broker_server_accepts_admission_handshake_before_request():
    local = Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET)
    local.run_warm.side_effect = lambda **kwargs: (kwargs["admission_callback"]() or {"text": "served"})
    broker = codex_daemon_broker._CodexDaemonBroker(local)
    assert broker._handler_slots.acquire(blocking=False)
    version = codex_daemon_broker._PROTOCOL_VERSION
    requests = [{"version": version, "method": codex_daemon_broker._ADMISSION_HANDSHAKE_METHOD, "kwargs": {}},
                {"version": version, "method": "run_warm",
                 "kwargs": {"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET}}]
    with patch.object(codex_daemon_broker, "_receive_frame", side_effect=requests), \
            patch.object(codex_daemon_broker, "_send_frame", return_value=None) as send, \
            patch.object(codex_daemon_broker, "_broker_request_ledger_lifetime",
                         side_effect=lambda *args, **kwargs: attach_test_owner_lock(True)):
        broker._serve_one(Mock())
    frames = [call.args[1] for call in send.call_args_list]
    assert frames == [{"version": version, "admission_supported": True, "admission_deadline_supported": True,
                       "two_phase_admission": True},
                      {"version": version, "admitted": True},
                      {"version": version, "result": {"text": "served"}}], frames


def test_broker_client_refuses_expired_deadline_after_connection():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    now = [ATTACH_TEST_TIME]
    admission_deadline = ATTACH_TEST_TIME + ATTACH_TEST_ADMISSION_BUDGET
    def delayed_connect(*args):
        now[0] = admission_deadline
    version = codex_daemon_broker._PROTOCOL_VERSION
    with patch.object(codex_daemon_broker, "time", private_module_time(
            codex_daemon_broker, monotonic=lambda: now[0])), \
            patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache", side_effect=delayed_connect), \
            patch.object(codex_daemon_broker, "_send_frame") as send, \
            patch.object(codex_daemon_broker, "_receive_frame",
                         side_effect=[{"version": version, "admission_supported": True},
                                      {"version": version, "result": {"text": "unexpected"}}]):
        result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET,
                                     "admission_deadline": admission_deadline},
                                    deadline=admission_deadline + ATTACH_TEST_START_BUDGET)
    assert result.get("reason") == "dispatch_saturated"
    assert not any(call.args[1].get("method") == "run_warm" for call in send.call_args_list)


def test_broker_client_preserves_handler_saturation_during_handshake():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    version = codex_daemon_broker._PROTOCOL_VERSION
    refusal = {"version": version, "result": {"error": "codex broker waiter limit reached",
                                              "reason": "dispatch_saturated"}}
    with patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame"), \
            patch.object(codex_daemon_broker, "_receive_frame", return_value=refusal):
        result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET})
    assert result == refusal["result"]


def test_broker_client_reads_refusal_when_handshake_write_breaks():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    version = codex_daemon_broker._PROTOCOL_VERSION
    refusal = {"version": version, "result": {"error": "codex broker waiter limit reached",
                                              "reason": "dispatch_saturated"}}
    with patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame", side_effect=BrokenPipeError()), \
            patch.object(codex_daemon_broker, "_receive_frame", return_value=refusal):
        result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET}, attempt_cap=1)
    assert result == refusal["result"]


def test_broker_client_omits_budget_for_legacy_admission_owner():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    now = [ATTACH_TEST_TIME]
    admission_deadline = ATTACH_TEST_TIME + ATTACH_TEST_ADMISSION_BUDGET
    def delayed_connect(*args):
        now[0] += ATTACH_TEST_START_BUDGET
    version = codex_daemon_broker._PROTOCOL_VERSION
    with patch.object(codex_daemon_broker, "time", private_module_time(
            codex_daemon_broker, monotonic=lambda: now[0])), \
            patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache", side_effect=delayed_connect), \
            patch.object(codex_daemon_broker, "_send_frame") as send, \
            patch.object(codex_daemon_broker, "_receive_frame",
                         side_effect=[{"version": version, "admission_supported": True},
                                      {"version": version, "result": {"text": "served"}}]):
        result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET,
                                     "admission_deadline": admission_deadline},
                                    deadline=admission_deadline + ATTACH_TEST_START_BUDGET)
    request = next(call.args[1] for call in send.call_args_list if call.args[1].get("method") == "run_warm")
    assert result["text"] == "served"
    assert "admission_timeout" not in request["kwargs"]
    assert "admission_deadline" not in request["kwargs"]


def test_broker_client_sends_absolute_deadline_to_supporting_owner():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    deadline = ATTACH_TEST_TIME + ATTACH_TEST_ADMISSION_BUDGET
    version = codex_daemon_broker._PROTOCOL_VERSION
    with patch.object(codex_daemon_broker, "time", private_module_time(
            codex_daemon_broker, monotonic=Mock(return_value=ATTACH_TEST_TIME))), \
            patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame") as send, \
            patch.object(codex_daemon_broker, "_receive_frame",
                         side_effect=[{"version": version, "admission_supported": True,
                                       "admission_deadline_supported": True, "two_phase_admission": True},
                                      {"version": version, "result": {"text": "served"}}]):
        result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET,
                                     "admission_deadline": deadline},
                                    deadline=deadline + ATTACH_TEST_START_BUDGET)
    request = next(call.args[1] for call in send.call_args_list if call.args[1].get("method") == "run_warm")
    assert result["text"] == "served"
    assert request["kwargs"]["admission_deadline"] == deadline
    assert "admission_timeout" not in request["kwargs"]


def test_broker_startup_expiry_refuses_before_reattach():
    broker = codex_daemon_broker._CodexDaemonBroker(Mock())
    now = [ATTACH_TEST_TIME]
    deadline = ATTACH_TEST_TIME + ATTACH_TEST_ADMISSION_BUDGET
    def delayed_start(**kwargs):
        now[0] = deadline
    with patch.object(codex_daemon_broker, "time", private_module_time(
            codex_daemon_broker, monotonic=lambda: now[0])), \
            patch.object(broker, "_call_owner", side_effect=[None, {"text": "unexpected"}]) as call, \
            patch.object(broker, "_broker_owner_lock_available", return_value=True), \
            patch.object(codex_broker_owner, "launchd_codex_broker_owner_supported", return_value=True), \
            patch.object(codex_broker_owner, "ensure_codex_broker_owner_running", side_effect=delayed_start):
        result = broker._attach_or_start_broker({"admission_deadline": deadline})
    assert result.get("reason") == "dispatch_saturated"
    assert call.call_count == 1


def test_broker_nested_divert_rechecks_after_warning():
    broker = codex_daemon_broker._CodexDaemonBroker(Mock())
    now = [ATTACH_TEST_TIME]
    def delayed_warning(*args):
        now[0] += ATTACH_TEST_ADMISSION_BUDGET
    callback = Mock()
    with patch.dict(codex_daemon_broker.os.environ, {codex_daemon_broker.config.CODEX_LEASE_ACTIVE_ENV: "1"}), \
            patch.object(codex_daemon_broker, "time", private_module_time(
                    codex_daemon_broker, monotonic=lambda: now[0])), \
            patch.object(codex_daemon_broker.config, "warn_once", side_effect=delayed_warning), \
            patch.object(codex_daemon_broker._execution_accessors, "resolve_run_cold_prompt") as cold:
        result = broker.broker_run_warm("fixture", admission_timeout=ATTACH_TEST_ADMISSION_BUDGET,
                                        admission_callback=callback)
    assert result.get("reason") == "dispatch_saturated"
    callback.assert_not_called()
    cold.assert_not_called()




def test_broker_two_phase_refusal_sends_no_go_before_provider():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    version = codex_daemon_broker._PROTOCOL_VERSION
    frames = [{"version": version, "admission_supported": True, "two_phase_admission": True},
              {"version": version, "admission_reserved": True},
              {"version": version, "result": {"reason": "dispatch_saturated"}}]
    with patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame") as send, \
            patch.object(codex_daemon_broker, "_receive_frame", side_effect=frames):
        result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET},
                                    admission_callback=lambda: False)
    assert result["reason"] == "dispatch_saturated"
    assert any(call.args[1].get("admission_go") is False for call in send.call_args_list)


def test_broker_legacy_handoff_commits_scoped_admission():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    version = codex_daemon_broker._PROTOCOL_VERSION
    events = []
    def send_frame(connection, frame, deadline=None):
        if frame.get("method") == "run_warm":
            events.append("send")
            assert "admission_timeout" not in frame["kwargs"]
            assert "admission_deadline" not in frame["kwargs"]
    def commit():
        events.append("commit")
        return True
    with patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame", side_effect=send_frame), \
            patch.object(codex_daemon_broker, "_receive_frame", side_effect=[
                {"version": version, "admission_supported": True},
                {"version": version, "result": {"text": "served"}}]):
        result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET}, admission_callback=commit)
    assert result["text"] == "served"
    assert events == ["commit", "send"]


def test_broker_server_reservation_waits_for_client_commit():
    local = Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET)
    provider = Mock(return_value={"text": "served"})
    def pool_call(**kwargs):
        if kwargs["admission_callback"]() is False:
            return {"reason": "dispatch_saturated"}
        return provider()
    local.run_warm.side_effect = pool_call
    broker = codex_daemon_broker._CodexDaemonBroker(local)
    assert broker._handler_slots.acquire(blocking=False)
    version = codex_daemon_broker._PROTOCOL_VERSION
    frames = [{"version": version, "method": "run_warm", "two_phase_admission": True,
               "kwargs": {"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET}},
              {"version": version, "admission_go": False}]
    with patch.object(codex_daemon_broker, "_receive_frame", side_effect=frames), \
            patch.object(codex_daemon_broker, "_send_frame") as send, \
            patch.object(codex_daemon_broker, "_broker_request_ledger_lifetime",
                         side_effect=lambda *args, **kwargs: attach_test_owner_lock(True)):
        broker._serve_one(Mock())
    assert send.call_args_list[0].args[1]["admission_reserved"] is True
    assert send.call_args_list[1].args[1]["result"]["reason"] == "dispatch_saturated"
    provider.assert_not_called()


def test_broker_timeout_only_two_phase_sends_absolute_deadline():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    version = codex_daemon_broker._PROTOCOL_VERSION
    with patch.object(codex_daemon_broker, "time", private_module_time(
            codex_daemon_broker, monotonic=Mock(return_value=ATTACH_TEST_TIME))), \
            patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame") as send, \
            patch.object(codex_daemon_broker, "_receive_frame", side_effect=[
                {"version": version, "admission_supported": True, "two_phase_admission": True},
                {"version": version, "admission_reserved": True},
                {"version": version, "result": {"text": "served"}}]):
        result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET},
                                    admission_callback=lambda: True)
    request = next(call.args[1] for call in send.call_args_list if call.args[1].get("method") == "run_warm")
    assert request["kwargs"]["admission_deadline"] == ATTACH_TEST_TIME + ATTACH_TEST_ADMISSION_BUDGET
    assert result["text"] == "served"


def test_broker_saturation_refuses_without_reading_client():
    broker = codex_daemon_broker._CodexDaemonBroker(Mock())
    connection = Mock()
    broker._listener = Mock()
    broker._listener.accept.side_effect = [(connection, None), OSError()]
    broker._handler_slots = Mock()
    broker._handler_slots.acquire.return_value = False
    version = codex_daemon_broker._PROTOCOL_VERSION
    with patch.object(codex_daemon_broker, "_receive_frame") as receive, \
            patch.object(codex_daemon_broker, "_send_frame") as send:
        broker._serve_connections()
    receive.assert_not_called()
    assert send.call_args_list[0].args[1]["result"]["reason"] == "dispatch_saturated"


def test_broker_reservation_timeout_releases_handler_and_refuses():
    local = Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET)
    provider = Mock()
    def pool_call(**kwargs):
        return provider() if kwargs["admission_callback"]() else {"reason": "dispatch_saturated"}
    local.run_warm.side_effect = pool_call
    broker = codex_daemon_broker._CodexDaemonBroker(local)
    assert broker._handler_slots.acquire(blocking=False)
    version = codex_daemon_broker._PROTOCOL_VERSION
    deadline = ATTACH_TEST_TIME + ATTACH_TEST_ADMISSION_BUDGET
    request = {"version": version, "method": "run_warm", "two_phase_admission": True,
               "kwargs": {"admission_deadline": deadline}}
    def receive(connection, *args):
        if not args:
            raise AssertionError("commit read needs admission deadline")
        assert args[0] == deadline
        raise TimeoutError()
    with patch.object(codex_daemon_broker, "_receive_broker_admission_request", return_value=request), \
            patch.object(codex_daemon_broker, "_receive_frame", side_effect=receive), \
            patch.object(codex_daemon_broker, "_send_frame") as send, \
            patch.object(codex_daemon_broker, "_broker_request_ledger_lifetime",
                         side_effect=lambda *args, **kwargs: attach_test_owner_lock(True)):
        broker._serve_one(Mock())
    provider.assert_not_called()
    assert send.call_args_list[-1].args[1]["result"]["reason"] == "dispatch_saturated"
    assert broker._handler_slots.acquire(blocking=False)
    broker._handler_slots.release()


def test_broker_client_does_not_commit_after_reservation_deadline():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    now = [ATTACH_TEST_TIME]
    deadline = ATTACH_TEST_TIME + ATTACH_TEST_ADMISSION_BUDGET
    version = codex_daemon_broker._PROTOCOL_VERSION
    def receive(connection, deadline=None):
        if now[0] == ATTACH_TEST_TIME:
            now[0] += 1
            return {"version": version, "two_phase_admission": True}
        now[0] = deadline
        return {"version": version, "admission_reserved": True}
    callback = Mock(return_value=True)
    with patch.object(codex_daemon_broker, "time", private_module_time(
            codex_daemon_broker, monotonic=lambda: now[0])), \
            patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame") as send, \
            patch.object(codex_daemon_broker, "_receive_frame", side_effect=receive):
        result = broker._call_owner({"admission_deadline": deadline}, deadline=deadline + ATTACH_TEST_START_BUDGET,
                                    admission_callback=callback)
    assert result["reason"] == "dispatch_saturated"
    callback.assert_not_called()
    assert not any(call.args[1].get("admission_go") is True for call in send.call_args_list)


def test_broker_stalled_commit_releases_reserved_worker():
    local = Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET)
    provider = Mock()
    def pool_call(**kwargs):
        return provider() if kwargs["admission_callback"]() else {"reason": "dispatch_saturated"}
    local.run_warm.side_effect = pool_call
    broker = codex_daemon_broker._CodexDaemonBroker(local)
    assert broker._handler_slots.acquire(blocking=False)
    client, server = socket.socketpair()
    client.settimeout(ATTACH_TEST_START_BUDGET)
    version = codex_daemon_broker._PROTOCOL_VERSION
    request = {"version": version, "method": "run_warm", "two_phase_admission": True,
               "kwargs": {"admission_deadline": time.monotonic() + ATTACH_TEST_STALLED_COMMIT_BUDGET}}
    with patch.object(codex_daemon_broker, "_broker_request_ledger_lifetime",
                      side_effect=lambda *args, **kwargs: attach_test_owner_lock(True)):
        worker = threading.Thread(target=broker._serve_one, args=(server,))
        worker.start()
        try:
            codex_daemon_broker._send_frame(client, request)
            assert codex_daemon_broker._receive_frame(client)["admission_reserved"] is True
            assert codex_daemon_broker._receive_frame(client)["result"]["reason"] == "dispatch_saturated"
        finally:
            client.close()
            worker.join(ATTACH_TEST_START_BUDGET)
    assert not worker.is_alive()
    provider.assert_not_called()
    assert broker._handler_slots.acquire(blocking=False)
    broker._handler_slots.release()


def test_broker_commit_expiring_inside_callback_is_admitted_failure():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    now = [ATTACH_TEST_TIME]
    deadline = ATTACH_TEST_TIME + ATTACH_TEST_ADMISSION_BUDGET
    version = codex_daemon_broker._PROTOCOL_VERSION
    def commit():
        now[0] = deadline
        return True
    with patch.object(codex_daemon_broker, "time", private_module_time(
            codex_daemon_broker, monotonic=lambda: now[0])), \
            patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame") as send, \
            patch.object(codex_daemon_broker, "_receive_frame", side_effect=[
                {"version": version, "two_phase_admission": True},
                {"version": version, "admission_reserved": True},
                {"version": version, "result": {"reason": "dispatch_saturated"}}]):
        result = broker._call_owner({"admission_deadline": deadline}, deadline=deadline + ATTACH_TEST_START_BUDGET,
                                    admission_callback=commit)
    assert "error" in result and result.get("reason") != "dispatch_saturated"
    assert not any(call.args[1].get("admission_go") is True for call in send.call_args_list)


def test_broker_server_refusal_after_commit_is_admitted_failure():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    version = codex_daemon_broker._PROTOCOL_VERSION
    with patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame"), \
            patch.object(codex_daemon_broker, "_receive_frame", side_effect=[
                {"version": version, "two_phase_admission": True},
                {"version": version, "admission_reserved": True},
                {"version": version, "result": {"reason": "dispatch_saturated"}}]):
        result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET},
                                    admission_callback=lambda: True)
    assert "error" in result and result.get("reason") != "dispatch_saturated"


if __name__ == "__main__":
    test_broker_held_lock_reports_attach_timeout_without_starting()
    test_broker_absent_owner_start_reuses_call_admission_deadline()
    test_broker_local_fan_passes_admission_signal_to_pool()
    test_broker_remote_fan_reports_pool_admission_before_result()
    test_broker_server_emits_pool_admission_before_result()
    test_broker_legacy_owner_reconnects_without_admission_kwargs()
    test_broker_server_accepts_admission_handshake_before_request()
    test_broker_client_refuses_expired_deadline_after_connection()
    test_broker_client_preserves_handler_saturation_during_handshake()
    test_broker_client_reads_refusal_when_handshake_write_breaks()
    test_broker_client_omits_budget_for_legacy_admission_owner()
    test_broker_client_sends_absolute_deadline_to_supporting_owner()
    test_broker_startup_expiry_refuses_before_reattach()
    test_broker_nested_divert_rechecks_after_warning()

    test_broker_two_phase_refusal_sends_no_go_before_provider()
    test_broker_legacy_handoff_commits_scoped_admission()
    test_broker_server_reservation_waits_for_client_commit()
    test_broker_timeout_only_two_phase_sends_absolute_deadline()
    test_broker_saturation_refuses_without_reading_client()
    test_broker_reservation_timeout_releases_handler_and_refuses()
    test_broker_client_does_not_commit_after_reservation_deadline()
    test_broker_stalled_commit_releases_reserved_worker()
    test_broker_commit_expiring_inside_callback_is_admitted_failure()
    test_broker_server_refusal_after_commit_is_admitted_failure()


def test_broker_commit_reply_has_only_serving_thread_reader():
    """A peek racing a consumed commit must never hold the handler slot."""
    reader_threads = []
    observed = threading.Event()
    committed = threading.Event()
    client, raw_server = socket.socketpair()
    client.settimeout(ATTACH_TEST_START_BUDGET)

    class TrackedBrokerSocket:
        def __getattr__(self, name):
            return getattr(raw_server, name)

        def recv(self, *args):
            reader_threads.append(threading.current_thread().name)
            if threading.current_thread().name == "codex-broker-ledger-abandonment":
                observed.set()
                committed.wait(ATTACH_TEST_START_BUDGET)
            return raw_server.recv(*args)

        def settimeout(self, value):
            raw_server.settimeout(value)
            if value is None and observed.is_set():
                committed.set()

    local = Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET)
    local.run_warm.side_effect = lambda **kwargs: {"accepted": kwargs["admission_callback"]()}
    broker = codex_daemon_broker._CodexDaemonBroker(local)
    assert broker._handler_slots.acquire(blocking=False)
    version = codex_daemon_broker._PROTOCOL_VERSION
    worker = threading.Thread(target=broker._serve_one, args=(TrackedBrokerSocket(),), name="broker-serving-test")
    original_receive = codex_daemon_broker._receive_frame
    reservation_sent = threading.Event()
    original_send = codex_daemon_broker._send_frame
    def coordinated_send(connection, frame, deadline=None):
        original_send(connection, frame, deadline)
        if frame.get("admission_reserved"):
            reservation_sent.set()
    def coordinated_receive(connection, *args):
        if connection is not client and reservation_sent.is_set():
            observed.wait(ATTACH_TEST_STALLED_COMMIT_BUDGET)
        return original_receive(connection, *args)
    patches = (patch.object(codex_daemon_broker, "_send_frame", side_effect=coordinated_send),
               patch.object(codex_daemon_broker, "_receive_frame", side_effect=coordinated_receive))
    for item in patches:
        item.start()
    worker.start()
    try:
        codex_daemon_broker._send_frame(client, {"version": version, "method": "run_warm",
            "two_phase_admission": True,
            "kwargs": {"admission_deadline": time.monotonic() + ATTACH_TEST_START_BUDGET}})
        assert codex_daemon_broker._receive_frame(client)["admission_reserved"] is True
        codex_daemon_broker._send_frame(client, {"version": version, "admission_go": True})
        # Give an observer an opportunity to peek while the reply is pending.
        observed.wait(ATTACH_TEST_STALLED_COMMIT_BUDGET)
        committed.set()
        assert codex_daemon_broker._receive_frame(client)["result"]["accepted"] is True
        worker.join(ATTACH_TEST_STALLED_COMMIT_BUDGET)
        assert not worker.is_alive(), "socket observer retained the handler"
        assert set(reader_threads) == {worker.name}
    finally:
        committed.set()
        client.close()
        worker.join(ATTACH_TEST_START_BUDGET)
        raw_server.close()
        for item in reversed(patches):
            item.stop()

if __name__ == "__main__":
    test_broker_commit_reply_has_only_serving_thread_reader()


def test_broker_admission_reads_expire_and_release_peer():
    for stall_reservation in (False, True):
        client, server = socket.socketpair()
        peer_closed = threading.Event()
        version = codex_daemon_broker._PROTOCOL_VERSION

        def stall_admission_peer(server=server, stall_reservation=stall_reservation,
                                 version=version, peer_closed=peer_closed):
            try:
                codex_daemon_broker._receive_frame(server)
                if stall_reservation:
                    codex_daemon_broker._send_frame(server, {"version": version, "two_phase_admission": True})
                    codex_daemon_broker._receive_frame(server)
                server.settimeout(ATTACH_TEST_START_BUDGET)
                if not server.recv(1):
                    peer_closed.set()
            finally:
                server.close()

        worker = threading.Thread(target=stall_admission_peer)
        worker.start()
        broker = codex_daemon_broker._CodexDaemonBroker(
            Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
        deadline = time.monotonic() + ATTACH_TEST_STALLED_COMMIT_BUDGET
        try:
            with patch.object(codex_daemon_broker.socket, "socket", return_value=client), \
                    patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"):
                result = broker._call_owner({"admission_deadline": deadline}, attempt_cap=1,
                                            deadline=deadline + ATTACH_TEST_START_BUDGET)
            assert result["reason"] == "dispatch_saturated"
            assert peer_closed.wait(ATTACH_TEST_STALLED_COMMIT_BUDGET)
            assert time.monotonic() < deadline + ATTACH_TEST_STALLED_COMMIT_BUDGET
        finally:
            client.close()
            worker.join(ATTACH_TEST_START_BUDGET)
        assert not worker.is_alive()


if __name__ == "__main__":
    test_broker_admission_reads_expire_and_release_peer()


def test_broker_scoped_admission_commits_before_legacy_handoff():
    for legacy_support in (False, True):
        broker = codex_daemon_broker._CodexDaemonBroker(
            Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
        version = codex_daemon_broker._PROTOCOL_VERSION
        events = []
        callback = Mock(side_effect=lambda events=events: events.append("commit") or True)
        def track_legacy_handoff(connection, frame, deadline=None, events=events):
            if frame.get("method") == "run_warm":
                events.append("send")
        with patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
                patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
                patch.object(codex_daemon_broker, "_send_frame", side_effect=track_legacy_handoff), \
                patch.object(codex_daemon_broker, "_receive_frame", side_effect=[
                    {"version": version, "admission_supported": legacy_support},
                    {"version": version, "result": {"text": "served"}}]):
            result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET},
                                        admission_callback=callback)
        assert result["text"] == "served"
        assert events == ["commit", "send"]


if __name__ == "__main__":
    test_broker_scoped_admission_commits_before_legacy_handoff()


def test_broker_nested_cold_defers_admission_until_request_prepared():
    broker = codex_daemon_broker._CodexDaemonBroker(Mock())
    callback = Mock(return_value=True)
    deadline = time.monotonic() + ATTACH_TEST_ADMISSION_BUDGET

    def prepared_cold_request(*args, **kwargs):
        callback.assert_not_called()
        admission = codex_daemon_broker._execution_accessors.bulk_fan_admission_context.get()
        assert admission[0] == deadline
        assert admission[2].execution_deadline is None
        assert admission[1]()
        assert admission[2].execution_deadline is not None
        return {"text": "served"}

    with patch.dict(codex_daemon_broker.os.environ, {codex_daemon_broker.config.CODEX_LEASE_ACTIVE_ENV: "1"}), \
            patch.object(codex_daemon_broker.config, "warn_once"), \
            patch.object(codex_daemon_broker._execution_accessors, "resolve_run_cold_prompt",
                         side_effect=prepared_cold_request):
        result = broker.broker_run_warm("fixture", admission_deadline=deadline, admission_callback=callback)
    assert result["text"] == "served"
    callback.assert_called_once_with()


if __name__ == "__main__":
    test_broker_nested_cold_defers_admission_until_request_prepared()


def test_broker_request_send_expires_with_admission_deadline():
    client, server = socket.socketpair()
    peer_closed = threading.Event()
    version = codex_daemon_broker._PROTOCOL_VERSION

    def stall_broker_request_reader():
        try:
            codex_daemon_broker._receive_frame(server)
            codex_daemon_broker._send_frame(server, {"version": version, "two_phase_admission": True})
            time.sleep(ATTACH_TEST_STALLED_COMMIT_BUDGET * 2)
            while server.recv(ATTACH_TEST_DRAIN_BYTES):
                pass
            peer_closed.set()
        finally:
            server.close()

    worker = threading.Thread(target=stall_broker_request_reader)
    worker.start()
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    deadline = time.monotonic() + ATTACH_TEST_STALLED_COMMIT_BUDGET
    try:
        with patch.object(codex_daemon_broker.socket, "socket", return_value=client), \
                patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"):
            result = broker._call_owner({"admission_deadline": deadline, "prompt": "x" * ATTACH_TEST_BLOCKED_REQUEST_BYTES},
                                        attempt_cap=1, deadline=deadline + ATTACH_TEST_START_BUDGET)
        assert result["reason"] == "dispatch_saturated"
        assert time.monotonic() < deadline + ATTACH_TEST_STALLED_COMMIT_BUDGET
    finally:
        client.close()
        worker.join(ATTACH_TEST_START_BUDGET)
    assert not worker.is_alive()
    assert peer_closed.is_set()


if __name__ == "__main__":
    test_broker_request_send_expires_with_admission_deadline()


BROKER_DRIP_EXECUTION_BUDGET_S = 0.2
BROKER_DRIP_INTERVAL_S = 0.04
BROKER_DRIP_CLEANUP_S = 3.0


def test_broker_response_byte_drip_cannot_extend_execution_deadline():
    client, server = socket.socketpair()
    version = codex_daemon_broker._PROTOCOL_VERSION
    stopped = threading.Event()
    payload = b'{"version": ' + str(version).encode() + b', "result": {"text": "served"}}'
    frame = codex_daemon_broker._FRAME_HEADER.pack(len(payload)) + payload

    def drip_broker_response():
        try:
            codex_daemon_broker._receive_frame(server)
            codex_daemon_broker._send_frame(server, {"version": version, "two_phase_admission": True})
            codex_daemon_broker._receive_frame(server)
            codex_daemon_broker._send_frame(server, {"version": version, "admission_reserved": True})
            codex_daemon_broker._receive_frame(server)
            for byte in frame:
                if stopped.wait(BROKER_DRIP_INTERVAL_S):
                    break
                server.sendall(bytes([byte]))
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            server.close()

    worker = threading.Thread(target=drip_broker_response)
    worker.start()
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=BROKER_DRIP_EXECUTION_BUDGET_S, STARTUP_TIMEOUT_S=0))
    results = []

    def call_dripping_broker():
        with patch.object(codex_daemon_broker.socket, "socket", return_value=client), \
                patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
                patch.object(codex_daemon_broker, "_broker_response_timeout", return_value=BROKER_DRIP_EXECUTION_BUDGET_S):
            results.append(broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET,
                                               "timeout": BROKER_DRIP_EXECUTION_BUDGET_S},
                                              admission_callback=lambda: True, attempt_cap=1))

    caller = threading.Thread(target=call_dripping_broker)
    caller.start()
    try:
        caller.join(BROKER_DRIP_EXECUTION_BUDGET_S * 3)
        assert not caller.is_alive()
        assert "error" in results[0]
    finally:
        stopped.set()
        client.close()
        worker.join(BROKER_DRIP_CLEANUP_S)
        caller.join(BROKER_DRIP_CLEANUP_S)
    assert not worker.is_alive()
    assert not caller.is_alive()


if __name__ == "__main__":
    test_broker_response_byte_drip_cannot_extend_execution_deadline()


def test_broker_owner_receives_the_client_admission_deadlines():
    from spendguard.manage.routing import FanAdmissionClock

    client, server = socket.socketpair()
    task_key = object()
    clock = FanAdmissionClock([task_key], admission_bound=ATTACH_TEST_ADMISSION_BUDGET,
                              execution_bound=ATTACH_TEST_START_BUDGET, monotonic=time.monotonic)
    original = clock.task_deadlines(task_key)
    observed = []

    def execute_with_remote_clock(**kwargs):
        remote = kwargs["task_deadlines"]
        assert remote.admission_deadline == original.admission_deadline
        assert remote.execution_deadline is None
        assert kwargs["admission_callback"]() is True
        observed.append((remote.task_admitted_at, remote.execution_deadline))
        return {"text": "served"}

    local = Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=0)
    local.run_warm.side_effect = execute_with_remote_clock
    broker = codex_daemon_broker._CodexDaemonBroker(local)
    assert broker._handler_slots.acquire(blocking=False)
    worker = threading.Thread(target=broker._serve_one, args=(server,))
    try:
        with patch.object(codex_daemon_broker.socket, "socket", return_value=client), \
                patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
                patch.object(codex_daemon_broker, "_broker_request_ledger_lifetime",
                             side_effect=lambda *args, **kwargs: attach_test_owner_lock(True)):
            worker.start()
            result = broker._call_owner({"timeout": ATTACH_TEST_START_BUDGET},
                                        admission_callback=lambda: clock.record_fan_admission(task_key),
                                        task_deadlines=original, attempt_cap=1)
    finally:
        client.close()
        worker.join(BROKER_DRIP_CLEANUP_S)
    assert not worker.is_alive()
    assert result["text"] == "served"
    assert observed == [(original.task_admitted_at, original.execution_deadline)]


if __name__ == "__main__":
    test_broker_owner_receives_the_client_admission_deadlines()


def test_broker_standalone_owner_has_one_task_clock():
    observed = []
    def capture_standalone_clock(**kwargs):
        task = kwargs["task_deadlines"]
        assert task.execution_deadline is None
        assert kwargs["admission_callback"]() is True
        observed.append(task)
        return {"text": "served"}
    local = Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=0)
    local.run_warm.side_effect = capture_standalone_clock
    broker = codex_daemon_broker._CodexDaemonBroker(local)
    with patch.object(broker, "_become_owner_if_available", return_value=True):
        assert broker.broker_run_warm("fixture", timeout=ATTACH_TEST_START_BUDGET)["text"] == "served"
    assert observed[0].execution_deadline > observed[0].task_admitted_at


if __name__ == "__main__":
    test_broker_standalone_owner_has_one_task_clock()

BROKER_JOIN_BUDGET_S = 0.1
BROKER_JOIN_OBSERVATION_S = 0.6


def test_broker_legacy_owner_wait_respects_request_lifetime():
    release = threading.Event()
    completed = threading.Event()
    local = Mock()
    local.run_warm.side_effect = lambda **kwargs: release.wait()
    server, client = socket.socketpair()
    result = []
    def serve():
        result.append(codex_daemon_broker._run_broker_request_with_socket_owner(
            server, local, "run_warm", {}, {}, BROKER_JOIN_BUDGET_S))
        completed.set()
    worker = threading.Thread(target=serve)
    try:
        with patch.object(codex_daemon_broker, "_broker_request_ledger_lifetime",
                          side_effect=lambda *args, **kwargs: attach_test_owner_lock(Mock())):
            worker.start()
            bounded = completed.wait(BROKER_JOIN_OBSERVATION_S)
    finally:
        release.set()
        worker.join(BROKER_JOIN_OBSERVATION_S)
        server.close()
        client.close()
    assert bounded
    assert "deadline" in result[0]["error"]


if __name__ == "__main__":
    test_broker_legacy_owner_wait_respects_request_lifetime()


def test_broker_connection_loss_after_admission_is_named_and_not_retried():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    version = codex_daemon_broker._PROTOCOL_VERSION
    frames = [{"version": version, "admission_supported": True, "two_phase_admission": True},
              {"version": version, "admission_reserved": True}, ConnectionError("disconnected")]
    with patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache") as connect, \
            patch.object(codex_daemon_broker, "_send_frame"), \
            patch.object(codex_daemon_broker, "_receive_frame", side_effect=frames):
        result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET})
    assert result["reason"] == "broker_connection_lost_after_admission"
    connect.assert_called_once()


if __name__ == "__main__":
    test_broker_connection_loss_after_admission_is_named_and_not_retried()
