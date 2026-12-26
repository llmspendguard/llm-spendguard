"""Offline provider reconciliation preserves Anthropic cache-token spend."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-anthropic-cache-residual-")
import io
import json
import ssl
import tempfile
import os
from functools import partial
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard import backfill, budget, conv, ledger_sync, reconcile_anthropic
from spendguard.analyze.reconciliation import reconcile_openai
from spendguard.analyze.reconciliation.anthropic_coverage_evidence import anthropic_coverage_capture
from spendguard.analyze.spend_reporting import spend_reporting_accessors
from spendguard.egress import saas_accessors
from spendguard.store.configuration import config_store
from _script_checks import seed_test_spend_event

CACHE_RESIDUAL_DAY = "2026-06-03"
CACHE_RESIDUAL_MODEL = "claude-opus-4-8"
CACHE_RESIDUAL_PROJECT = "cache-residual-test"
CACHE_RESIDUAL_USAGE = {
    "cache-only": {"in": 0, "out": 0, "cread": 1000000, "ccreate": 1000000},
    "mixed": {"in": 1000000, "out": 100000, "cread": 500000, "ccreate": 200000},
}


def test_anthropic_cache_provider_residual():
    cache_path = os.path.join(os.environ["SPENDGUARD_HOME"], "anthropic-cache.json")
    cache = {batch: {"created_at": CACHE_RESIDUAL_DAY, "by_model": {CACHE_RESIDUAL_MODEL: usage}}
             for batch, usage in CACHE_RESIDUAL_USAGE.items()}
    with open(cache_path, "w") as cache_file:
        json.dump(cache, cache_file)
    expected = sum(reconcile_anthropic._price_tokens(CACHE_RESIDUAL_MODEL, usage["in"], usage["cread"],
                                                      usage["ccreate"], usage["out"])
                   for usage in CACHE_RESIDUAL_USAGE.values())
    seed = partial(seed_test_spend_event, conv="cache-residual-conversation", timestamp_suffix="T00:00:00+00:00",
                   source="test", dedup_fields=("day", "provider", "model", "kind", "cost", "conv"))
    def capture_cached_evidence(_key, cached, **_kwargs):
        evidence = anthropic_coverage_capture.get()
        if evidence is not None:
            evidence["cache"] = cached
        return 0

    with patch.object(reconcile_anthropic, "CACHE_PATH", cache_path), \
         patch.object(reconcile_anthropic, "_anthropic_key", return_value=None), \
         patch.object(reconcile_anthropic, "refresh_cache", side_effect=capture_cached_evidence), \
         patch.object(backfill, "_openai_rows", return_value=[]), \
         patch.object(reconcile_openai, "load_key", return_value=None), \
         patch.object(reconcile_openai, "fetch_batches", return_value=[]), \
         patch.object(spend_reporting_accessors, "resolve_openai_by_day", return_value=({}, 0)), \
         patch.object(conv, "batch_project_map", return_value={}), \
         patch.object(saas_accessors, "resolve_saas_connection", return_value={"project": CACHE_RESIDUAL_PROJECT,
                                                                              "owns_account": True}):
        rows = backfill._anthropic_rows()
        for row in rows:
            usage = CACHE_RESIDUAL_USAGE[row[6]]
            assert abs(row[2] - reconcile_anthropic._price_tokens(CACHE_RESIDUAL_MODEL, usage["in"], usage["cread"],
                                                                   usage["ccreate"], usage["out"])) < 1e-9, row
        first = ledger_sync.reconcile_into_ledger(since=CACHE_RESIDUAL_DAY)
        total = lambda: sum(budget.by_day(kind="batch", since=CACHE_RESIDUAL_DAY, exclude_reconciled=False).values())
        assert not first["errors"], first
        assert first["complete"], first
        assert first["provider_total"] == round(expected, 2), first
        assert first["ungoverned"] == round(expected, 2), first
        assert abs(total() - expected) < 1e-9, (first, total(), expected)
        ledger_sync.reconcile_into_ledger(since=CACHE_RESIDUAL_DAY)
        assert abs(total() - expected) < 1e-9, total()
        seed(CACHE_RESIDUAL_DAY, "anthropic", CACHE_RESIDUAL_MODEL, "batch", expected / 2, CACHE_RESIDUAL_PROJECT)
        later = ledger_sync.reconcile_into_ledger(since=CACHE_RESIDUAL_DAY)
        assert abs(total() - expected) < 1e-9, (later, total(), expected)
        assert later["ungoverned"] == round(expected / 2, 2), later
    print("OK test_anthropic_cache_residual: cache-only, mixed, idempotence, later estimate")


def test_reconciliation_reuses_anthropic_listing_snapshot():
    cache_path = os.path.join(os.environ["SPENDGUARD_HOME"], "snapshot-cache.json")
    with patch.object(reconcile_anthropic, "CACHE_PATH", cache_path), \
         patch.object(reconcile_anthropic, "_anthropic_key", return_value=None), \
         patch.object(reconcile_anthropic, "list_batches", return_value=[]) as listing, \
         patch.object(reconcile_openai, "load_key", return_value=None), \
         patch.object(reconcile_openai, "fetch_batches", return_value=[]) as openai_listing, \
         patch.object(spend_reporting_accessors, "resolve_openai_by_day", return_value=({}, 0)), \
         patch.object(conv, "batch_project_map", return_value={}), \
         patch.object(saas_accessors, "resolve_saas_connection", return_value={"project": CACHE_RESIDUAL_PROJECT,
                                                                              "owns_account": True}):
        result = ledger_sync.reconcile_into_ledger(since=CACHE_RESIDUAL_DAY)
        assert result["complete"], result
        assert listing.call_count == 1, listing.call_count
        assert openai_listing.call_count == 1, openai_listing.call_count
        listing.reset_mock(side_effect=True)
        listing.side_effect = OSError("listing failed")
        failed = ledger_sync.reconcile_into_ledger(since=CACHE_RESIDUAL_DAY)
        assert not failed["complete"]
        assert "listing failed" in failed["errors"]["anthropic"]
        assert listing.call_count == 1, listing.call_count



def run_anthropic_transport_recovery(fail_listing):
    endpoint = reconcile_anthropic.ANTHROPIC_BATCH_ENDPOINT
    results_url = endpoint + "/cache-residual/results"
    batch = {"id": "cache-residual", "created_at": CACHE_RESIDUAL_DAY + "T00:00:00Z",
             "processing_status": "ended", "results_url": results_url, "request_counts": {"succeeded": 1}}
    listing_body = json.dumps({"data": [batch], "has_more": False}).encode()
    results_body = json.dumps({"result": {"message": {"model": CACHE_RESIDUAL_MODEL,
                                          "usage": {"input_tokens": 1000, "output_tokens": 10}}}}).encode()
    calls = {"listing": 0, "results": 0}

    def fake_provider_open(request, **_kwargs):
        is_listing = request.full_url != results_url
        part = "listing" if is_listing else "results"
        calls[part] += 1
        if is_listing == fail_listing and calls[part] == 1:
            if fail_listing:
                raise ssl.SSLEOFError("fake listing EOF")
            raise TimeoutError("fake result timeout")
        return io.BytesIO(listing_body if is_listing else results_body)

    with tempfile.TemporaryDirectory(dir=os.environ["SPENDGUARD_HOME"]) as scratch, \
         patch.object(reconcile_anthropic, "CACHE_PATH", os.path.join(scratch, "cache.json")), \
         patch.object(reconcile_anthropic, "_anthropic_key", return_value="fixture"), \
         patch.object(config_store, "provider_get_open", side_effect=fake_provider_open), \
         patch.object(config_store, "time", private_module_time(config_store, sleep=Mock())), \
         patch.object(reconcile_openai, "load_key", return_value=None), \
         patch.object(reconcile_openai, "fetch_batches", return_value=[]), \
         patch.object(spend_reporting_accessors, "resolve_openai_by_day", return_value=({}, 0)), \
         patch.object(conv, "batch_project_map", return_value={}), \
         patch.object(saas_accessors, "resolve_saas_connection", return_value={"project": CACHE_RESIDUAL_PROJECT,
                                                                              "owns_account": True}):
        result = ledger_sync.reconcile_into_ledger(since=CACHE_RESIDUAL_DAY)
        assert result["complete"], result
        assert not result["errors"], result
        assert calls == ({"listing": 2, "results": 1} if fail_listing else {"listing": 1, "results": 2}), calls


def test_reconciliation_recovers_results_timeout():
    run_anthropic_transport_recovery(False)


def test_reconciliation_recovers_listing_ssl_eof():
    run_anthropic_transport_recovery(True)


if __name__ == "__main__":
    test_anthropic_cache_provider_residual()
    test_reconciliation_reuses_anthropic_listing_snapshot()
    test_reconciliation_recovers_results_timeout()
    test_reconciliation_recovers_listing_ssl_eof()
