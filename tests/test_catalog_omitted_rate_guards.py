"""Omitted optional prices retain sourced history and require explicit authoring decisions."""
import contextlib
import io
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard.interface import cli  # noqa: E402
from spendguard.store.configuration import config  # noqa: E402
from spendguard.store.reference_data import catalog_price_authoring, model_catalog, pricing, sync_capabilities  # noqa: E402
from spendguard.egress import saas  # noqa: E402

OMISSION_MODEL = "rate-omission-fixture"
OMISSION_PROVIDER = "rate-omission-provider"
OMISSION_SOURCE = "sourced fixture card"
OMISSION_REVISED_SOURCE = "revised fixture card"
OMISSION_FIRST_DATE = "2026-01-01"
OMISSION_SECOND_DATE = "2026-02-01"
OMISSION_THIRD_DATE = "2026-03-01"
OMISSION_INPUT_RATE = 4.0
OMISSION_OUTPUT_RATE = 20.0
OMISSION_OPTIONAL_RATES = {"cached_in": 0.2, "batch_in": 2.0,
                           "batch_out": 10.0, "batch_cached_in": 0.1}
OMISSION_NOT_OFFERED = "not-offered"
OMISSION_WORKSPACE_NAME = "workspace"
OMISSION_BROKEN_MODEL = "rate-omission-unreadable-fixture"
OMISSION_DECLARED_MODEL = "rate-omission-declared-fixture"
OMISSION_BATCH_FIELDS = ("batch_in", "batch_out", "batch_cached_in")


def _omission_seed_record():
    return {"id": OMISSION_MODEL, "provider": OMISSION_PROVIDER, "aliases": [],
            "price": {"in_": OMISSION_INPUT_RATE, "out": OMISSION_OUTPUT_RATE,
                      **OMISSION_OPTIONAL_RATES, "source": OMISSION_SOURCE,
                      "verified": OMISSION_FIRST_DATE,
                      "batch_state": {"state": "published", "source": OMISSION_SOURCE,
                                      "verified": OMISSION_FIRST_DATE,
                                      "rates": {field: {"kind": "printed", "cell": f"${OMISSION_OPTIONAL_RATES[field]}"}
                                                for field in OMISSION_BATCH_FIELDS}}}}


def test_same_record_recovers_only_compatible_sourced_rates():
    record = _omission_seed_record()
    interval = {"in_": OMISSION_INPUT_RATE, "out": OMISSION_OUTPUT_RATE,
                "source": OMISSION_REVISED_SOURCE, "verified": OMISSION_SECOND_DATE,
                "valid_from": OMISSION_SECOND_DATE}
    record["price_intervals"] = [interval]
    card = model_catalog.price_for_date_from_record(record, OMISSION_SECOND_DATE)
    assert {field: card[field] for field in OMISSION_OPTIONAL_RATES} == OMISSION_OPTIONAL_RATES
    assert all(card[model_catalog.CATALOG_PRICE_FIELD_PROVENANCE_FIELD][field]["source"] == OMISSION_SOURCE
               for field in OMISSION_OPTIONAL_RATES)
    assert pricing.price_card_token_cost(card, pricing.ONE_MILLION, 0, pricing.ONE_MILLION, False) == OMISSION_OPTIONAL_RATES["cached_in"]
    interval["in_"] += 1
    assert all(field not in model_catalog.price_for_date_from_record(record, OMISSION_SECOND_DATE)
               for field in OMISSION_OPTIONAL_RATES)


def test_recovery_uses_latest_prior_fact_and_never_future_fact():
    record = _omission_seed_record()
    earlier = {"in_": OMISSION_INPUT_RATE, "out": OMISSION_OUTPUT_RATE,
               "cached_in": OMISSION_OPTIONAL_RATES["cached_in"] * 2,
               "source": OMISSION_REVISED_SOURCE, "verified": OMISSION_FIRST_DATE,
               "valid_from": OMISSION_FIRST_DATE, "valid_until": OMISSION_SECOND_DATE}
    current = {"in_": OMISSION_INPUT_RATE, "out": OMISSION_OUTPUT_RATE,
               "source": OMISSION_REVISED_SOURCE, "verified": OMISSION_SECOND_DATE,
               "valid_from": OMISSION_SECOND_DATE, "valid_until": OMISSION_THIRD_DATE}
    future = {"in_": OMISSION_INPUT_RATE, "out": OMISSION_OUTPUT_RATE,
              "cached_in": OMISSION_OPTIONAL_RATES["cached_in"] * 3,
              "source": OMISSION_REVISED_SOURCE, "verified": OMISSION_THIRD_DATE,
              "valid_from": OMISSION_THIRD_DATE}
    record["price_intervals"] = [earlier, current, future]
    card = model_catalog.price_for_date_from_record(record, OMISSION_SECOND_DATE)
    assert card["cached_in"] == earlier["cached_in"]
    assert card["batch_in"] == OMISSION_OPTIONAL_RATES["batch_in"]


