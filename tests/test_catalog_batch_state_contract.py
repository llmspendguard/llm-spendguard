"""Packaged and locally authored price cards declare one sourced Batch state."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import copy
import datetime
import importlib.util
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from _pytest_fixture_bridge import run_pytest_style

from spendguard.store.configuration import config  # noqa: E402
from spendguard.store.reference_data import catalog_price_authoring, model_catalog, pricing  # noqa: E402
from spendguard.store.reference_data import catalog_seed_rendering  # noqa: E402
from spendguard.store.reference_data.catalog_seed_rendering import render_catalog_seed  # noqa: E402
from spendguard.interface import mcp_server  # noqa: E402


BATCH_CONTRACT_FLOOR_MODEL = "claude-opus-5-6"
BATCH_CONTRACT_HALF_FILLED_MODEL = "claude-opus-4-1"
BATCH_CONTRACT_SOURCE = "owner supplied price evidence"
BATCH_CONTRACT_DATE = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
BATCH_CONTRACT_STATES = frozenset(("published", "not_offered", "not_stated"))
BATCH_CONTRACT_RATE_FIELDS = ("batch_in", "batch_out")
BATCH_CONTRACT_NEW_MODEL = "owner-batch-state-example"
BATCH_CONTRACT_PROVIDER = "owner"
BATCH_CONTRACT_INPUT_RATE = 1
BATCH_CONTRACT_OUTPUT_RATE = 2
BATCH_CONTRACT_WORKSPACE = "workspace"
BATCH_CONTRACT_TEMP_PREFIX = "catalog-batch-state-"
BATCH_CONTRACT_AUTHORED_PROVENANCE = "author"
BATCH_CONTRACT_SOURCED_PROVENANCE = "source"
BATCH_CONTRACT_ALL_RATE_FIELDS = (*BATCH_CONTRACT_RATE_FIELDS, "batch_cached_in",
                                  "batch_cache_write", "batch_cache_write_1h",
                                  "batch_cache_write_12h")
BATCH_CONTRACT_PRINTED_CELL = "$0.13"
BATCH_CONTRACT_DISCOUNT = 0.5
BATCH_CONTRACT_UNDISCOUNTED_RATE = 0.25
BATCH_CONTRACT_OPENAI_PRINTED_MODEL = "gpt-5.4"
BATCH_CONTRACT_OPENAI_DASH_MODELS = ("gpt-4.1", "gpt-4.1-mini", "gpt-4o", "gpt-4o-mini")
BATCH_CONTRACT_OPENAI_UNLISTED_MODELS = ("gpt-5", "gpt-5-mini", "gpt-5-nano",
                                         "text-embedding-3-small", "text-embedding-3-large", "text-embedding-ada-002")
BATCH_CONTRACT_VOYAGE_RERANK_MODEL = "rerank-2.5"
BATCH_CONTRACT_KIMI_MODELS = ("kimi-k3", "kimi-k3.1-pro")


def test_every_packaged_priced_model_declares_sourced_batch_state():
    records = model_catalog.catalog_seed_document()["models"]
    missing = []
    for name, record in records.items():
        cards = [record.get("price"), *(record.get("price_intervals") or [])]
        for card in cards:
            if not card or card.get("in_") is None or card.get("out") is None:
                continue
            state = card.get("batch_state") or {}
            rate_presence = [card.get(field) is not None for field in BATCH_CONTRACT_ALL_RATE_FIELDS]
            rates_present = any(rate_presence)
            try:
                checked = datetime.date.fromisoformat(state.get("verified", ""))
            except (TypeError, ValueError):
                checked = None
            valid = (state.get("state") in BATCH_CONTRACT_STATES
                     and isinstance(state.get("source"), str) and state["source"].startswith("https://")
                     and checked is not None and checked <= datetime.datetime.now(datetime.timezone.utc).date()
                     and (state["state"] == "published") == rates_present
                     and set(state.get("rates", {})) == {field for field in BATCH_CONTRACT_ALL_RATE_FIELDS
                                                        if card.get(field) is not None}
                     and not catalog_seed_rendering.catalog_batch_state_problems(name, card))
            if not valid:
                missing.append(name)
    assert not missing, f"priced cards without a sourced, consistent Batch state: {missing}"


def test_unsourced_price_row_does_not_gain_batch_rates():
    row = {"in_": BATCH_CONTRACT_INPUT_RATE, "out": BATCH_CONTRACT_OUTPUT_RATE}
    with patch.object(model_catalog, "as_price_table", return_value={BATCH_CONTRACT_PROVIDER: {
        BATCH_CONTRACT_NEW_MODEL: row}}):
        prices, _, _ = pricing._derive_catalog_pricing_state(snapshot={})
    actual = prices[f"{BATCH_CONTRACT_PROVIDER}/{BATCH_CONTRACT_NEW_MODEL}"]
    assert all(field not in actual for field in BATCH_CONTRACT_ALL_RATE_FIELDS), actual


def test_half_filled_packaged_card_fails_by_model_name():
    record = copy.deepcopy(model_catalog.catalog_seed_document()["models"][BATCH_CONTRACT_HALF_FILLED_MODEL])
    card = record["price"]
    assert all(card.get(field) is not None for field in BATCH_CONTRACT_RATE_FIELDS)
    card.pop("batch_out")
    problems = model_catalog.validate_catalog({BATCH_CONTRACT_HALF_FILLED_MODEL: record})
    assert any(BATCH_CONTRACT_HALF_FILLED_MODEL in problem and "Batch" in problem for problem in problems), problems


def test_printed_cell_wins_over_computed_batch_discount():
    script = Path(__file__).resolve().parents[1] / "scripts/catalog/apply_batch_state_review.py"
    spec = importlib.util.spec_from_file_location("batch_review_script_under_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    card = {"in_": BATCH_CONTRACT_UNDISCOUNTED_RATE}
    review = {"printed_rates": {BATCH_CONTRACT_NEW_MODEL: {"batch_in": BATCH_CONTRACT_PRINTED_CELL}},
              "added_discount_fields": {BATCH_CONTRACT_NEW_MODEL: ["batch_in"]},
              "discounts": {BATCH_CONTRACT_PROVIDER: {"multiplier": BATCH_CONTRACT_DISCOUNT}},
              "printed_only_vendors": [BATCH_CONTRACT_PROVIDER], "absent_rate_fields": {}}
    rates, bases = module.reviewed_batch_rate_bases(card, BATCH_CONTRACT_PROVIDER,
                                                     BATCH_CONTRACT_NEW_MODEL, review)
    assert rates["batch_in"] == float(BATCH_CONTRACT_PRINTED_CELL.removeprefix("$"))
    assert bases["batch_in"] == {"kind": "printed", "cell": BATCH_CONTRACT_PRINTED_CELL}


def test_vendor_specific_batch_cells_and_absences():
    records = model_catalog.catalog_seed_document()["models"]
    printed = records[BATCH_CONTRACT_OPENAI_PRINTED_MODEL]["price"]
    assert printed["batch_cached_in"] == float(BATCH_CONTRACT_PRINTED_CELL.removeprefix("$"))
    assert printed["batch_state"]["rates"]["batch_cached_in"] == {
        "kind": "printed", "cell": BATCH_CONTRACT_PRINTED_CELL}
    for identifier in (*BATCH_CONTRACT_OPENAI_DASH_MODELS, *BATCH_CONTRACT_OPENAI_UNLISTED_MODELS):
        assert "batch_cached_in" not in records[identifier]["price"], identifier
    for identifier in BATCH_CONTRACT_OPENAI_UNLISTED_MODELS:
        card = records[identifier]["price"]
        state = card["batch_state"]
        assert state["state"] == "published" and state["support_source"].startswith("https://"), identifier
        assert card["batch_in"] == card["in_"] * BATCH_CONTRACT_DISCOUNT, identifier
        basis = state["rates"]["batch_in"]
        assert basis["kind"] == "stated_discount" and basis["base"] == "in_", identifier
        assert basis["multiplier"] == BATCH_CONTRACT_DISCOUNT, identifier
        assert basis["sentence"] and basis["source"].startswith("https://"), identifier
        assert basis["verified"] == state["verified"], identifier
        if card["out"] > 0:
            assert card["batch_out"] == card["out"] * BATCH_CONTRACT_DISCOUNT, identifier
    unsupported = records["chat-latest"]["price"]
    assert unsupported["batch_state"]["state"] == "not_offered"
    assert unsupported["batch_state"]["source"] == unsupported["batch_state"]["support_source"]
    assert not unsupported["batch_state"]["rates"]
    assert all(field not in unsupported for field in BATCH_CONTRACT_ALL_RATE_FIELDS)
    reranker = records[BATCH_CONTRACT_VOYAGE_RERANK_MODEL]["price"]
    assert reranker["batch_in"] > 0 and "batch_out" not in reranker
    for identifier in BATCH_CONTRACT_KIMI_MODELS:
        basis = records[identifier]["price"]["batch_state"]["rates"]["batch_cached_in"]
        assert basis["kind"] == "stated_discount" and basis["base"] == "cached_in", identifier


def test_review_requires_model_page_support_for_discount():
    script = Path(__file__).resolve().parents[1] / "scripts/catalog/apply_batch_state_review.py"
    spec = importlib.util.spec_from_file_location("batch_review_support_under_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    review = {"reason": "reviewed model Batch support", "printed_rates": {}, "printed_long_rates": {},
              "added_discount_fields": {BATCH_CONTRACT_NEW_MODEL: ["batch_in"]},
              "discounts": {BATCH_CONTRACT_PROVIDER: {"multiplier": BATCH_CONTRACT_DISCOUNT,
                                                     "sentence": "Batch discount"}},
              "printed_only_vendors": [], "absent_rate_fields": {},
              "withdraw_existing_batch": [], "explicit_not_offered": [],
              "exhaustive_batch_model_lists": {},
              "supported_model_pages": {BATCH_CONTRACT_NEW_MODEL: BATCH_CONTRACT_SOURCE},
              "checked_date": BATCH_CONTRACT_DATE,
              "vendor_pages": {BATCH_CONTRACT_PROVIDER: BATCH_CONTRACT_SOURCE}}
    card = {"in_": BATCH_CONTRACT_INPUT_RATE, "out": BATCH_CONTRACT_OUTPUT_RATE,
            "source": BATCH_CONTRACT_SOURCE, "verified": BATCH_CONTRACT_DATE}
    for support, expected in (("supported", "published"), ("not_offered", "not_offered"),
                              (None, "not_stated")):
        review["model_page_batch_support"] = ({BATCH_CONTRACT_NEW_MODEL: support} if support else {})
        rates, bases = module.reviewed_batch_rate_bases(card, BATCH_CONTRACT_PROVIDER,
                                                         BATCH_CONTRACT_NEW_MODEL, review)
        assert bool(rates) is (support == "supported") and bool(bases) is (support == "supported")
        document = {"models": {BATCH_CONTRACT_NEW_MODEL: {
            "id": BATCH_CONTRACT_NEW_MODEL, "provider": BATCH_CONTRACT_PROVIDER,
            "price": copy.deepcopy(card)}}}
        with tempfile.TemporaryDirectory(prefix=BATCH_CONTRACT_TEMP_PREFIX) as temporary:
            review_path = Path(temporary) / "review.json"
            review_path.write_text(json.dumps(review), encoding="utf-8")
            with patch.object(module.model_catalog, "catalog_seed_document", return_value=document), \
                    patch.object(module.model_catalog, "author_catalog_records",
                                 side_effect=lambda apply, document=document, **_: apply(document, {})):
                module.apply_batch_state_review(review_path)
        actual = document["models"][BATCH_CONTRACT_NEW_MODEL]["price"]
        assert actual["batch_state"]["state"] == expected, (support, actual)
        assert bool(actual["batch_state"]["rates"]) is (support == "supported")


def test_local_base_only_card_retains_packaged_batch_rates():
    floor = model_catalog.catalog_seed_document()["models"][BATCH_CONTRACT_FLOOR_MODEL]
    floor_card = model_catalog.price_for_date_from_record(floor)
    with tempfile.TemporaryDirectory(prefix=BATCH_CONTRACT_TEMP_PREFIX) as temporary:
        root = Path(temporary)
        with patch.object(config, "HOME", root), model_catalog.catalog_authoring_workspace(root / BATCH_CONTRACT_WORKSPACE):
            _, authored = catalog_price_authoring.set_catalog_model_price(
                BATCH_CONTRACT_FLOOR_MODEL, input=floor_card["in_"], output=floor_card["out"],
                source=BATCH_CONTRACT_SOURCE, verified=BATCH_CONTRACT_DATE)
            result = model_catalog.model_price(BATCH_CONTRACT_FLOOR_MODEL)
            for field in BATCH_CONTRACT_RATE_FIELDS:
                assert result[field] == floor_card[field], (field, result)
            assert result["batch_state"]["state"] == "published", result
            assert authored["batch_state"]["state"] == "published", authored


def test_seed_renderer_refuses_new_priced_card_without_batch_state():
    record = {"id": BATCH_CONTRACT_NEW_MODEL, "provider": BATCH_CONTRACT_PROVIDER, "price": {
        "in_": BATCH_CONTRACT_INPUT_RATE, "out": BATCH_CONTRACT_OUTPUT_RATE,
        "source": BATCH_CONTRACT_SOURCE, "verified": BATCH_CONTRACT_DATE}}
    try:
        render_catalog_seed({"models": {record["id"]: record}}, "",
                            provenance_authored=BATCH_CONTRACT_AUTHORED_PROVENANCE,
                            provenance_sourced=BATCH_CONTRACT_SOURCED_PROVENANCE)
    except ValueError as error:
        assert record["id"] in str(error) and "Batch" in str(error), error
    else:
        raise AssertionError("seed renderer accepted a priced card without Batch state")


def test_hand_added_card_reports_not_stated_on_models_view():
    with tempfile.TemporaryDirectory(prefix=BATCH_CONTRACT_TEMP_PREFIX) as temporary:
        root = Path(temporary)
        with patch.object(config, "HOME", root), model_catalog.catalog_authoring_workspace(root / BATCH_CONTRACT_WORKSPACE):
            _, authored = catalog_price_authoring.set_catalog_model_price(
                BATCH_CONTRACT_NEW_MODEL, input=BATCH_CONTRACT_INPUT_RATE,
                output=BATCH_CONTRACT_OUTPUT_RATE, provider=BATCH_CONTRACT_PROVIDER,
                source=BATCH_CONTRACT_SOURCE, verified=BATCH_CONTRACT_DATE)
            assert authored["batch_state"]["state"] == "not_stated", authored
            assert "not stated" in authored["batch_notice"], authored
            models = mcp_server.capability_models_operation({})["models"]
            matches = [row for row in models if row["model"] == BATCH_CONTRACT_NEW_MODEL]
            assert len(matches) == 1 and matches[0]["batch_state"]["state"] == "not_stated", matches


if __name__ == "__main__":
    raise SystemExit(run_pytest_style(globals()))
