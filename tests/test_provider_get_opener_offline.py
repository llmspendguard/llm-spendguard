"""Exercise provider GET redirects and HTTPS proxy tunnels without network I/O."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-provider-opener-")

import socket
import ssl
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from _private_module_time import private_module_time
from _runner_budget_calibration import effective_runner_budget_scale
from spendguard.analyze.reconciliation import reconcile_anthropic
from spendguard.store.configuration import config_store


PROVIDER_OPENER_HANG_GUARD_S = 30
PROVIDER_OPENER_TEST_PORT = 8080
PROVIDER_OPENER_HEADER_END = b"\r\n\r\n"
PROVIDER_OPENER_ENDPOINT = reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT


class ProviderOpenerSocketPairEndpoint:
    """Adapt a local socket pair to the TCP socket options used by http.client."""

    def __init__(self, connection, timeout_observations=None):
        self.connection = connection
        self.timeout_observations = timeout_observations

    def __getattr__(self, name):
        return getattr(self.connection, name)

    @property
    def _io_refs(self):
        return self.connection._io_refs

    @_io_refs.setter
    def _io_refs(self, value):
        self.connection._io_refs = value

    def setsockopt(self, level, option, value):
        if (level, option) != (socket.IPPROTO_TCP, socket.TCP_NODELAY):
            self.connection.setsockopt(level, option, value)

    def settimeout(self, value):
        if self.timeout_observations is not None:
            self.timeout_observations.append(value)
        return self.connection.settimeout(value)


def provider_opener_read_headers(connection):
    data = b""
    while PROVIDER_OPENER_HEADER_END not in data:
        chunk = connection.recv(1)
        if not chunk:
            raise AssertionError("connection closed before headers")
        data += chunk
    return data


def test_provider_opener_redirect_remains_deadline_bound():
    """A redirect completes after the first response is explicitly released."""
    endpoint = urllib.parse.urlsplit(PROVIDER_OPENER_ENDPOINT)._replace(scheme="http").geturl()
    requests = []
    threads = []
    first_request_seen = threading.Event()
    release_redirect = threading.Event()
    guard = PROVIDER_OPENER_HANG_GUARD_S * effective_runner_budget_scale()
    clock = {"now": 0.0}
    redirect_deadlines = []
    redirect_remaining = []

    def connect_redirect_socket(address, timeout, source_address, **kwargs):
        redirect_deadlines.append(kwargs["deadline"])
        redirect_remaining.append(config_store.provider_get_remaining_timeout(
            kwargs["deadline"], kwargs["per_operation"]))
        client, server = socket.socketpair()
        server.settimeout(guard)
        index = len(threads)

        def serve_redirect_socket():
            with server:
                requests.append(provider_opener_read_headers(server))
                if index == 0:
                    first_request_seen.set()
                    assert release_redirect.wait(guard), "redirect response was not released"
                    server.sendall(b"HTTP/1.1 302 Found\r\nLocation: " + endpoint.encode() +
                                   b"\r\nContent-Length: 0\r\n\r\n")
                else:
                    server.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

        thread = threading.Thread(target=serve_redirect_socket, daemon=True)
        threads.append(thread)
        thread.start()
        return ProviderOpenerSocketPairEndpoint(client)

    try:
        with patch.object(config_store, "provider_get_connect", side_effect=connect_redirect_socket), \
             patch.object(config_store, "time", private_module_time(
                 config_store, monotonic=lambda: clock["now"])), \
             patch("urllib.request.getproxies", return_value={}), \
             ThreadPoolExecutor(max_workers=1) as pool:
            try:
                response = pool.submit(config_store.api_get_text, endpoint, {}, guard)
                assert first_request_seen.wait(guard), "redirect request never reached the socket"
                assert not response.done(), "provider GET finished before the redirect response"
                clock["now"] += redirect_remaining[0] / 2
                release_redirect.set()
                try:
                    assert response.result(timeout=guard) == "{}"
                except TimeoutError as error:
                    if response.done():
                        raise
                    raise AssertionError("provider GET did not finish after redirect release") from error
            finally:
                release_redirect.set()
    finally:
        release_redirect.set()
    for thread in threads:
        thread.join(guard)
        assert not thread.is_alive(), "redirect socket thread did not finish"
    assert len(requests) == 2
    assert redirect_deadlines == [redirect_deadlines[0]] * 2, "redirect reset the request deadline"
    assert redirect_remaining[1] < redirect_remaining[0], "redirect ignored consumed budget"


def test_provider_opener_https_proxy_tunnel():
    """A proxy CONNECT precedes the tunneled GET and final response."""
    parsed = urllib.parse.urlsplit(PROVIDER_OPENER_ENDPOINT)
    proxy = f"http://{parsed.hostname}:{PROVIDER_OPENER_TEST_PORT}"
    requests = []
    threads = []
    connections = []
    connect_seen = threading.Event()
    release_tunnel = threading.Event()
    guard = PROVIDER_OPENER_HANG_GUARD_S * effective_runner_budget_scale()
    clock = {"now": 0.0}
    socket_timeouts = []
    tunnel_timeouts = []

    class ProviderOpenerTestTLSContext:
        verify_mode = ssl.CERT_REQUIRED
        check_hostname = True

        def wrap_socket(self, sock, *, server_hostname):
            assert server_hostname == parsed.hostname
            tunnel_timeouts.append(sock.gettimeout())
            return sock

    def connect_proxy_socket(address, timeout, source_address, **kwargs):
        connections.append(address)
        client, server = socket.socketpair()
        server.settimeout(guard)

        def serve_proxy_socket():
            with server:
                requests.append(provider_opener_read_headers(server))
                connect_seen.set()
                assert release_tunnel.wait(guard), "proxy CONNECT response was not released"
                server.sendall(b"HTTP/1.0 200 Connection established\r\n\r\n")
                requests.append(provider_opener_read_headers(server))
                server.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

        thread = threading.Thread(target=serve_proxy_socket, daemon=True)
        threads.append(thread)
        thread.start()
        return ProviderOpenerSocketPairEndpoint(client, socket_timeouts)

    try:
        with patch.object(config_store, "provider_get_connect", side_effect=connect_proxy_socket), \
             patch.object(config_store, "time", private_module_time(
                 config_store, monotonic=lambda: clock["now"])), \
             patch.object(config_store, "ssl_context", return_value=ProviderOpenerTestTLSContext()), \
             patch("urllib.request.getproxies", return_value={"https": proxy}), \
             patch("urllib.request.proxy_bypass", return_value=False), \
             ThreadPoolExecutor(max_workers=1) as pool:
            try:
                response = pool.submit(config_store.api_get_text, PROVIDER_OPENER_ENDPOINT, {}, guard)
                assert connect_seen.wait(guard), "proxy never received CONNECT"
                assert not response.done(), "provider GET finished before the proxy tunnel opened"
                assert socket_timeouts, "proxy did not set a CONNECT socket timeout"
                clock["now"] += guard / (config_store.PROVIDER_GET_MAX_ATTEMPTS * 2)
                release_tunnel.set()
                try:
                    assert response.result(timeout=guard) == "{}"
                except TimeoutError as error:
                    if response.done():
                        raise
                    raise AssertionError("provider GET did not finish after proxy CONNECT release") from error
            finally:
                release_tunnel.set()
    finally:
        release_tunnel.set()
    for thread in threads:
        thread.join(guard)
        assert not thread.is_alive(), "proxy socket thread did not finish"
    assert connections == [(parsed.hostname, PROVIDER_OPENER_TEST_PORT)]
    assert requests[0].startswith(b"CONNECT ")
    assert requests[1].startswith(b"GET ")
    assert tunnel_timeouts and tunnel_timeouts[0] < socket_timeouts[0], \
        "proxy tunnel reset the original request deadline"


if __name__ == "__main__":
    test_provider_opener_redirect_remains_deadline_bound()
    test_provider_opener_https_proxy_tunnel()
