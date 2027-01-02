"""Threaded HTTP source replacement drains active handlers before admission closes."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-http-stale-drain-")

import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from spendguard.interface.mcp_server import DrainableThreadedHTTPServer, serve_http_until_interrupted
from spendguard.platform import release


TEST_WAIT_S = 10.0
TEST_TARGET_IDENTITY = "target-source"
TEST_LOCAL_ADDRESS = ("127.0.0.1", 0)


class FakeThreadedHTTPBase:
    def __init__(self):
        self.threads = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.handled = 0

    def process_request(self, request, client_address):
        thread = threading.Thread(target=self.process_request_thread, args=(request, client_address))
        self.threads.append(thread)
        thread.start()

    def process_request_thread(self, request, _client_address):
        self.handled += 1
        self.entered.set()
        assert self.release.wait(TEST_WAIT_S)
        request.completed.set()

    def shutdown_request(self, request):
        request.closed.set()


class FakeHTTPConnection:
    def __init__(self):
        self.completed = threading.Event()
        self.closed = threading.Event()
        self.response = b""

    def sendall(self, data):
        self.response += data


def test_threaded_http_exits_only_after_requests_finish():
    class Server(DrainableThreadedHTTPServer, FakeThreadedHTTPBase):
        pass

    server = Server()
    first = FakeHTTPConnection()
    second = FakeHTTPConnection()
    refused = FakeHTTPConnection()
    decision = {"should_respawn": True, "target_identity": TEST_TARGET_IDENTITY}
    try:
        server.process_request(first, None)
        assert server.entered.wait(TEST_WAIT_S)
        with patch.object(release, "current_respawn_decision", return_value=decision):
            assert release.exit_if_stale(can_exit=server.close_if_idle) is False
            server.process_request(second, None)
            server.release.set()
            for thread in server.threads:
                thread.join(TEST_WAIT_S)
                assert not thread.is_alive()
            assert first.completed.is_set() and second.completed.is_set()
            assert server.handled == 2
            try:
                release.exit_if_stale(can_exit=server.close_if_idle)
            except SystemExit as exc:
                assert exc.code == 0
            else:
                raise AssertionError("idle stale server did not exit")
        server.process_request(refused, None)
        assert refused.closed.is_set()
        assert b"503" in refused.response
        assert server.handled == 2
    finally:
        server.release.set()
        for thread in server.threads:
            thread.join(TEST_WAIT_S)


class InterruptedWhileDestroyed:
    """Receive Ctrl-C inside a destructor, where Python discards the exception."""

    def __del__(self):
        signal.raise_signal(signal.SIGINT)


def test_interrupt_lost_in_a_destructor_still_stops_the_server():
    class Server(DrainableThreadedHTTPServer, ThreadingHTTPServer):
        ticks = 0

        def service_actions(self):
            self.ticks += 1
            if self.ticks == 1:
                InterruptedWhileDestroyed()
            assert self.ticks == 1, "the server went on after the interrupt"

    discarded = []
    previous_handler = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with patch("sys.unraisablehook", lambda lost: discarded.append(lost.exc_type)), \
             Server(TEST_LOCAL_ADDRESS, BaseHTTPRequestHandler) as server:
            try:
                serve_http_until_interrupted(server, poll_interval=0)
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError("the server ended without reporting the interrupt")
        assert discarded == [KeyboardInterrupt], discarded
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGINT, previous_handler)


if __name__ == "__main__":
    test_threaded_http_exits_only_after_requests_finish()
    test_interrupt_lost_in_a_destructor_still_stops_the_server()
