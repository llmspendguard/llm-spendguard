"""Exercise provider GET redirects and HTTPS proxy tunnels without network I/O."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-provider-opener-")

import socket
import ssl
import threading
import urllib.parse
from unittest.mock import patch

from spendguard.analyze.reconciliation import reconcile_anthropic
from spendguard.store.configuration import config_store


PROVIDER_OPENER_TEST_TIMEOUT_S = 5
PROVIDER_OPENER_TEST_PORT = 8080
PROVIDER_OPENER_HEADER_END = b"\r\n\r\n"
PROVIDER_OPENER_ENDPOINT = reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT


class ProviderOpenerSocketPairEndpoint:
    """Adapt a local socket pair to the TCP socket options used by http.client."""

    def __init__(self, connection):
        self.connection = connection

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


def provider_opener_read_headers(connection):
    data = b""
    while PROVIDER_OPENER_HEADER_END not in data:
        chunk = connection.recv(1)
        if not chunk:
            raise AssertionError("connection closed before headers")
        data += chunk
    return data


def test_provider_opener_redirect_remains_deadline_bound():
    endpoint = urllib.parse.urlsplit(PROVIDER_OPENER_ENDPOINT)._replace(scheme="http").geturl()
    requests = []
    threads = []

    def connect_redirect_socket(address, timeout, source_address, **kwargs):
        client, server = socket.socketpair()
        server.settimeout(PROVIDER_OPENER_TEST_TIMEOUT_S)
        index = len(threads)

        def serve_redirect_socket():
            with server:
                requests.append(provider_opener_read_headers(server))
                if index == 0:
                    server.sendall(b"HTTP/1.1 302 Found\r\nLocation: " + endpoint.encode() +
                                   b"\r\nContent-Length: 0\r\n\r\n")
                else:
                    server.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

        thread = threading.Thread(target=serve_redirect_socket, daemon=True)
        threads.append(thread)
        thread.start()
        return ProviderOpenerSocketPairEndpoint(client)

    with patch.object(config_store, "provider_get_connect", side_effect=connect_redirect_socket), \
         patch("urllib.request.getproxies", return_value={}):
        assert config_store.api_get_text(endpoint, {}, PROVIDER_OPENER_TEST_TIMEOUT_S) == "{}"
    for thread in threads:
        thread.join(PROVIDER_OPENER_TEST_TIMEOUT_S)
        assert not thread.is_alive()
    assert len(requests) == 2


def test_provider_opener_https_proxy_tunnel():
    parsed = urllib.parse.urlsplit(PROVIDER_OPENER_ENDPOINT)
    proxy = f"http://{parsed.hostname}:{PROVIDER_OPENER_TEST_PORT}"
    requests = []
    threads = []
    connections = []

    class ProviderOpenerTestTLSContext:
        verify_mode = ssl.CERT_REQUIRED
        check_hostname = True

        def wrap_socket(self, sock, *, server_hostname):
            assert server_hostname == parsed.hostname
            return sock

    def connect_proxy_socket(address, timeout, source_address, **kwargs):
        connections.append(address)
        client, server = socket.socketpair()
        server.settimeout(PROVIDER_OPENER_TEST_TIMEOUT_S)

        def serve_proxy_socket():
            with server:
                requests.append(provider_opener_read_headers(server))
                server.sendall(b"HTTP/1.0 200 Connection established\r\n\r\n")
                requests.append(provider_opener_read_headers(server))
                server.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

        thread = threading.Thread(target=serve_proxy_socket, daemon=True)
        threads.append(thread)
        thread.start()
        return ProviderOpenerSocketPairEndpoint(client)

    with patch.object(config_store, "provider_get_connect", side_effect=connect_proxy_socket), \
         patch.object(config_store, "ssl_context", return_value=ProviderOpenerTestTLSContext()), \
         patch("urllib.request.getproxies", return_value={"https": proxy}), \
         patch("urllib.request.proxy_bypass", return_value=False):
        assert config_store.api_get_text(PROVIDER_OPENER_ENDPOINT, {}, PROVIDER_OPENER_TEST_TIMEOUT_S) == "{}"
    for thread in threads:
        thread.join(PROVIDER_OPENER_TEST_TIMEOUT_S)
        assert not thread.is_alive()
    assert connections == [(parsed.hostname, PROVIDER_OPENER_TEST_PORT)]
    assert requests[0].startswith(b"CONNECT ")
    assert requests[1].startswith(b"GET ")


if __name__ == "__main__":
    test_provider_opener_redirect_remains_deadline_bound()
    test_provider_opener_https_proxy_tunnel()
