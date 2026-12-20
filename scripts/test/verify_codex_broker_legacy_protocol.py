"""Exercise the current client against a broker extracted from a historical git archive.

Pass the extracted broker module path as the only argument. Run under the same
isolated environment as the test suite; no network, daemon or real Codex call.
"""
import contextlib
import importlib.util
import socket
import sys
import threading
from unittest.mock import Mock, patch

from spendguard.manage.token_operations import codex_daemon_broker as current_broker
from spendguard.manage.token_operations import execution_journal

_LEGACY_CALL_TIMEOUT = 10
_LEGACY_ADMISSION_TIMEOUT = 5


def verify_archived_codex_broker_protocol(archived_path):
    spec = importlib.util.spec_from_file_location(
        "spendguard.manage.token_operations.archived_codex_broker", archived_path)
    archived_broker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(archived_broker)
    local = Mock(CALL_TIMEOUT_S=_LEGACY_CALL_TIMEOUT, STARTUP_TIMEOUT_S=_LEGACY_CALL_TIMEOUT)
    local.run_warm.return_value = {"text": "served"}
    owner = archived_broker._CodexDaemonBroker(local)
    requests = []
    receive = archived_broker._receive_frame

    def record_archived_broker_request(*args, **kwargs):
        request = receive(*args, **kwargs)
        requests.append(request)
        return request

    for admission in (False, True):
        server, client = socket.socketpair()
        owner._handler_slots.acquire()
        with patch.object(archived_broker, "_receive_frame", side_effect=record_archived_broker_request), \
             patch.object(archived_broker, "_broker_request_ledger_lifetime", return_value=contextlib.nullcontext()), \
             patch.object(execution_journal, "durable_execution_scope", return_value=contextlib.nullcontext()), \
             patch.object(current_broker.socket, "socket", return_value=client), \
             patch.object(current_broker, "_connect_broker_with_missing_cache"):
            worker = threading.Thread(target=owner._serve_one, args=(server,))
            worker.start()
            try:
                kwargs = {"admission_timeout": _LEGACY_ADMISSION_TIMEOUT} if admission else {"prompt": "fixture"}
                result = current_broker._CodexDaemonBroker(local)._call_owner(kwargs, admission_callback=Mock())
            finally:
                worker.join(timeout=_LEGACY_CALL_TIMEOUT)
            assert not worker.is_alive(), "archived broker worker did not stop"
        if admission:
            assert "admission" in result["error"]
            assert requests[-1] == {"version": archived_broker._PROTOCOL_VERSION,
                                    "method": current_broker._ADMISSION_HANDSHAKE_METHOD, "kwargs": {}}
        else:
            assert result == {"text": "served"}
            assert requests[-1] == {"version": archived_broker._PROTOCOL_VERSION, "method": "run_warm",
                                    "kwargs": {"prompt": "fixture"}}
    local.run_warm.assert_called_once_with(prompt="fixture")
    print("Archived broker accepts legacy traffic; admission request refused before extended kwargs or execution.")


if __name__ == "__main__":
    verify_archived_codex_broker_protocol(sys.argv[1])
