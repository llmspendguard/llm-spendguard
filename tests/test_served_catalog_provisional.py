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
FIXTURE_REFRESH_ID = "fixture-served-refresh"
FIXTURE_RANK_ID = "fixture-served-rank"
FIXTURE_CURATED_ID = "fixture-served-curated"
FIXTURE_OLD_RATE = 2.0
FIXTURE_NEW_RATE = 4.0
FIXTURE_VENDOR_RATE = 7.0
FIXTURE_OVERRIDE_RATE = 9.0
FIXTURE_PROVISIONAL_SOURCE = "LiteLLM cached snapshot; not vendor-checked"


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
    table["models"][FIXTURE_SERVED_ID]["batch_in"] = FIXTURE_RATE_INPUT
    table["models"][FIXTURE_SERVED_ID]["batch_out"] = FIXTURE_RATE_OUTPUT
    _write_served_and_table(ids, table)
    result = _run_daily_catalog_phase()
    assert result["added"] == 4, result
    record = model_catalog.model_record(FIXTURE_SERVED_ID)
    assert record["price"]["in_"] == FIXTURE_RATE_INPUT
    assert record["price"]["verified"] == today and "not vendor-checked" in record["price"]["source"]
    assert record["price"]["batch_state"] == {"state": "not_stated", "source": record["price"]["source"],
                                              "verified": today}
    assert "batch_in" not in record["price"] and "batch_out" not in record["price"]
    assert record["context_window"]["value"] == FIXTURE_WINDOW
    assert record["output_ceiling"]["value"] == FIXTURE_OUTPUT
    assert pricing.price(FIXTURE_SERVED_ID, provider=FIXTURE_PROVIDER)["out"] == FIXTURE_RATE_OUTPUT
    authored = model_catalog.model_record(FIXTURE_AUTHORED_ID)
    assert authored["price"]["source"] == FIXTURE_SOURCE
    assert authored["capabilities"]["mode"] == "chat"
    missing = model_catalog.model_record(FIXTURE_MISSING_RATE_ID)
    assert missing["price_error"] and missing.get("price") is None and missing.get("output_ceiling") is None
    absent = model_catalog.model_record(FIXTURE_ABSENT_TABLE_ID)
    assert absent["price_error"] and absent.get("price") is None
    assert absent.get("context_window") is None and absent.get("output_ceiling") is None
    pending = pricing.freshness()[3][FIXTURE_PROVIDER]
    assert pending.index(FIXTURE_SERVED_ID) < pending.index(FIXTURE_ABSENT_TABLE_ID)
    assert pending.index(FIXTURE_MISSING_RATE_ID) < pending.index(FIXTURE_ABSENT_TABLE_ID)
    assert model_catalog.model_record(dated) is None
    local = Path(model_catalog.catalog_authoring_path())
    assert FIXTURE_SERVED_ID in model_catalog.catalog_document_from_bytes(local.read_bytes(), local)["models"]
    repeated = _run_daily_catalog_phase()
    assert repeated["added"] == 0, repeated
    (config.HOME / pricing.LITELLM_BREADTH_FILENAME).write_text("broken table")
    assert _run_daily_catalog_phase().get("skipped")
    assert catalog.live_model_ids(FIXTURE_PROVIDER) == ids


def _fixture_table(identifier, rate, day, *, included=True):
    return {"_fetched": f"{day}T00:00:00+00:00", "_source": FIXTURE_SOURCE,
            "providers": {identifier: FIXTURE_PROVIDER} if included else {},
            "models": {identifier: {"in_": rate, "out": rate}} if included else {},
            "context": {identifier: {"max_input_tokens": FIXTURE_WINDOW,
                                     "max_output_tokens": FIXTURE_OUTPUT}} if included else {},
            "capabilities": {identifier: {"mode": "chat"}} if included else {}}


