"""Local transport regressions for the Z.ai whole-call deadline."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-zai-whole-call-deadline-")

import json
import socket
import socketserver
import threading
import time
from contextlib import contextmanager
from unittest.mock import patch
from _private_module_time import private_module_time
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.generate.execution import adapters, zai_exec
from spendguard.manage.admission import LaneRetryableRefusal

DEADLINE = 0.4
ADAPTER_DEADLINE = 3.0
STREAM_DEADLINE = 2.0
TRICKLE_INTERVAL = 0.08
LOCAL_ADDRESS = "127.0.0.1"
TEST_KEY = "local-only"
TEST_MODEL = "zai:local-model"
RESPONSE = json.dumps({"content": [{"type": "text", "text": "ok"}],
                       "usage": {"input_tokens": 1, "output_tokens": 2}}).encode()


class ZaiDeadlineServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class ZaiDeadlineHandler(socketserver.BaseRequestHandler):
    def handle(self):
        server = self.server
        self.request.settimeout(scaled_test_hang_guard_seconds())
        try:
            if server.mode == "tls":
                if self.request.recv(4096):
                    server.received.set()
                server.holding.set()
                server.release.wait()
                server.holding.clear()
                while self.request.recv(4096):
                    pass
                server.eof.set()
                return
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = self.request.recv(4096)
                if not chunk:
                    server.eof.set()
                    return
                data += chunk
            server.requests.append(data)
            server.received.set()
            header, body = data.split(b"\r\n\r\n", 1)
            length = next(int(line.split(b":", 1)[1]) for line in header.split(b"\r\n")
                          if line.lower().startswith(b"content-length:"))
            while len(body) < length:
                body += self.request.recv(4096)
            if server.mode == "trickle":
                self.request.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
                server.holding.set()
                try:
                    while not server.release.wait(TRICKLE_INTERVAL):
                        self.request.sendall(b"1\r\n \r\n")
                except OSError:
                    server.eof.set()
                    server.release.wait()
                finally:
                    server.holding.clear()
                return
            self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(RESPONSE)).encode() + b"\r\n\r\n")
            for byte in RESPONSE:
                self.request.sendall(bytes([byte]))
            while self.request.recv(4096):
                pass
            server.eof.set()
        except socket.timeout:
            return
        except OSError:
            server.eof.set()


@contextmanager
def zai_expiry_after_transport_entry(entered):
    """Let the worker reach the tested stage before expiring its whole-call budget."""
    real_join = threading.Thread.join
    clock_now = {"value": time.monotonic()}
    clock = private_module_time(zai_exec, monotonic=lambda: clock_now["value"])

    def join_zai_after_entry(thread, timeout=None):
        target_args = getattr(thread, "_args", ())
        if target_args and getattr(target_args[0], "__name__", None) == "execute_zai_http_attempt":
            assert entered.wait(scaled_test_hang_guard_seconds()), "transport stage was not reached"
            clock_now["value"] += timeout
            return real_join(thread, 0)
        return real_join(thread, timeout)

    with (patch.object(zai_exec, "time", clock),
          patch.object(threading.Thread, "join", new=join_zai_after_entry)):
        yield


@contextmanager
def zai_completion_before_expiry():
    """Keep the test clock fixed until the streaming worker has finished."""
    real_join = threading.Thread.join
    real_run = threading.Thread.run
    completed = threading.Event()
    frozen_at = time.monotonic()
    clock = private_module_time(zai_exec, monotonic=lambda: frozen_at)

    def run_zai_stream_to_completion(thread):
        target_args = getattr(thread, "_args", ())
        is_zai_worker = target_args and getattr(target_args[0], "__name__", None) == "execute_zai_http_attempt"
        try:
            return real_run(thread)
        finally:
            if is_zai_worker:
                completed.set()

    def join_zai_completed_stream(thread, timeout=None):
        target_args = getattr(thread, "_args", ())
        if target_args and getattr(target_args[0], "__name__", None) == "execute_zai_http_attempt":
            assert completed.wait(scaled_test_hang_guard_seconds()), "streaming worker did not complete"
            return real_join(thread, 0)
        return real_join(thread, timeout)

    with (patch.object(zai_exec, "time", clock),
          patch.object(threading.Thread, "run", new=run_zai_stream_to_completion),
          patch.object(threading.Thread, "join", new=join_zai_completed_stream)):
        yield


@contextmanager
def zai_deadline_server(mode):
    with ZaiDeadlineServer((LOCAL_ADDRESS, 0), ZaiDeadlineHandler) as server:
        server.mode = mode
        server.holding = threading.Event()
        server.release = threading.Event()
        server.received = threading.Event()
        server.requests = []
        server.eof = threading.Event()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.release.set()
            server.shutdown()
            thread.join(scaled_test_hang_guard_seconds())
            assert not thread.is_alive()


def invoke_zai_deadline_server(server, scheme="http", timeout=DEADLINE, reasoning=None):
    address = f"{scheme}://{LOCAL_ADDRESS}:{server.server_address[1]}"
    releases = []
    with (patch.object(zai_exec, "_base_url", return_value=address),
          patch.object(zai_exec, "_key", return_value=TEST_KEY),
          patch("spendguard.manage.token_operations.holding_explicit_lane", return_value=False),
          patch("spendguard.manage.token_operations.dispatch_holding", return_value=False),
          patch("spendguard.manage.token_operations.acquire_explicit_lane"),
          patch("spendguard.manage.token_operations.release_explicit_lane", side_effect=releases.append)):
        try:
            result = zai_exec.run_prompt("local prompt", model=TEST_MODEL, max_tokens=1, timeout=timeout, reasoning=reasoning)
        except LaneRetryableRefusal as refusal:
            result = refusal
    assert releases == ["zai-coding"]
    return result


def assert_zai_deadline_refusal(result):
    assert isinstance(result, LaneRetryableRefusal), result
    assert result.reason == "miss:deadline_expired"


def test_zai_trickling_body_obeys_whole_deadline():
    with zai_deadline_server("trickle") as server:
        with zai_expiry_after_transport_entry(server.holding):
            result = invoke_zai_deadline_server(server)
        assert_zai_deadline_refusal(result)
        assert server.received.is_set()
        assert server.holding.is_set() and not server.release.is_set()


def test_zai_deadline_does_not_retry_sent_thinking_request():
    with zai_deadline_server("trickle") as server:
        with (patch("spendguard.models.thinking_budget", return_value=1),
              patch("spendguard.manage.token_operations.shrink_connection_window") as shrink,
              zai_expiry_after_transport_entry(server.holding)):
            result = invoke_zai_deadline_server(server, reasoning="high")
            assert_zai_deadline_refusal(result)
            assert server.received.is_set()
            assert server.holding.is_set() and not server.release.is_set()
            assert len(server.requests) == 1
            shrink.assert_not_called()


def test_zai_adapter_deadline_refusal_reports_attempt():
    def run_zai_admitted_adapter(*args, **kwargs):
        return adapters._call_once(TEST_MODEL, "local prompt", max_tokens=1, timeout_s=ADAPTER_DEADLINE,
                                   intent="deadline-reporting", no_metered_fallback=True, _no_sub=True)

    with zai_deadline_server("trickle") as server:
        address = f"http://{LOCAL_ADDRESS}:{server.server_address[1]}"
        with (patch.object(zai_exec, "_base_url", return_value=address),
              patch.object(zai_exec, "_key", return_value=TEST_KEY),
              patch.object(adapters, "_call_guarded", side_effect=run_zai_admitted_adapter),
              patch.object(adapters, "_lane_for", return_value=("zai-coding", zai_exec)),
              patch.object(adapters, "_lane_cool") as cool,
              patch.object(adapters, "_adapter_provider_already_admitted", return_value=True),
              patch.object(adapters.config, "api_key", return_value=None),
              patch("spendguard.manage.token_operations.holding_explicit_lane", return_value=True),
              zai_expiry_after_transport_entry(server.holding)):
            try:
                adapters.call(TEST_MODEL, "local prompt", max_tokens=1, timeout_s=ADAPTER_DEADLINE,
                              intent="deadline-reporting", no_metered_fallback=True,
                              base_fallback=False, _route=False)
            except LaneRetryableRefusal as refusal:
                assert refusal.reason == "miss:deadline_expired"
                assert server.holding.is_set() and not server.release.is_set()
                assert server.received.is_set()
                assert refusal.applied_deadline_s == ADAPTER_DEADLINE
                assert refusal.deadline_basis == "caller_timeout"
                assert len(refusal.deadline_attempts) == 1
                assert refusal.deadline_attempts[0]["lane"] == "zai-coding"
                cool.assert_not_called()
            else:
                raise AssertionError("expected deadline refusal")


def test_zai_delayed_connect_obeys_whole_deadline():
    original = socket.socket.connect
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def delayed_zai_connect(sock, address):
        entered.set()
        release.wait()
        try:
            return original(sock, address)
        finally:
            finished.set()

    with zai_deadline_server("normal") as server:
        with (patch.object(socket.socket, "connect", new=delayed_zai_connect),
              zai_expiry_after_transport_entry(entered)):
            try:
                result = invoke_zai_deadline_server(server)
                assert_zai_deadline_refusal(result)
                assert entered.is_set() and not release.is_set()
            finally:
                release.set()
            assert finished.wait(scaled_test_hang_guard_seconds())
            assert not server.received.is_set()


def test_zai_stalled_tls_obeys_whole_deadline():
    with zai_deadline_server("tls") as server:
        with zai_expiry_after_transport_entry(server.holding):
            result = invoke_zai_deadline_server(server, scheme="https")
        assert_zai_deadline_refusal(result)
        assert server.received.is_set() and server.holding.is_set() and not server.release.is_set()
        server.release.set()
        assert server.eof.wait(scaled_test_hang_guard_seconds())


def test_zai_lookup_expiry_never_sends():
    original = socket.getaddrinfo
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocked_zai_lookup(*args, **kwargs):
        entered.set()
        release.wait()
        try:
            return original(*args, **kwargs)
        finally:
            finished.set()

    with zai_deadline_server("normal") as server:
        with (patch("socket.getaddrinfo", side_effect=blocked_zai_lookup),
              zai_expiry_after_transport_entry(entered)):
            try:
                result = invoke_zai_deadline_server(server)
                assert entered.is_set() and not release.is_set()
                assert_zai_deadline_refusal(result)
            finally:
                release.set()
            assert finished.wait(scaled_test_hang_guard_seconds())
            assert not server.received.is_set()


def test_zai_steady_stream_finishes_within_deadline():
    with zai_deadline_server("normal") as server:
        with zai_completion_before_expiry():
            result = invoke_zai_deadline_server(server, timeout=STREAM_DEADLINE)
        assert result["error"] is None, result
        assert result["text"] == "ok"
        assert result["in_tok"] == 1 and result["out_tok"] == 2
        assert server.eof.wait(scaled_test_hang_guard_seconds())


if __name__ == "__main__":
    for test in (test_zai_trickling_body_obeys_whole_deadline,
                 test_zai_deadline_does_not_retry_sent_thinking_request,
                 test_zai_adapter_deadline_refusal_reports_attempt,
                 test_zai_delayed_connect_obeys_whole_deadline,
                 test_zai_stalled_tls_obeys_whole_deadline,
                 test_zai_lookup_expiry_never_sends,
                 test_zai_steady_stream_finishes_within_deadline):
        test()
