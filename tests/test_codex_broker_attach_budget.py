"""Offline owner-lock and independent startup-budget regression."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-broker-attach-budget-")
from contextlib import contextmanager
from unittest.mock import Mock, patch
from spendguard import codex_daemon_broker
from spendguard.manage.token_operations import codex_broker_owner

ATTACH_TEST_TIME = 100.0
ATTACH_TEST_START_BUDGET = 11.0
ATTACH_TEST_ADMISSION_BUDGET = 19.0

@contextmanager
def attach_test_owner_lock(available):
    yield available


def test_broker_held_lock_reports_attach_timeout_without_starting():
    broker = codex_daemon_broker._CodexDaemonBroker(Mock())
    with patch.object(broker, "_become_owner_if_available", return_value=False), \
         patch.object(broker, "_call_owner", return_value=None), \
         patch.object(codex_daemon_broker.config, "single_instance_lock", side_effect=lambda _: attach_test_owner_lock(False)), \
         patch.object(codex_broker_owner, "ensure_codex_broker_owner_running") as start:
        result = broker.broker_run_warm("fixture")
    assert "attach timed out" in result["error"]
    start.assert_not_called()


def test_broker_absent_owner_has_independent_start_budget():
    broker = codex_daemon_broker._CodexDaemonBroker(Mock())
    with patch.object(broker, "_become_owner_if_available", return_value=False), \
         patch.object(broker, "_call_owner", side_effect=[None, {"text": "served"}]), \
         patch.object(codex_daemon_broker.config, "single_instance_lock", side_effect=lambda _: attach_test_owner_lock(True)), \
         patch.object(codex_daemon_broker.time, "monotonic", return_value=ATTACH_TEST_TIME), \
         patch.object(codex_daemon_broker, "_OWNER_START_TIMEOUT_S", ATTACH_TEST_START_BUDGET, create=True), \
         patch.object(codex_broker_owner, "ensure_codex_broker_owner_running") as start:
        assert broker.broker_run_warm("fixture")["text"] == "served"
    assert start.call_args.kwargs["deadline"] == ATTACH_TEST_TIME + ATTACH_TEST_START_BUDGET


def test_broker_local_fan_passes_admission_signal_to_pool():
    local = Mock()
    broker = codex_daemon_broker._CodexDaemonBroker(local)
    callback = Mock()
    with patch.object(broker, "_become_owner_if_available", return_value=True):
        broker.broker_run_warm("fixture", admission_timeout=ATTACH_TEST_ADMISSION_BUDGET,
                               admission_callback=callback)
    assert local.run_warm.call_args.kwargs["admission_timeout"] == ATTACH_TEST_ADMISSION_BUDGET
    assert local.run_warm.call_args.kwargs["admission_callback"] is callback


def test_broker_remote_fan_reports_pool_admission_before_result():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    callback = Mock()
    version = codex_daemon_broker._PROTOCOL_VERSION
    frames = [{"version": version, "admission_supported": True}, {"version": version, "admitted": True},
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

def test_broker_legacy_owner_refuses_admission_without_sending_new_kwargs():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    version = codex_daemon_broker._PROTOCOL_VERSION
    with patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame", return_value=None) as send, \
            patch.object(codex_daemon_broker, "_receive_frame",
                         return_value={"version": version, "protocol_error": True}):
        result = broker._call_owner({"admission_timeout": ATTACH_TEST_ADMISSION_BUDGET},
                                    admission_callback=Mock())
    assert "admission" in result["error"]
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
    assert frames == [{"version": version, "admission_supported": True, "admission_deadline_supported": True},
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
    with patch.object(codex_daemon_broker.time, "monotonic", side_effect=lambda: now[0]), \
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


def test_broker_client_sends_remaining_budget_to_legacy_admission_owner():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    now = [ATTACH_TEST_TIME]
    admission_deadline = ATTACH_TEST_TIME + ATTACH_TEST_ADMISSION_BUDGET
    def delayed_connect(*args):
        now[0] += ATTACH_TEST_START_BUDGET
    version = codex_daemon_broker._PROTOCOL_VERSION
    with patch.object(codex_daemon_broker.time, "monotonic", side_effect=lambda: now[0]), \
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
    assert request["kwargs"]["admission_timeout"] == admission_deadline - now[0]
    assert "admission_deadline" not in request["kwargs"]


def test_broker_client_sends_absolute_deadline_to_supporting_owner():
    broker = codex_daemon_broker._CodexDaemonBroker(
        Mock(CALL_TIMEOUT_S=ATTACH_TEST_START_BUDGET, STARTUP_TIMEOUT_S=ATTACH_TEST_START_BUDGET))
    deadline = ATTACH_TEST_TIME + ATTACH_TEST_ADMISSION_BUDGET
    version = codex_daemon_broker._PROTOCOL_VERSION
    with patch.object(codex_daemon_broker.time, "monotonic", return_value=ATTACH_TEST_TIME), \
            patch.object(codex_daemon_broker.socket, "socket", return_value=Mock()), \
            patch.object(codex_daemon_broker, "_connect_broker_with_missing_cache"), \
            patch.object(codex_daemon_broker, "_send_frame") as send, \
            patch.object(codex_daemon_broker, "_receive_frame",
                         side_effect=[{"version": version, "admission_supported": True,
                                       "admission_deadline_supported": True},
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
    with patch.object(codex_daemon_broker.time, "monotonic", side_effect=lambda: now[0]), \
            patch.object(broker, "_call_owner", side_effect=[None, {"text": "unexpected"}]) as call, \
            patch.object(broker, "_broker_owner_lock_available", return_value=True), \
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
            patch.object(codex_daemon_broker.time, "monotonic", side_effect=lambda: now[0]), \
            patch.object(codex_daemon_broker.config, "warn_once", side_effect=delayed_warning), \
            patch.object(codex_daemon_broker._execution_accessors, "resolve_run_cold_prompt") as cold:
        result = broker.broker_run_warm("fixture", admission_timeout=ATTACH_TEST_ADMISSION_BUDGET,
                                        admission_callback=callback)
    assert result.get("reason") == "dispatch_saturated"
    callback.assert_not_called()
    cold.assert_not_called()


if __name__ == "__main__":
    test_broker_held_lock_reports_attach_timeout_without_starting()
    test_broker_absent_owner_has_independent_start_budget()
    test_broker_local_fan_passes_admission_signal_to_pool()
    test_broker_remote_fan_reports_pool_admission_before_result()
    test_broker_server_emits_pool_admission_before_result()
    test_broker_legacy_owner_refuses_admission_without_sending_new_kwargs()
    test_broker_server_accepts_admission_handshake_before_request()
    test_broker_client_refuses_expired_deadline_after_connection()
    test_broker_client_preserves_handler_saturation_during_handshake()
    test_broker_client_reads_refusal_when_handshake_write_breaks()
    test_broker_client_sends_remaining_budget_to_legacy_admission_owner()
    test_broker_client_sends_absolute_deadline_to_supporting_owner()
    test_broker_startup_expiry_refuses_before_reattach()
    test_broker_nested_divert_rechecks_after_warning()