def test_provisional_refresh_retains_history_and_noop_file():
    today = datetime.datetime.now(datetime.timezone.utc).date()
    yesterday = (today - datetime.timedelta(days=1)).isoformat()
    current = today.isoformat()
    served = [FIXTURE_REFRESH_ID]
    _write_served_and_table(served, _fixture_table(FIXTURE_REFRESH_ID, FIXTURE_OLD_RATE, yesterday))
    initial = _run_daily_catalog_phase()
    assert initial.get("added") == 1, initial
    path = Path(model_catalog.catalog_authoring_path())
    _write_served_and_table(served, _fixture_table(FIXTURE_REFRESH_ID, FIXTURE_NEW_RATE, current))
    assert _run_daily_catalog_phase()["added"] == 1
    record = model_catalog.model_record(FIXTURE_REFRESH_ID)
    assert model_catalog.price_for_date_from_record(record, yesterday)["in_"] == FIXTURE_OLD_RATE
    assert model_catalog.price_for_date_from_record(record, current)["in_"] == FIXTURE_NEW_RATE
    assert FIXTURE_REFRESH_ID in pricing.freshness()[3][FIXTURE_PROVIDER]
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert _run_daily_catalog_phase()["added"] == 0
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    _write_served_and_table(served, _fixture_table(FIXTURE_REFRESH_ID, FIXTURE_NEW_RATE, current, included=False))
    assert _run_daily_catalog_phase()["added"] == 0
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    vendor = {"id": FIXTURE_REFRESH_ID, "provider": FIXTURE_PROVIDER,
              "price": {"in_": FIXTURE_VENDOR_RATE, "out": FIXTURE_VENDOR_RATE,
                        "source": FIXTURE_SOURCE, "verified": current}}
    with model_catalog.catalog_source_override({"models": {FIXTURE_REFRESH_ID: vendor}}):
        assert model_catalog.model_record(FIXTURE_REFRESH_ID)["price"]["in_"] == FIXTURE_VENDOR_RATE
        assert _run_daily_catalog_phase()["added"] == 1
        assert FIXTURE_REFRESH_ID not in model_catalog.catalog_document_from_bytes(path.read_bytes(), path)["models"]


def test_vendor_facts_beat_provisional_and_authored_override():
    day = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    provisional = {"id": FIXTURE_RANK_ID, "provider": FIXTURE_PROVIDER,
                   "price": {"in_": FIXTURE_OLD_RATE, "out": FIXTURE_OLD_RATE,
                             "cached_in": FIXTURE_OLD_RATE, "source": FIXTURE_PROVISIONAL_SOURCE,
                             "verified": day,
                             "batch_state": {"state": "not_stated", "source": FIXTURE_PROVISIONAL_SOURCE,
                                             "verified": day}},
                   "context_window": {"value": FIXTURE_WINDOW, "source": FIXTURE_PROVISIONAL_SOURCE},
                   "output_ceiling": {"value": FIXTURE_OUTPUT, "source": FIXTURE_PROVISIONAL_SOURCE},
                   "capabilities": {"mode": "chat", "mode_source": FIXTURE_PROVISIONAL_SOURCE},
                   "price_error": f"{FIXTURE_PROVISIONAL_SOURCE}: old gap"}
    vendor = {"id": FIXTURE_RANK_ID, "provider": FIXTURE_PROVIDER,
              "price": {"in_": FIXTURE_VENDOR_RATE, "out": FIXTURE_VENDOR_RATE,
                        "source": FIXTURE_SOURCE, "verified": day,
                        "batch_state": {"state": "not_stated", "source": FIXTURE_SOURCE,
                                        "verified": day}},
              "context_window": {"value": FIXTURE_WINDOW + 1, "source": FIXTURE_SOURCE},
              "output_ceiling": {"value": FIXTURE_OUTPUT + 1, "source": FIXTURE_SOURCE},
              "capabilities": {"mode": "completion", "mode_source": FIXTURE_SOURCE},
              "price_error": "vendor checked gap"}
    with model_catalog.catalog_source_override({"models": {FIXTURE_RANK_ID: vendor}}):
        def write_provisional(document, _snapshot):
            document.setdefault("models", {})[FIXTURE_RANK_ID] = provisional
        model_catalog.author_catalog_records(write_provisional, reason=FIXTURE_SOURCE)
        record = model_catalog.model_record(FIXTURE_RANK_ID)
        assert record["price"]["in_"] == FIXTURE_VENDOR_RATE
        assert "cached_in" not in record["price"]
        assert record["context_window"] == vendor["context_window"]
        assert record["output_ceiling"] == vendor["output_ceiling"]
        assert record["capabilities"]["mode"] == vendor["capabilities"]["mode"]
        assert record["price_error"] == vendor["price_error"]
        _write_served_and_table([FIXTURE_RANK_ID], _fixture_table(FIXTURE_RANK_ID, FIXTURE_OLD_RATE, day))
        _run_daily_catalog_phase()
        local = Path(model_catalog.catalog_authoring_path())
        assert FIXTURE_RANK_ID not in model_catalog.catalog_document_from_bytes(local.read_bytes(), local)["models"]
        def write_override(document, _snapshot):
            authored = dict(provisional)
            authored["price"] = {"in_": FIXTURE_OVERRIDE_RATE, "out": FIXTURE_OVERRIDE_RATE,
                                 "source": "person authored", "verified": day,
                                 "batch_state": {"state": "not_stated", "source": FIXTURE_SOURCE,
                                                 "verified": day}}
            authored["context_window"] = {"value": FIXTURE_WINDOW + 2,
                                          "source": "person authored", "authority": "authored"}
            authored["output_ceiling"] = {"value": FIXTURE_OUTPUT + 2,
                                          "source": "person authored", "authority": "authored"}
            authored["capabilities"] = {"mode": "chat", "mode_source": "person authored",
                                         "authority": "authored"}
            authored["price_error"] = "person authored gap"
            document["models"][FIXTURE_RANK_ID] = authored
            document["_local_price_authors"] = [FIXTURE_RANK_ID]
        model_catalog.author_catalog_records(write_override, reason=FIXTURE_SOURCE)
        record = model_catalog.model_record(FIXTURE_RANK_ID)
        assert record["price"]["in_"] == FIXTURE_OVERRIDE_RATE
        assert record["context_window"]["value"] == FIXTURE_WINDOW + 2
        assert record["output_ceiling"]["value"] == FIXTURE_OUTPUT + 2
        assert record["capabilities"]["mode"] == "chat"
        assert record["price_error"] == "person authored gap"
        _run_daily_catalog_phase()
        assert FIXTURE_RANK_ID in model_catalog.catalog_document_from_bytes(local.read_bytes(), local)["models"]


