"""Offline regressions for bounded provider GET transport retries."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-provider-get-retry-")

import io
import ssl
import urllib.error
from unittest.mock import patch

from spendguard.store.configuration import config_store
from spendguard.analyze.reconciliation import reconcile_anthropic, reconcile_openai


class ProviderRetryResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def test_provider_retry_timeout_then_success():
    attempts = [TimeoutError(), ProviderRetryResponse(b'{}')]
    with patch('urllib.request.urlopen', side_effect=attempts) as request, patch('time.sleep'):
        assert config_store.api_get(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, {}) == {}
    assert request.call_count == 2


def test_provider_retry_ssl_eof_then_success():
    attempts = [ssl.SSLEOFError(), ProviderRetryResponse(b'{"data": [], "has_more": false}')]
    with patch('urllib.request.urlopen', side_effect=attempts) as request, patch('time.sleep'):
        assert reconcile_anthropic.list_batches('') == []
    assert request.call_count == 2


def test_provider_retry_persistent_failure():
    with patch('urllib.request.urlopen', side_effect=TimeoutError()) as request, patch('time.sleep'):
        try:
            reconcile_openai.fetch_batches('')
        except reconcile_openai.BatchFetchError as exc:
            assert 'OpenAI' in str(exc)
        else:
            raise AssertionError('persistent transport failure was hidden')
    assert request.call_count == config_store.PROVIDER_GET_MAX_ATTEMPTS


def test_provider_retry_unauthorized_once():
    error = urllib.error.HTTPError(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, 401, 'Unauthorized', {}, io.BytesIO())
    with patch('urllib.request.urlopen', side_effect=error) as request, patch('time.sleep'):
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
    with patch('urllib.request.urlopen', side_effect=lambda *a, **kw: StalledResponse()) as request, \
         patch('time.monotonic', clock.monotonic), patch('time.sleep', clock.sleep), \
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
    error = urllib.error.HTTPError(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, 429, 'rate limited',
                                   {'Retry-After': str(delay)}, io.BytesIO())
    with patch('urllib.request.urlopen', side_effect=[error, ProviderRetryResponse(b'{}')]), \
         patch('time.sleep') as sleep, patch('random.uniform', return_value=0):
        assert config_store.api_get(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, {}) == {}
    sleep.assert_called_once_with(delay)


def test_provider_retry_honors_retry_after_date():
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    delay = 10
    retry_date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=delay), usegmt=True)
    error = urllib.error.HTTPError(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, 429, 'rate limited',
                                   {'Retry-After': retry_date}, io.BytesIO())
    with patch('urllib.request.urlopen', side_effect=[error, ProviderRetryResponse(b'{}')]), \
         patch('time.sleep') as sleep, patch('random.uniform', return_value=0):
        assert config_store.api_get(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, {}) == {}
    assert 0 < sleep.call_args.args[0] <= delay


def test_provider_retry_non_transport_url_error_once():
    error = urllib.error.URLError(ValueError('invalid configuration'))
    with patch('urllib.request.urlopen', side_effect=error) as request, patch('time.sleep'):
        try:
            config_store.api_get_text(reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT, {})
        except urllib.error.URLError:
            pass
        else:
            raise AssertionError('non-transport failure was hidden')
    assert request.call_count == 1


if __name__ == '__main__':
    test_provider_retry_timeout_then_success()
    test_provider_retry_ssl_eof_then_success()
    test_provider_retry_persistent_failure()
    test_provider_retry_unauthorized_once()
    test_provider_retry_body_deadline()
    test_provider_retry_honors_retry_after()
    test_provider_retry_honors_retry_after_date()
    test_provider_retry_non_transport_url_error_once()