def test_authoring_keeps_matching_rates_and_requires_changed_rate_decision():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        with patch.object(config, "HOME", home), model_catalog.catalog_authoring_workspace(
                home / OMISSION_WORKSPACE_NAME, document={"models": {OMISSION_MODEL: _omission_seed_record()}}):
            arguments = dict(model=OMISSION_MODEL, provider=OMISSION_PROVIDER,
                             input=OMISSION_INPUT_RATE, output=OMISSION_OUTPUT_RATE,
                             source=OMISSION_REVISED_SOURCE, verified=OMISSION_SECOND_DATE)
            _, same = catalog_price_authoring.set_catalog_model_price(**arguments)
            assert all(same[field] == rate for field, rate in OMISSION_OPTIONAL_RATES.items())
            changed = arguments | {"input": OMISSION_INPUT_RATE + 1, "verified": OMISSION_THIRD_DATE}
            try:
                catalog_price_authoring.set_catalog_model_price(**changed)
            except ValueError as exc:
                assert all(field in str(exc) for field in OMISSION_OPTIONAL_RATES)
                assert OMISSION_NOT_OFFERED in str(exc)
            else:
                raise AssertionError("changed base silently retained old optional rates")
            pricing.set_price(OMISSION_MODEL, OMISSION_PROVIDER, changed["input"],
                              OMISSION_OUTPUT_RATE, OMISSION_REVISED_SOURCE,
                              verified=OMISSION_THIRD_DATE,
                              **dict.fromkeys(OMISSION_OPTIONAL_RATES, OMISSION_NOT_OFFERED))
            card = model_catalog.model_price(OMISSION_MODEL)
            assert all(field not in card for field in OMISSION_OPTIONAL_RATES)


def test_authoring_gateway_rejects_incomplete_changed_card_and_strips_derived_fields():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        with patch.object(config, "HOME", home), model_catalog.catalog_authoring_workspace(
                home / OMISSION_WORKSPACE_NAME, document={"models": {OMISSION_MODEL: _omission_seed_record()}}):
            def write_incomplete_card(document, snapshot):
                record = dict(snapshot[OMISSION_MODEL])
                record["price"] = {"in_": OMISSION_INPUT_RATE + 1, "out": OMISSION_OUTPUT_RATE,
                                   "source": OMISSION_REVISED_SOURCE, "verified": OMISSION_SECOND_DATE}
                document["models"][OMISSION_MODEL] = record

            try:
                model_catalog.author_catalog_records(
                    write_incomplete_card, reason=OMISSION_REVISED_SOURCE, layer="seed")
            except ValueError as exc:
                assert all(field in str(exc) for field in OMISSION_OPTIONAL_RATES)
            else:
                raise AssertionError("gateway accepted an incomplete changed card")

            def write_derived_card(document, snapshot):
                record = dict(snapshot[OMISSION_MODEL])
                record["price_intervals"] = [{"in_": OMISSION_INPUT_RATE, "out": OMISSION_OUTPUT_RATE,
                                               "source": OMISSION_REVISED_SOURCE,
                                               "verified": OMISSION_SECOND_DATE,
                                               "valid_from": OMISSION_SECOND_DATE,
                                               "batch_state": {"state": "not_stated",
                                                               "source": OMISSION_REVISED_SOURCE,
                                                               "verified": OMISSION_SECOND_DATE}}]
                card = model_catalog.price_for_date_from_record(record, OMISSION_SECOND_DATE)
                document["models"][OMISSION_MODEL] = {**record, "price_intervals": [card]}

            path = model_catalog.author_catalog_records(
                write_derived_card, reason=OMISSION_REVISED_SOURCE, layer="seed")
            stored = json.loads(Path(path).read_text())["models"][OMISSION_MODEL]["price_intervals"][0]
            assert model_catalog.CATALOG_PRICE_FIELD_PROVENANCE_FIELD not in stored
            assert all(field not in stored for field in OMISSION_OPTIONAL_RATES)


