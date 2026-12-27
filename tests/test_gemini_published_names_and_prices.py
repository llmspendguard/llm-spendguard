"""Offline proofs of the Google model and pricing facts verified for this catalog update."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from unittest.mock import patch
import sqlite3

from spendguard.generate.execution import adapters, providers, vendor_call
from spendguard.store.call_corpus import calls
from spendguard.store.reference_data import model_catalog, pricing, reference_data_accessors

MODEL_SOURCE = "https://aistudio.google.com/docs/models"
PRICE_SOURCE = "https://aistudio.google.com/docs/pricing"
FLASH = "gemini-3.8-flash"
HELIUM = "gemini-helium"
HELIUM_ALTERNATE = "gemini-4-helium"
NEON = "gemini-4-neon"
NEON_PRIOR_VERIFICATION = "2026-12-11"
FLASH_REPRICE = "2027-01-01"
GEMINI_CACHE_WRITE_START = "2027-01-12"
VERIFIED_DATE = "2026-12-27"
FLASH_OLD_PRICE_LAST_DAY = "2026-12-31"
GEMINI_CACHE_WRITE_PRIOR_DAY = "2027-01-11"
GEMINI_CACHE_WRITE_MULTIPLIER = 1.25
GEMINI_CONTEXT_TOKENS = 1048576
GEMINI_FOUR_OUTPUT_TOKENS = 65536
HYDROGEN = "gemini-4-hydrogen"
ONE_MILLION = pricing.ONE_MILLION
PUBLISHED_PRICES = {
    NEON: (3.00, 15.00, 0.15, 1.50, 7.50, 0.075),
    "gemini-4-carbon": (4.00, 20.00, 0.20, 2.00, 10.00, 0.10),
    HELIUM: (1.50, 7.50, 0.075, 0.75, 3.75, 0.0375),
    HYDROGEN: (1.50, 7.50, 0.075, 0.75, 3.75, 0.0375),
}
FLASH_OLD_PRICES = (0.75, 3.75, 0.075, 0.375, 1.875, 0.0375)
FLASH_NEW_PRICES = (1.50, 7.50, 0.15, 0.75, 3.75, 0.075)
PRICE_FIELDS = ("in_", "out", "cached_in", "batch_in", "batch_out", "batch_cached_in")


def test_gemini_verified_helium_is_one_model_with_two_spellings():
    records = model_catalog.catalog_seed_document()["models"]
    assert HELIUM_ALTERNATE not in records
    record = records[HELIUM]
    assert HELIUM_ALTERNATE in record["aliases"]
    assert record["metered_id"] == HELIUM
    assert model_catalog.model_record(HELIUM_ALTERNATE)["id"] == HELIUM
    assert providers.metered_fallback_id("gemini", f"{HELIUM}-high") == (HELIUM, "high")
    assert providers.metered_fallback_id("gemini", HELIUM_ALTERNATE) == (HELIUM, None)
    assert pricing.price(HELIUM_ALTERNATE) == pricing.price(HELIUM)
    assert MODEL_SOURCE in record["capabilities"]["aliases_exempt_reason"]


def test_gemini_flash_successor_is_plan_only_and_metered_flash_stays_flash():
    record = model_catalog.catalog_seed_document()["models"][FLASH]
    assert record["successor"]["id"] == HELIUM
    assert record["successor"]["scope"] == "plan_lane"
    assert model_catalog.validate_catalog() == []
    assert record["successor"]["decided"] == VERIFIED_DATE
    assert MODEL_SOURCE in record["successor"]["basis"]
    assert "Google names no replacement" in record["successor"]["basis"]
    with (patch.object(reference_data_accessors, "resolve_lane_listing_model_ids",
                       return_value=[f"{HELIUM}-high"]),
          patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[]),
          patch.object(reference_data_accessors, "resolve_lane_model_for_tier", return_value=None)):
        chosen, notice = vendor_call.resolve_unserved_model(
            "gemini", f"{FLASH}-high", reason="not_served_on_lane", target_lane="gemini")
    assert chosen == f"{HELIUM}-high" and notice["model_used"] == chosen
    assert providers.metered_fallback_id("gemini", f"{FLASH}-high") == (FLASH, "high")
    assert record["metered_id"] == FLASH
    assert record.get("retired_alias_of") is None
    sent = []
    def fake_metered(model, *args, **kwargs):
        sent.append(model)
        return {"provider": "gemini", "model": FLASH, "text": "offline", "in_tok": 1,
                "out_tok": 1, "cost": 0.0, "finish_reason": "stop", "executor": "api", "error": None}
    with (patch.object(adapters, "_call_once", side_effect=fake_metered),
          patch.object(vendor_call, "served_check", return_value="served"),
          patch.object(reference_data_accessors, "resolve_live_model_ids", return_value=[FLASH])):
        result = adapters.call(f"gemini:{FLASH}", "offline", metered_only=True,
                               no_substitution=True, retries=0, intent="offline-catalog-check")
    assert result.get("error") is None
    assert sent == [f"gemini:{FLASH}"]


def test_gemini_published_prices_context_and_output_limits():
    records = model_catalog.catalog_seed_document()["models"]
    for model_id, expected in PUBLISHED_PRICES.items():
        record = records[model_id]
        card = model_catalog.price_for_date_from_record(record, VERIFIED_DATE)
        assert tuple(card[field] for field in PRICE_FIELDS) == expected, model_id
        assert card["source"] == PRICE_SOURCE
        assert record["context_window"]["value"] == GEMINI_CONTEXT_TOKENS
        assert record["context_window"]["source"] == MODEL_SOURCE
        if model_id != HYDROGEN:
            assert record["output_ceiling"]["value"] == GEMINI_FOUR_OUTPUT_TOKENS
            assert record["output_ceiling"]["source"] == MODEL_SOURCE
        else:
            assert "output_ceiling" not in record


def test_gemini_flash_dated_prices_use_call_date():
    for day, expected in ((FLASH_OLD_PRICE_LAST_DAY, FLASH_OLD_PRICES),
                          (FLASH_REPRICE, FLASH_NEW_PRICES)):
        card = pricing.price(FLASH, as_of=day)
        assert tuple(card[field] for field in PRICE_FIELDS) == expected
        assert card["_source"] == PRICE_SOURCE
    previous_neon_card = pricing.price(NEON, as_of=NEON_PRIOR_VERIFICATION)
    assert (previous_neon_card["in_"], previous_neon_card["out"]) == PUBLISHED_PRICES[NEON][:2]


def test_gemini_four_cache_write_rate_starts_on_published_date():
    for model_id, expected in PUBLISHED_PRICES.items():
        earlier = pricing.price(model_id, as_of=GEMINI_CACHE_WRITE_PRIOR_DAY)
        later = pricing.price(model_id, as_of=GEMINI_CACHE_WRITE_START)
        assert earlier.get("cache_write") is None
        estimated = pricing.price_card_token_cost(earlier, 0, 0, 0, False, ONE_MILLION)
        assert estimated == expected[0] * pricing.CACHE_WRITE_5M_MULTIPLIER
        assert later["cache_write"] == expected[0] * GEMINI_CACHE_WRITE_MULTIPLIER
        assert pricing.price_card_token_cost(later, 0, 0, 0, False, ONE_MILLION) == later["cache_write"]


def test_gemini_cache_write_rate_stamps_from_call_date():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE calls (id TEXT, rate_in REAL, rate_out REAL, cache_read_rate REAL, cache_write_rate REAL)")
    for day in (GEMINI_CACHE_WRITE_PRIOR_DAY, GEMINI_CACHE_WRITE_START):
        connection.execute("INSERT INTO calls (id) VALUES (?)", (day,))
        calls._stamp_call_price_rates(connection, day, HELIUM, "realtime", day)
    before, after = connection.execute("SELECT cache_write_rate FROM calls ORDER BY id").fetchall()
    assert before[0] is None
    assert after[0] == PUBLISHED_PRICES[HELIUM][0] * GEMINI_CACHE_WRITE_MULTIPLIER


if __name__ == "__main__":
    test_gemini_verified_helium_is_one_model_with_two_spellings()
    test_gemini_flash_successor_is_plan_only_and_metered_flash_stays_flash()
    test_gemini_published_prices_context_and_output_limits()
    test_gemini_flash_dated_prices_use_call_date()
    test_gemini_four_cache_write_rate_starts_on_published_date()
    test_gemini_cache_write_rate_stamps_from_call_date()