def test_curated_vendor_replaces_provisional_facts_in_local_layer():
    day = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    provisional = {"id": FIXTURE_CURATED_ID, "provider": FIXTURE_PROVIDER,
                   "price": {"in_": FIXTURE_OLD_RATE, "out": FIXTURE_OLD_RATE,
                             "cached_in": FIXTURE_OLD_RATE, "source": FIXTURE_PROVISIONAL_SOURCE,
                             "verified": day,
                             "batch_state": {"state": "not_stated", "source": FIXTURE_PROVISIONAL_SOURCE,
                                             "verified": day}},
                   "context_window": {"value": FIXTURE_WINDOW, "source": FIXTURE_PROVISIONAL_SOURCE},
                   "output_ceiling": {"value": FIXTURE_OUTPUT, "source": FIXTURE_PROVISIONAL_SOURCE},
                   "capabilities": {"mode": "chat", "mode_source": FIXTURE_PROVISIONAL_SOURCE},
                   "price_error": f"{FIXTURE_PROVISIONAL_SOURCE}: old gap"}
    vendor = {"id": FIXTURE_CURATED_ID, "provider": FIXTURE_PROVIDER,
              "price": {"in_": FIXTURE_VENDOR_RATE, "out": FIXTURE_VENDOR_RATE,
                        "source": FIXTURE_SOURCE, "verified": day,
                        "batch_state": {"state": "not_stated", "source": FIXTURE_SOURCE,
                                        "verified": day}},
              "context_window": {"value": FIXTURE_WINDOW + 1, "source": FIXTURE_SOURCE},
              "output_ceiling": {"value": FIXTURE_OUTPUT + 1, "source": FIXTURE_SOURCE},
              "capabilities": {"mode": "completion", "mode_source": FIXTURE_SOURCE}}

    def write_provisional(document, _snapshot):
        document.setdefault("models", {})[FIXTURE_CURATED_ID] = provisional

    model_catalog.author_catalog_records(write_provisional, reason=FIXTURE_SOURCE)
    catalog_price_authoring.merge_synced_catalog_layer({FIXTURE_CURATED_ID: vendor})
    record = model_catalog.model_record(FIXTURE_CURATED_ID)
    assert record["price"]["in_"] == FIXTURE_VENDOR_RATE
    assert "cached_in" not in record["price"]
    assert record["context_window"] == vendor["context_window"]
    assert record["output_ceiling"] == vendor["output_ceiling"]
    assert record["capabilities"]["mode"] == vendor["capabilities"]["mode"]
    assert "price_error" not in record
    _write_served_and_table([FIXTURE_CURATED_ID], _fixture_table(FIXTURE_CURATED_ID, FIXTURE_NEW_RATE, day))
    assert _run_daily_catalog_phase()["added"] == 0
    assert model_catalog.model_record(FIXTURE_CURATED_ID)["price"]["in_"] == FIXTURE_VENDOR_RATE
    assert _run_daily_catalog_phase()["added"] == 0


if __name__ == "__main__":
    test_vendor_facts_beat_provisional_and_authored_override()
    test_curated_vendor_replaces_provisional_facts_in_local_layer()
    test_provisional_refresh_retains_history_and_noop_file()
    test_daily_cached_merge_preserves_authorship_and_unknown_facts()
