"""Prompt-length tier pricing is applied to each request, including strict bounds."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from unittest.mock import patch
import json
import math
import sys
from pathlib import Path

from spendguard.store.reference_data import model_catalog, pricing, request_billed_bound


LONG_PROMPT_TEST_THRESHOLD = 100
LONG_PROMPT_TEST_INPUT = 1
LONG_PROMPT_TEST_OUTPUT = 2
LONG_PROMPT_TEST_CACHED = 0.1
LONG_PROMPT_TEST_WRITE = 1.25
LONG_PROMPT_TEST_WRITE_1H = 2
LONG_PROMPT_TEST_WRITE_12H = 3
LONG_PROMPT_TEST_BATCH_INPUT = 0.5
LONG_PROMPT_TEST_BATCH_OUTPUT = 1
LONG_PROMPT_TEST_BATCH_CACHED = 0.05
LONG_PROMPT_TEST_HIGH_MULTIPLIER = 5
LONG_PROMPT_TEST_PROVIDERS = ("anthropic", "openai", "xai", "gemini", "qwen")
LONG_PROMPT_CATALOG_PROVIDERS = ("openai", "xai", "gemini", "qwen")
LONG_PROMPT_TEST_MODEL = "long-prompt-fixture"
LONG_PROMPT_OFFICIAL_EXPECTATIONS = Path(__file__).with_name("fixtures") / "catalog_long_prompt_official_expectations.json"
LONG_PROMPT_IMPORTER_DIRECTORY = Path(__file__).resolve().parents[1] / "scripts"
SAVED_LONG_PROMPT_BASE_MULTIPLIER = 1.75
SAVED_LONG_PROMPT_OVERRIDE_MULTIPLIER = 3
SAVED_LONG_PROMPT_REGRESSION_MODEL = "gpt-6-sol"
SAVED_LONG_PROMPT_REGRESSION_INPUT_RATE = 7.0


def test_long_prompt_tiers_per_request():
    for provider in LONG_PROMPT_TEST_PROVIDERS:
        card = {
            "provider": provider,
            "in_": LONG_PROMPT_TEST_INPUT,
            "out": LONG_PROMPT_TEST_OUTPUT,
            "cached_in": LONG_PROMPT_TEST_CACHED,
            "cache_write": LONG_PROMPT_TEST_WRITE,
            "cache_write_1h": LONG_PROMPT_TEST_WRITE_1H,
            "cache_write_12h": LONG_PROMPT_TEST_WRITE_12H,
            "batch_in": LONG_PROMPT_TEST_BATCH_INPUT,
            "batch_out": LONG_PROMPT_TEST_BATCH_OUTPUT,
            "batch_cached_in": LONG_PROMPT_TEST_BATCH_CACHED,
            "batch_cache_write": LONG_PROMPT_TEST_WRITE,
            "batch_cache_write_1h": LONG_PROMPT_TEST_WRITE_1H,
            "batch_cache_write_12h": LONG_PROMPT_TEST_WRITE_12H,
            "long_prompt": {
                "threshold_prompt_tokens": LONG_PROMPT_TEST_THRESHOLD,
                "counts": "input_and_cache_creation",
                "rates": {
                    "in_": LONG_PROMPT_TEST_INPUT * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "out": LONG_PROMPT_TEST_OUTPUT * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "cached_in": LONG_PROMPT_TEST_CACHED * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "cache_write": LONG_PROMPT_TEST_WRITE * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "cache_write_1h": LONG_PROMPT_TEST_WRITE_1H * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "cache_write_12h": LONG_PROMPT_TEST_WRITE_12H * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "batch_in": LONG_PROMPT_TEST_BATCH_INPUT * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "batch_out": LONG_PROMPT_TEST_BATCH_OUTPUT * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "batch_cached_in": LONG_PROMPT_TEST_BATCH_CACHED * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "batch_cache_write": LONG_PROMPT_TEST_WRITE * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "batch_cache_write_1h": LONG_PROMPT_TEST_WRITE_1H * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "batch_cache_write_12h": LONG_PROMPT_TEST_WRITE_12H * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                },
                "source": "fixture source",
                "verified": "2026-12-28",
            },
        }
        for batch in (False, True):
            for prompt in (LONG_PROMPT_TEST_THRESHOLD - 1, LONG_PROMPT_TEST_THRESHOLD,
                           LONG_PROMPT_TEST_THRESHOLD + 1):
                actual = pricing.price_card_token_cost(card, prompt, 3, prompt // 2, batch,
                                                       cache_creation_tok=1)
                high = prompt + 1 > LONG_PROMPT_TEST_THRESHOLD
                rates = card["long_prompt"]["rates"] if high else card
                input_rate = rates["batch_in"] if batch else rates["in_"]
                output_rate = rates["batch_out"] if batch else rates["out"]
                cached_rate = rates["batch_cached_in"] if batch else rates["cached_in"]
                expected = ((prompt - prompt // 2) * input_rate + (prompt // 2) * cached_rate
                            + 3 * output_rate + rates["cache_write"]) / pricing.ONE_MILLION
                assert actual == expected, (provider, batch, prompt, actual, expected)
                with_long_writes = pricing.price_card_token_cost(
                    card, prompt, 3, prompt // 2, batch,
                    cache_creation_1h_tok=1, cache_creation_12h_tok=1)
                long_write_rates = pricing.price_card_rates_for_prompt(card, prompt, 2)
                expected_long_writes = (
                    (prompt - prompt // 2) * (long_write_rates["batch_in"] if batch else long_write_rates["in_"])
                    + (prompt // 2) * (long_write_rates["batch_cached_in"] if batch else long_write_rates["cached_in"])
                    + 3 * (long_write_rates["batch_out"] if batch else long_write_rates["out"])
                    + long_write_rates["cache_write_1h"] + long_write_rates["cache_write_12h"]
                ) / pricing.ONE_MILLION
                assert with_long_writes == expected_long_writes
        with patch.object(pricing, "price", return_value=card):
            per_call = pricing.price_card_token_cost(card, LONG_PROMPT_TEST_THRESHOLD - 1, 3, 0, True)
            assert pricing.estimate(LONG_PROMPT_TEST_MODEL, 2, LONG_PROMPT_TEST_THRESHOLD - 1, 3) == 2 * per_call


def test_strict_bound_uses_high_tier_when_possible():
    card = {
        "provider": "anthropic", "in_": 1, "out": 2, "cached_in": 0.1,
        "long_prompt": {"threshold_prompt_tokens": 1, "counts": "input_and_cache_creation",
                        "rates": {"in_": 5, "out": 10, "cached_in": 0.5,
                                  "cache_write": 12.5},
                        "source": "fixture source", "verified": "2026-12-28"},
    }
    request = {"model": LONG_PROMPT_TEST_MODEL,
               "messages": [{"role": "user", "content": "hello"}], "max_tokens": 4}
    with patch.object(request_billed_bound.pricing, "price", return_value=card):
        upper = request_billed_bound.strict_request_billed_bound(
            LONG_PROMPT_TEST_MODEL, "anthropic", request)
    input_bound = len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode())
    assert upper >= (input_bound * 12.5 + 4 * 10) / pricing.ONE_MILLION


def test_long_prompt_inclusive_threshold():
    card = {"in_": 1, "out": 2, "long_prompt": {
        "threshold_prompt_tokens": LONG_PROMPT_TEST_THRESHOLD,
        "threshold_inclusive": True, "counts": "input_and_cache_creation",
        "rates": {"in_": 5, "out": 10}}}
    assert pricing.price_card_rates_for_prompt(card, LONG_PROMPT_TEST_THRESHOLD)["in_"] == 5
    assert pricing.price_card_rates_for_prompt(card, LONG_PROMPT_TEST_THRESHOLD - 1)["in_"] == 1


def test_catalog_long_prompt_boundaries():
    catalog_rates = model_catalog.as_price_table()
    for provider in LONG_PROMPT_CATALOG_PROVIDERS:
        tier_cards = [(model, card) for model, card in catalog_rates[provider].items()
                      if card.get("long_prompt")]
        assert tier_cards, provider
        for model, card in tier_cards:
            tier = card["long_prompt"]
            threshold = tier["threshold_prompt_tokens"]
            for prompt in (threshold - 1, threshold, threshold + 1):
                high = prompt > threshold or (prompt == threshold and tier.get("threshold_inclusive"))
                rates = tier["rates"] if high else card
                for batch in (False, True):
                    input_key = "batch_in" if batch else "in_"
                    output_key = "batch_out" if batch else "out"
                    if input_key not in rates or output_key not in rates:
                        continue
                    expected = (prompt * rates[input_key] + rates[output_key]) / pricing.ONE_MILLION
                    actual = (pricing.batch_cost(model, prompt, 1, provider=provider) if batch else
                              pricing.realtime_cost(model, prompt, 1, provider=provider))
                    assert actual == expected, (provider, model, batch, prompt, actual, expected)


def test_saved_base_rescales_every_shipped_long_prompt_card_at_its_boundary():
    catalog = model_catalog.catalog_seed_document(read_only=True)["models"]
    tested = 0
    for identifier, record in catalog.items():
        cards = [record.get("price"), *(record.get("price_intervals") or [])]
        for shipped in cards:
            if not isinstance(shipped, dict) or not shipped.get("long_prompt"):
                continue
            saved = {field: shipped[field] * SAVED_LONG_PROMPT_BASE_MULTIPLIER
                     for field in model_catalog.CATALOG_PRICE_RATE_FIELDS if shipped.get(field) is not None}
            saved.update(source="saved price fixture", verified=shipped.get("verified") or record["as_of"])
            floor = {"id": identifier, "provider": record["provider"], "price": shipped}
            overlay = {"id": identifier, "provider": record["provider"], "price": saved}
            merged = model_catalog._layer_catalog_overlay_record(floor, overlay)
            card = merged["price"]
            assert "estimated" in card["long_prompt"]["source"], identifier
            for rate_class, shipped_long_rate in shipped["long_prompt"]["rates"].items():
                if shipped.get(rate_class):
                    assert math.isclose(card["long_prompt"]["rates"][rate_class],
                                        shipped_long_rate * SAVED_LONG_PROMPT_BASE_MULTIPLIER), (identifier, rate_class)
            threshold = shipped["long_prompt"]["threshold_prompt_tokens"]
            with patch.object(model_catalog, "_load_records", return_value={identifier: merged}):
                for input_tokens in (threshold - 1, threshold + 1):
                    high = input_tokens > threshold
                    for batch, input_field in ((False, "in_"), (True, "batch_in")):
                        if card.get(input_field) is None:
                            continue
                        if high and input_field in card["long_prompt"].get("not_offered_rate_classes", ()):
                            continue
                        expected_rate = (card["long_prompt"]["rates"].get(input_field, card[input_field])
                                         if high else card[input_field])
                        actual = (pricing.batch_cost if batch else pricing.realtime_cost)(
                            identifier, input_tokens, 0, provider=record["provider"])
                        assert math.isclose(actual, input_tokens * expected_rate / pricing.ONE_MILLION), (
                            identifier, batch, input_tokens, actual)
            own = {**saved, "long_prompt": {**shipped["long_prompt"],
                   "rates": {field: value * SAVED_LONG_PROMPT_OVERRIDE_MULTIPLIER
                             for field, value in shipped["long_prompt"]["rates"].items()},
                   "source": saved["source"]}}
            own_card = model_catalog._layer_catalog_overlay_record(floor, {**overlay, "price": own})["price"]
            assert own_card["long_prompt"] == own["long_prompt"], identifier
            tested += 1
    assert tested


def test_saved_catalog_card_prices_its_own_base_and_scaled_long_tier():
    identifier = SAVED_LONG_PROMPT_REGRESSION_MODEL
    shipped = model_catalog.catalog_seed_document(read_only=True)["models"][identifier]
    threshold = shipped["price"]["long_prompt"]["threshold_prompt_tokens"]
    saved_rate = SAVED_LONG_PROMPT_REGRESSION_INPUT_RATE
    saved = {"provider": shipped["provider"], "price": {
        "in_": saved_rate, "out": shipped["price"]["out"],
        "source": "saved card fixture", "verified": shipped["price"]["verified"]}}
    overlay_path = Path(model_catalog._overlay_path())
    overlay_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        overlay_path.write_text(json.dumps({"models": {identifier: saved}}))
        assert model_catalog.model_record(identifier)["price"]["in_"] == saved_rate, model_catalog.model_record(identifier)["price"]
        short_cost = pricing.realtime_cost(identifier, threshold - 1, 0)
        assert math.isclose(short_cost, (threshold - 1) * saved_rate / pricing.ONE_MILLION), short_cost
        shipped_ratio = shipped["price"]["long_prompt"]["rates"]["in_"] / shipped["price"]["in_"]
        assert math.isclose(pricing.realtime_cost(identifier, threshold + 1, 0),
                            (threshold + 1) * saved_rate * shipped_ratio / pricing.ONE_MILLION)
    finally:
        overlay_path.unlink()


def test_packaged_catalog_covers_published_long_prompt_rates():
    documented = json.loads(LONG_PROMPT_OFFICIAL_EXPECTATIONS.read_text())
    catalog = model_catalog.catalog_seed_document()["models"]
    for identifier in documented["premium_models"]:
        card = catalog[identifier]["price"]
        assert card.get("long_prompt"), identifier
        assert card["long_prompt"]["rates"]["in_"] > card["in_"], identifier
    for identifier, record in catalog.items():
        if record["provider"] not in documented["providers"] or not record.get("price"):
            continue
        card = record["price"]
        tier = card.get("long_prompt")
        if tier is None:
            continue
        for rate_class in ("in_", "out", "cached_in", "cache_write", "cache_write_1h",
                           "cache_write_12h", "batch_in", "batch_out", "batch_cached_in",
                           "batch_cache_write", "batch_cache_write_1h",
                           "batch_cache_write_12h"):
            if rate_class in card and rate_class not in tier.get("not_offered_rate_classes", ()):
                assert rate_class in tier["rates"], (identifier, rate_class)


def test_importer_reports_dropped_source_price_fields():
    sys.path.insert(0, str(LONG_PROMPT_IMPORTER_DIRECTORY))
    try:
        from catalog_load_official_facts import (catalog_assert_declared_rates_reached_card,
                                                 catalog_fact_declared_rate_fields,
                                                 catalog_reviewed_price_dict_rates)
    finally:
        sys.path.remove(str(LONG_PROMPT_IMPORTER_DIRECTORY))
    source = {"input": LONG_PROMPT_TEST_INPUT,
              "cache_write_rates": {"30m": LONG_PROMPT_TEST_WRITE,
                                    "12h": LONG_PROMPT_TEST_WRITE_12H}}
    declared = catalog_fact_declared_rate_fields(source)
    assert declared == {"in_": LONG_PROMPT_TEST_INPUT,
                        "cache_write": LONG_PROMPT_TEST_WRITE,
                        "cache_write_12h": LONG_PROMPT_TEST_WRITE_12H}
    try:
        catalog_assert_declared_rates_reached_card(
            LONG_PROMPT_TEST_MODEL, declared,
            {"in_": LONG_PROMPT_TEST_INPUT}, "base")
    except ValueError as error:
        assert "cache_write" in str(error)
        assert "cache_write_12h" in str(error)
    else:
        raise AssertionError("Missing source rates were not reported")
    reviewed = catalog_reviewed_price_dict_rates({
        "input": LONG_PROMPT_TEST_INPUT,
        "explicit_cache_read": LONG_PROMPT_TEST_WRITE,
        "implicit_cached_input": LONG_PROMPT_TEST_WRITE_12H,
    })
    assert reviewed == {"in_": LONG_PROMPT_TEST_INPUT,
                        "cached_in": LONG_PROMPT_TEST_WRITE}
    try:
        catalog_assert_declared_rates_reached_card(
            LONG_PROMPT_TEST_MODEL, reviewed, {"in_": LONG_PROMPT_TEST_INPUT}, "reviewed price")
    except ValueError as error:
        assert "cached_in" in str(error)
    else:
        raise AssertionError("Reviewed price rates were not reported")


def test_unpriced_catalog_records_explain_official_gap():
    documented = json.loads(LONG_PROMPT_OFFICIAL_EXPECTATIONS.read_text())
    catalog = model_catalog.catalog_seed_document()["models"]
    for identifier in documented["unpriced_models"]:
        record = catalog[identifier]
        assert record["price"] is None
        assert "No official token price was established" in record["price_error"]
        assert record["as_of"] in record["price_error"]


if __name__ == "__main__":
    test_long_prompt_tiers_per_request()
    test_strict_bound_uses_high_tier_when_possible()
    test_long_prompt_inclusive_threshold()
    test_catalog_long_prompt_boundaries()
    test_saved_base_rescales_every_shipped_long_prompt_card_at_its_boundary()
    test_saved_catalog_card_prices_its_own_base_and_scaled_long_tier()
    test_packaged_catalog_covers_published_long_prompt_rates()
    test_importer_reports_dropped_source_price_fields()
    test_unpriced_catalog_records_explain_official_gap()
