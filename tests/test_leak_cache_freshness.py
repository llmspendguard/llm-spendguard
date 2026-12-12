"""Cached ledger status must identify observations that are no longer fresh."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-leak-cache-freshness-")
from unittest.mock import patch

from spendguard import ledger_sync, mcp_server, reliability


def test_leak_cache_staleness_visible_in_health():
    stale_age = ledger_sync.LEAK_CACHE_STALE_AFTER_SECONDS + 1
    with patch.object(reliability, "sweep", return_value={"lanes": {}, "metered": {}}), \
            patch.object(ledger_sync, "cached_leak_line", return_value=("old verdict", stale_age)):
        ledger = mcp_server._tool_health({"run": False})["ledger"]
    assert ledger["status"] == "stale"
    assert "STALE" in ledger["line"]

test_leak_cache_staleness_visible_in_health()



def test_periodic_leak_cache_job_and_failed_provider_preserves_cache():
    import tempfile
    from pathlib import Path
    from spendguard.platform import fleet
    from spendguard.analyze.reconciliation import ledger_sync as implementation
    from spendguard.analyze.spend_reporting import spend_reporting_accessors
    job = next(job for job in fleet.periodic_launchd_job_registry()
               if job['Label'] == fleet.LEAK_CACHE_REFRESH_LAUNCHD_LABEL)
    assert job['StartInterval'] < implementation.LEAK_CACHE_STALE_AFTER_SECONDS
    with tempfile.TemporaryDirectory() as directory:
        cache = Path(directory) / 'cache.json'
        cache.write_text('{"line":"old verdict","ts":1}')
        with patch.object(implementation, '_leak_cache_path', return_value=cache), \
                patch.object(spend_reporting_accessors, 'resolve_openai_by_day', side_effect=RuntimeError('provider failed')):
            try:
                implementation.leak_line(strict_provider_fetch=True)
            except implementation.LeakProviderFetchError as error:
                assert 'openai' in str(error)
            else:
                raise AssertionError('provider failure was not surfaced')
        assert cache.read_text() == '{"line":"old verdict","ts":1}'


test_periodic_leak_cache_job_and_failed_provider_preserves_cache()


def test_periodic_anthropic_result_fetch_failure_is_named():
    from spendguard.analyze.reconciliation import ledger_sync as implementation, reconcile_anthropic
    from spendguard.analyze.spend_reporting import spend_reporting_accessors
    batch = {'id': 'batch', 'processing_status': 'ended', 'results_url': 'results'}
    with patch.object(spend_reporting_accessors, 'resolve_openai_by_day', return_value=({}, 0)), \
            patch.object(reconcile_anthropic, '_anthropic_key', return_value='key'), \
            patch.object(reconcile_anthropic.os.path, 'exists', return_value=False), \
            patch.object(reconcile_anthropic, 'list_batches', return_value=[batch]), \
            patch.object(reconcile_anthropic, '_get_text', side_effect=RuntimeError('result fetch failed')):
        try:
            implementation.leak_line(strict_provider_fetch=True)
        except implementation.LeakProviderFetchError as error:
            assert 'anthropic' in str(error) and 'result fetch failed' in str(error)
        else:
            raise AssertionError('partial Anthropic pull was accepted')


test_periodic_anthropic_result_fetch_failure_is_named()