def test_audit_and_cli_expose_missing_and_batch_cached_rates():
    record = _omission_seed_record()
    record["price"]["in_"] += 1
    for field in OMISSION_OPTIONAL_RATES:
        record["price"].pop(field)
    with patch.object(model_catalog, "all_records", return_value={OMISSION_MODEL: record}), \
         patch.object(sync_capabilities, "_fetch_server_catalog", return_value={}), \
         patch.object(sync_capabilities, "_litellm_record", return_value=None), \
         patch.object(sync_capabilities, "catalog_overlay_conflict_report", return_value={"count": 0, "counts": {}, "fields": []}):
        report = sync_capabilities.audit_catalog_completeness()
        assert all(report["missing_rates"][field] == [OMISSION_MODEL]
                   for field in OMISSION_OPTIONAL_RATES)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert sync_capabilities.cmd(["--audit"]) == 0
        assert all(field in output.getvalue() for field in OMISSION_OPTIONAL_RATES)

    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        with patch.object(config, "HOME", home), model_catalog.catalog_authoring_workspace(
                home / OMISSION_WORKSPACE_NAME, document={"models": {OMISSION_MODEL: _omission_seed_record()}}):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                assert cli.cli_core_price([OMISSION_MODEL, "--in", str(OMISSION_INPUT_RATE),
                                           "--out", str(OMISSION_OUTPUT_RATE), "--source", OMISSION_REVISED_SOURCE,
                                           "--verified", OMISSION_SECOND_DATE, "--batch-cached-in",
                                           str(OMISSION_OPTIONAL_RATES["batch_cached_in"])], None, None) == 0
            assert "kept rate classes" in output.getvalue()
            assert model_catalog.model_price(OMISSION_MODEL)["batch_cached_in"] == OMISSION_OPTIONAL_RATES["batch_cached_in"]


def test_audit_keeps_other_models_visible_when_one_price_is_unreadable():
    record = _omission_seed_record()
    for field in OMISSION_OPTIONAL_RATES:
        record["price"].pop(field)
    overlapping = {**record["price"], "valid_from": OMISSION_FIRST_DATE}
    broken = {"id": OMISSION_BROKEN_MODEL, "provider": OMISSION_PROVIDER,
              "price_intervals": [overlapping, overlapping]}
    declared = _omission_seed_record()
    declared["id"] = OMISSION_DECLARED_MODEL
    for field in OMISSION_OPTIONAL_RATES:
        declared["price"].pop(field)
    declared["price"][model_catalog.CATALOG_PRICE_NOT_OFFERED_FIELD] = sorted(OMISSION_OPTIONAL_RATES)
    with patch.object(model_catalog, "all_records", return_value={OMISSION_MODEL: record,
                                                                   OMISSION_BROKEN_MODEL: broken,
                                                                   OMISSION_DECLARED_MODEL: declared}), \
         patch.object(sync_capabilities, "_fetch_server_catalog", return_value={}), \
         patch.object(sync_capabilities, "_litellm_record", return_value=None), \
         patch.object(sync_capabilities, "catalog_overlay_conflict_report", return_value={"count": 0, "counts": {}, "fields": []}):
        report = sync_capabilities.audit_catalog_completeness()
    assert all(report["missing_rates"][field] == [OMISSION_MODEL]
               for field in OMISSION_OPTIONAL_RATES)
    assert OMISSION_BROKEN_MODEL in report["unreadable_prices"]


def test_authored_partial_interval_prices_cache_reads_from_sourced_history():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        floor_record = _omission_seed_record()
        for field in OMISSION_OPTIONAL_RATES:
            floor_record["price"].pop(field)
        floor_record["price"]["batch_state"]["state"] = "not_stated"
        floor_record["price"]["batch_state"]["rates"] = {}
        with patch.object(config, "HOME", home), model_catalog.catalog_authoring_workspace(
                home / OMISSION_WORKSPACE_NAME, document={"models": {OMISSION_MODEL: floor_record}}):
            def write_partial_interval(document, snapshot):
                record = _omission_seed_record()
                record["price_intervals"] = [{"in_": OMISSION_INPUT_RATE, "out": OMISSION_OUTPUT_RATE,
                                              "source": OMISSION_REVISED_SOURCE,
                                              "verified": OMISSION_SECOND_DATE, "valid_from": OMISSION_SECOND_DATE,
                                              "batch_state": {"state": "not_stated",
                                                              "source": OMISSION_REVISED_SOURCE,
                                                              "verified": OMISSION_SECOND_DATE}}]
                document["models"][OMISSION_MODEL] = record

            model_catalog.author_catalog_records(write_partial_interval, reason=OMISSION_REVISED_SOURCE)
            pricing.set_price(OMISSION_MODEL, OMISSION_PROVIDER, OMISSION_INPUT_RATE, OMISSION_OUTPUT_RATE,
                              OMISSION_REVISED_SOURCE, verified=OMISSION_THIRD_DATE)
            card = pricing.price(OMISSION_MODEL, as_of=OMISSION_THIRD_DATE)
            assert pricing.price_card_token_cost(card, pricing.ONE_MILLION, 0,
                                                 pricing.ONE_MILLION, False) == OMISSION_OPTIONAL_RATES["cached_in"]


