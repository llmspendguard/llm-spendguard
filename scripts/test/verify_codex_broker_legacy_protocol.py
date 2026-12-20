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
        pairs = [socket.socketpair() for _ in range(2)]
        servers = {id(client): server for server, client in pairs}
        clients = iter(client for _, client in pairs)
        workers = []
        committed = []

        def attach_archived_broker(connection, _path, servers=servers, workers=workers):
            owner._handler_slots.acquire()
            worker = threading.Thread(target=owner._serve_one, args=(servers.pop(id(connection)),))
            worker.start()
            workers.append(worker)

        def commit_archived_broker_handoff(committed=committed):
            committed.append(True)
            return True

        def run_archived_broker_provider(admission=admission, committed=committed, **kwargs):
            assert not admission or committed, "legacy provider ran before handoff admission"
            assert "admission_timeout" not in kwargs and "admission_deadline" not in kwargs
            return {"text": "served"}

        local.run_warm.side_effect = run_archived_broker_provider
        with patch.object(archived_broker, "_receive_frame", side_effect=record_archived_broker_request), \
             patch.object(archived_broker, "_broker_request_ledger_lifetime", return_value=contextlib.nullcontext()), \
             patch.object(execution_journal, "durable_execution_scope", return_value=contextlib.nullcontext()), \
             patch.object(current_broker.socket, "socket", side_effect=lambda *args, clients=clients: next(clients)), \
             patch.object(current_broker, "_connect_broker_with_missing_cache", side_effect=attach_archived_broker):
            try:
                kwargs = {"admission_timeout": _LEGACY_ADMISSION_TIMEOUT} if admission else {"prompt": "fixture"}
                result = current_broker._CodexDaemonBroker(local)._call_owner(
                    kwargs, admission_callback=commit_archived_broker_handoff)
            finally:
                for worker in workers:
                    worker.join(timeout=_LEGACY_CALL_TIMEOUT)
                    assert not worker.is_alive(), "archived broker worker did not stop"
                for server in servers.values():
                    server.close()
                for _, client in pairs:
                    client.close()
        assert result == {"text": "served"}, result
        assert bool(committed) is admission
        assert requests[-1]["method"] == "run_warm"
        assert "admission_timeout" not in requests[-1]["kwargs"]
        assert "admission_deadline" not in requests[-1]["kwargs"]
    assert local.run_warm.call_count == 2
    print("Archived broker handoff commits before dispatch, without an admission budget.")


if __name__ == "__main__":
    verify_archived_codex_broker_protocol(sys.argv[1])
