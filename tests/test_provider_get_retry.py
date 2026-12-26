"""Offline regressions for bounded provider GET transport retries."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-provider-get-retry-")

import io
import socket
import ssl
import urllib.error
from unittest.mock import Mock, patch

from _private_module_time import only_on_this_thread, run_on_unrelated_thread

from spendguard.store.configuration import config_store
from spendguard.analyze.reconciliation import reconcile_anthropic, reconcile_openai


# config_store imports `time` inside its functions, so only the calling thread gets the stand-ins.
def provider_test_sleep(sleep):
    return patch("time.sleep", only_on_this_thread("sleep", sleep))


def provider_test_monotonic(monotonic):
    return patch("time.monotonic", only_on_this_thread("monotonic", monotonic))


class ProviderRetryResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def test_provider_retry_timeout_then_success():
    attempts = [TimeoutError(), ProviderRetryResponse(b'{}')]
    with patch.object(config_store, 'provider_get_open', side_effect=attempts) as request, provider_test_sleep(Mock()):
        assert config_store.api_get(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, {}) == {}
    assert request.call_count == 2


def test_provider_retry_ssl_eof_then_success():
    attempts = [ssl.SSLEOFError(), ProviderRetryResponse(b'{"data": [], "has_more": false}')]
    with patch.object(config_store, 'provider_get_open', side_effect=attempts) as request, provider_test_sleep(Mock()):
        assert reconcile_anthropic.list_batches('') == []
    assert request.call_count == 2


def test_provider_retry_persistent_failure():
    with patch.object(config_store, 'provider_get_open', side_effect=TimeoutError()) as request, provider_test_sleep(Mock()):
        try:
            reconcile_openai.fetch_batches('')
        except reconcile_openai.BatchFetchError as exc:
            assert 'OpenAI' in str(exc)
        else:
            raise AssertionError('persistent transport failure was hidden')
    assert request.call_count == config_store.PROVIDER_GET_MAX_ATTEMPTS


def test_provider_retry_unauthorized_once():
    error = urllib.error.HTTPError(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, 401, 'Unauthorized', {}, io.BytesIO())
    with patch.object(config_store, 'provider_get_open', side_effect=error) as request, provider_test_sleep(Mock()):
        try:
            config_store.api_get_text(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, {})
        except urllib.error.HTTPError:
            pass
        else:
            raise AssertionError('HTTP error was hidden')
    assert request.call_count == 1


def test_provider_retry_body_deadline():
    class Clock:
        now = 0.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    class BlockingSocket:
        timeout = None

        def settimeout(self, timeout):
            self.timeout = timeout

    class StalledResponse(ProviderRetryResponse):
        def __init__(self):
            super().__init__()
            self.sock = BlockingSocket()
            self.fp = type('FakeBufferedFile', (), {'raw': type('FakeRawFile', (), {'_sock': self.sock})()})()

        def read1(self, size):
            clock.now += self.sock.timeout
            raise TimeoutError('stalled body')

    clock = Clock()
    deadline = 9.0
    with patch.object(config_store, 'provider_get_open', side_effect=lambda *a, **kw: StalledResponse()) as request, \
         provider_test_monotonic(clock.monotonic), provider_test_sleep(clock.sleep), \
         patch('random.uniform', return_value=0):
        try:
            config_store.api_get_text(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, {}, timeout=deadline)
        except TimeoutError:
            pass
        else:
            raise AssertionError('stalled body was hidden')
    assert clock.now <= deadline
    assert request.call_count == config_store.PROVIDER_GET_MAX_ATTEMPTS


def test_provider_retry_honors_retry_after():
    delay = 4
    retry_wait = Mock()
    error = urllib.error.HTTPError(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, 429, 'rate limited',
                                   {'Retry-After': str(delay)}, io.BytesIO())
    replies = iter([error, ProviderRetryResponse(b'{}')])

    def reply_on_loaded_host(*_args, **_kwargs):
        run_on_unrelated_thread('sleep', 0)
        reply = next(replies)
        if reply is error:
            raise error
        return reply

    with patch.object(config_store, 'provider_get_open', side_effect=reply_on_loaded_host), \
         provider_test_sleep(retry_wait), \
         patch('random.uniform', return_value=0):
        assert config_store.api_get(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, {}) == {}
    retry_wait.assert_called_once_with(delay)


def test_provider_retry_honors_retry_after_date():
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    delay = 10
    retry_wait = Mock()
    retry_date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=delay), usegmt=True)
    error = urllib.error.HTTPError(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, 429, 'rate limited',
                                   {'Retry-After': retry_date}, io.BytesIO())
    with patch.object(config_store, 'provider_get_open', side_effect=[error, ProviderRetryResponse(b'{}')]), \
         provider_test_sleep(retry_wait), \
         patch('random.uniform', return_value=0):
        assert config_store.api_get(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, {}) == {}
    assert 0 < retry_wait.call_args.args[0] <= delay


def test_provider_retry_non_transport_url_error_once():
    error = urllib.error.URLError(ValueError('invalid configuration'))
    with patch.object(config_store, 'provider_get_open', side_effect=error) as request, provider_test_sleep(Mock()):
        try:
            config_store.api_get_text(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, {})
        except urllib.error.URLError:
            pass
        else:
            raise AssertionError('non-transport failure was hidden')
    assert request.call_count == 1


PROVIDER_DEADLINE_TEST_SECONDS = 0.4
PROVIDER_TEST_SOCKET_ADDRESS = ('127.0.0.1', 1)
PROVIDER_RESOLUTION_DELAY_FRACTION = 0.9


class ProviderDeadlineFakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_provider_retry_resolver_deadline():
    clock = ProviderDeadlineFakeClock()
    waits = []

    class PendingResolution:
        def wait(self, timeout):
            waits.append(timeout)
            clock.advance(timeout)
            return False

    host = 'offline-resolver.invalid'
    pending = {host: {'done': PendingResolution()}}
    with patch.object(config_store, '_PROVIDER_RESOLUTIONS', pending), \
         provider_test_monotonic(clock.monotonic), provider_test_sleep(clock.advance), \
         patch('random.uniform', return_value=0):
        try:
            config_store.provider_get_resolve_host(host, PROVIDER_DEADLINE_TEST_SECONDS,
                                                   PROVIDER_DEADLINE_TEST_SECONDS)
        except TimeoutError:
            pass
        else:
            raise AssertionError('resolver stall was hidden')
    assert waits == [PROVIDER_DEADLINE_TEST_SECONDS]
    assert clock.now == PROVIDER_DEADLINE_TEST_SECONDS


def test_provider_retry_connect_deadline():
    clock = ProviderDeadlineFakeClock()
    connections = []

    def delayed_resolution(host, deadline, per_operation):
        clock.advance(per_operation * PROVIDER_RESOLUTION_DELAY_FRACTION)
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, '', PROVIDER_TEST_SOCKET_ADDRESS)]

    class DeadlineTestSocket:
        def __init__(self, *args):
            self.timeout = None

        def settimeout(self, timeout):
            self.timeout = timeout

        def connect(self, address):
            connections.append((address, self.timeout))
            clock.advance(self.timeout)
            raise socket.timeout('offline connect')

        def close(self):
            pass

    with patch.object(config_store, 'provider_get_resolve_host', side_effect=delayed_resolution), \
         provider_test_monotonic(clock.monotonic), provider_test_sleep(clock.advance), \
         patch('socket.socket', DeadlineTestSocket), \
         patch('urllib.request.getproxies', return_value={}), \
         patch('random.uniform', return_value=0):
        try:
            config_store.api_get_text(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, {},
                                      timeout=PROVIDER_DEADLINE_TEST_SECONDS)
        except (TimeoutError, urllib.error.URLError) as error:
            reason = error.reason if isinstance(error, urllib.error.URLError) else error
            assert isinstance(reason, TimeoutError)
        else:
            raise AssertionError('connect stall was hidden')
    assert connections
    assert clock.now <= PROVIDER_DEADLINE_TEST_SECONDS
    assert all(timeout < PROVIDER_DEADLINE_TEST_SECONDS / config_store.PROVIDER_GET_MAX_ATTEMPTS
               for _, timeout in connections)


if __name__ == '__main__':
    test_provider_retry_timeout_then_success()
    test_provider_retry_ssl_eof_then_success()
    test_provider_retry_persistent_failure()
    test_provider_retry_unauthorized_once()
    test_provider_retry_body_deadline()
    test_provider_retry_honors_retry_after()
    test_provider_retry_honors_retry_after_date()
    test_provider_retry_non_transport_url_error_once()
    test_provider_retry_resolver_deadline()
    test_provider_retry_connect_deadline()