def test_catalog_sync_preserves_authored_not_offered_record():
    server = _omission_seed_record()
    server.pop("price")
    server["as_of"] = OMISSION_FIRST_DATE
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        with patch.object(config, "HOME", home), model_catalog.catalog_authoring_workspace(
                home / OMISSION_WORKSPACE_NAME, document={"models": {}}), \
                patch.object(saas, "_request", return_value={"models": {OMISSION_MODEL: server}}):
            saas.sync_catalog_overlay()
            catalog_price_authoring.set_catalog_model_price(
                OMISSION_MODEL, provider=OMISSION_PROVIDER, input=OMISSION_INPUT_RATE,
                output=OMISSION_OUTPUT_RATE, cached=OMISSION_NOT_OFFERED,
                source=OMISSION_SOURCE, verified=OMISSION_SECOND_DATE)
            target = Path(model_catalog.catalog_authoring_path())
            owned = json.loads(target.read_text())["models"][OMISSION_MODEL]
            assert owned["price"][model_catalog.CATALOG_PRICE_NOT_OFFERED_FIELD] == ["cached_in"]
            saas.sync_catalog_overlay()
            assert json.loads(target.read_text())["models"][OMISSION_MODEL] == owned


def test_catalog_sync_preserves_authored_recovered_rate_record():
    floor_record = _omission_seed_record()
    initial = dict(floor_record.pop("price"))
    initial["valid_from"] = OMISSION_FIRST_DATE
    initial["valid_until"] = OMISSION_SECOND_DATE
    later = {"in_": OMISSION_INPUT_RATE, "out": OMISSION_OUTPUT_RATE,
             "source": OMISSION_REVISED_SOURCE, "verified": OMISSION_SECOND_DATE,
             "valid_from": OMISSION_SECOND_DATE,
             "batch_state": {"state": "not_stated", "source": OMISSION_REVISED_SOURCE,
                             "verified": OMISSION_SECOND_DATE}}
    floor_record["price_intervals"] = [initial, later]
    floor_record["reasoning"] = {"floor": None, "reasoning_floor": None,
                                 "effort_ok": False, "reasons_by_default": False,
                                 "style": "none", "tokens_param": "max_tokens"}
    server = {"id": OMISSION_MODEL, "provider": OMISSION_PROVIDER, "as_of": OMISSION_FIRST_DATE}
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        with patch.object(config, "HOME", home), model_catalog.catalog_authoring_workspace(
                home / OMISSION_WORKSPACE_NAME, document={"models": {OMISSION_MODEL: floor_record}}), \
                patch.object(saas, "_request", return_value={"models": {OMISSION_MODEL: server}}):
            saas.sync_catalog_overlay()
            catalog_price_authoring.set_catalog_model_price(
                OMISSION_MODEL, provider=OMISSION_PROVIDER, input=OMISSION_INPUT_RATE,
                output=OMISSION_OUTPUT_RATE, source=OMISSION_REVISED_SOURCE,
                verified=OMISSION_THIRD_DATE)
            target = Path(model_catalog.catalog_authoring_path())
            owned = json.loads(target.read_text())["models"][OMISSION_MODEL]
            current = model_catalog.price_for_date_from_record(owned, OMISSION_THIRD_DATE)
            assert current["cached_in"] == OMISSION_OPTIONAL_RATES["cached_in"]
            assert current[model_catalog.CATALOG_PRICE_FIELD_PROVENANCE_FIELD]["cached_in"]["source"] == OMISSION_SOURCE
            saas.sync_catalog_overlay()
            assert json.loads(target.read_text())["models"][OMISSION_MODEL] == owned


if __name__ == "__main__":
    test_same_record_recovers_only_compatible_sourced_rates()
    test_recovery_uses_latest_prior_fact_and_never_future_fact()
    test_authoring_keeps_matching_rates_and_requires_changed_rate_decision()
    test_authoring_gateway_rejects_incomplete_changed_card_and_strips_derived_fields()
    test_audit_and_cli_expose_missing_and_batch_cached_rates()
    test_audit_keeps_other_models_visible_when_one_price_is_unreadable()
    test_authored_partial_interval_prices_cache_reads_from_sourced_history()
    test_catalog_sync_preserves_authored_not_offered_record()
    test_catalog_sync_preserves_authored_recovered_rate_record()
