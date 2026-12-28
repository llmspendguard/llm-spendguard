"""The scheduled cache merge and public price surfaces expose provisional served models."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-served-provisional-")

import datetime
import json
from pathlib import Path
from unittest.mock import patch

from spendguard.egress import saas
from spendguard.store.configuration import config
from spendguard.store.reference_data import model_catalog, pricing
from spendguard.store.reference_data import catalog, catalog_price_authoring

FIXTURE_PROVIDER = "anthropic"
FIXTURE_SERVED_ID = "fixture-served-provisional"
FIXTURE_AUTHORED_ID = "fixture-served-authored"
FIXTURE_MISSING_RATE_ID = "fixture-served-missing-rate"
FIXTURE_ABSENT_TABLE_ID = "fixture-served-absent-table"
FIXTURE_RATE_INPUT = 2.0
FIXTURE_RATE_OUTPUT = 3.0
FIXTURE_WINDOW = 50000
FIXTURE_OUTPUT = 10000
FIXTURE_SOURCE = "fixture vendor page"


def _write_served_and_table(ids, table):
    Path(catalog.CATALOG_CACHE).parent.mkdir(parents=True, exist_ok=True)
    Path(catalog.CATALOG_CACHE).write_text(json.dumps({
        "_fetched": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "models": {FIXTURE_PROVIDER: ids}}))
    catalog._CACHE_MEM["mtime"] = None
    (config.HOME / pricing.LITELLM_BREADTH_FILENAME).write_text(json.dumps(table))


def _run_daily_catalog_phase():
    captured = {}
    original_phase = saas.sync_provisional_served_catalog_phase

    def capture_provisional_phase(result):
        original_phase(result)
        captured.update(result)

    def run_catalog_only(_durations, phase, operation, **kwargs):
        if phase == saas.SAAS_SYNC_PHASE.readiness:
            return True, ""
        if phase == saas.SAAS_SYNC_PHASE.due:
            return False, "not due"
        return operation(**kwargs) if phase == saas.SAAS_SYNC_PHASE.catalog else {}

    with patch.object(saas, "measure_saas_reconciliation_phase", side_effect=run_catalog_only), \
            patch.object(saas, "sync_provisional_served_catalog_phase", side_effect=capture_provisional_phase), \
            patch.object(saas, "ready", return_value=(True, "")), \
            patch.object(saas, "due", return_value=(False, "not due")), \
            patch("spendguard.store.reference_data.reference_data_accessors.resolve_refresh_catalog_if_stale",
                  return_value={"fresh": True}):
        saas.sync(if_due=True)
    return captured["provisional_catalog"]


def test_daily_cached_merge_preserves_authorship_and_unknown_facts():
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    catalog_price_authoring.set_catalog_model_price(
        FIXTURE_AUTHORED_ID, input=FIXTURE_RATE_INPUT, output=FIXTURE_RATE_OUTPUT,
        provider=FIXTURE_PROVIDER, source=FIXTURE_SOURCE, verified=today)
    base = next(identifier for identifier, record in model_catalog.all_records().items()
                if record.get("provider") == FIXTURE_PROVIDER and record.get("price"))
    dated = f"{base}-{today}"
    ids = [FIXTURE_SERVED_ID, FIXTURE_AUTHORED_ID, FIXTURE_MISSING_RATE_ID, FIXTURE_ABSENT_TABLE_ID, dated]
    table = {"_fetched": f"{today}T00:00:00+00:00", "_source": FIXTURE_SOURCE,
             "providers": {identifier: FIXTURE_PROVIDER for identifier in ids if identifier != FIXTURE_ABSENT_TABLE_ID},
             "models": {identifier: {"in_": FIXTURE_RATE_INPUT, "out": FIXTURE_RATE_OUTPUT}
                        for identifier in ids if identifier not in (FIXTURE_MISSING_RATE_ID, FIXTURE_ABSENT_TABLE_ID)},
             "context": {FIXTURE_SERVED_ID: {"max_input_tokens": FIXTURE_WINDOW,
                                             "max_output_tokens": FIXTURE_OUTPUT},
                         FIXTURE_MISSING_RATE_ID: {"max_input_tokens": FIXTURE_WINDOW}},
             "capabilities": {identifier: {"mode": "chat"} for identifier in ids if identifier != FIXTURE_ABSENT_TABLE_ID}}
    _write_served_and_table(ids, table)
    result = _run_daily_catalog_phase()
    assert result["added"] == 3, result
    record = model_catalog.model_record(FIXTURE_SERVED_ID)
    assert record["price"]["in_"] == FIXTURE_RATE_INPUT
    assert record["price"]["verified"] == today and "not vendor-checked" in record["price"]["source"]
    assert record["context_window"]["value"] == FIXTURE_WINDOW
    assert record["output_ceiling"]["value"] == FIXTURE_OUTPUT
    assert pricing.price(FIXTURE_SERVED_ID, provider=FIXTURE_PROVIDER)["out"] == FIXTURE_RATE_OUTPUT
    authored = model_catalog.model_record(FIXTURE_AUTHORED_ID)
    assert authored["price"]["source"] == FIXTURE_SOURCE
    missing = model_catalog.model_record(FIXTURE_MISSING_RATE_ID)
    assert missing["price_error"] and missing.get("price") is None and missing.get("output_ceiling") is None
    absent = model_catalog.model_record(FIXTURE_ABSENT_TABLE_ID)
    assert absent["price_error"] and absent.get("price") is None
    assert absent.get("context_window") is None and absent.get("output_ceiling") is None
    pending = pricing.freshness()[3][FIXTURE_PROVIDER]
    assert pending.index(FIXTURE_SERVED_ID) < pending.index(FIXTURE_ABSENT_TABLE_ID)
    assert pending.index(FIXTURE_MISSING_RATE_ID) < pending.index(FIXTURE_ABSENT_TABLE_ID)
    assert model_catalog.model_record(dated) is None
    assert _run_daily_catalog_phase()["added"] == 0
    (config.HOME / pricing.LITELLM_BREADTH_FILENAME).write_text("broken table")
    assert _run_daily_catalog_phase().get("skipped")
    assert catalog.live_model_ids(FIXTURE_PROVIDER) == ids


if __name__ == "__main__":
    test_daily_cached_merge_preserves_authorship_and_unknown_facts()
