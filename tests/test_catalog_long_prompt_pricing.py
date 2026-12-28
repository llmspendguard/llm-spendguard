"""Prompt-length tier pricing is applied to each request, including strict bounds."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from unittest.mock import patch
import json

from spendguard.store.reference_data import pricing, request_billed_bound


LONG_PROMPT_TEST_THRESHOLD = 100
LONG_PROMPT_TEST_INPUT = 1
LONG_PROMPT_TEST_OUTPUT = 2
LONG_PROMPT_TEST_CACHED = 0.1
LONG_PROMPT_TEST_WRITE = 1.25
LONG_PROMPT_TEST_BATCH_INPUT = 0.5
LONG_PROMPT_TEST_BATCH_OUTPUT = 1
LONG_PROMPT_TEST_BATCH_CACHED = 0.05
LONG_PROMPT_TEST_HIGH_MULTIPLIER = 5
LONG_PROMPT_TEST_PROVIDERS = ("anthropic", "openai", "xai", "gemini", "qwen")
LONG_PROMPT_TEST_MODEL = "long-prompt-fixture"


def test_long_prompt_tiers_per_request():
    for provider in LONG_PROMPT_TEST_PROVIDERS:
        card = {
            "provider": provider,
            "in_": LONG_PROMPT_TEST_INPUT,
            "out": LONG_PROMPT_TEST_OUTPUT,
            "cached_in": LONG_PROMPT_TEST_CACHED,
            "cache_write": LONG_PROMPT_TEST_WRITE,
            "batch_in": LONG_PROMPT_TEST_BATCH_INPUT,
            "batch_out": LONG_PROMPT_TEST_BATCH_OUTPUT,
            "batch_cached_in": LONG_PROMPT_TEST_BATCH_CACHED,
            "long_prompt": {
                "threshold_prompt_tokens": LONG_PROMPT_TEST_THRESHOLD,
                "counts": "input_and_cache_creation",
                "rates": {
                    "in_": LONG_PROMPT_TEST_INPUT * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "out": LONG_PROMPT_TEST_OUTPUT * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "cached_in": LONG_PROMPT_TEST_CACHED * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "cache_write": LONG_PROMPT_TEST_WRITE * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "batch_in": LONG_PROMPT_TEST_BATCH_INPUT * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "batch_out": LONG_PROMPT_TEST_BATCH_OUTPUT * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
                    "batch_cached_in": LONG_PROMPT_TEST_BATCH_CACHED * LONG_PROMPT_TEST_HIGH_MULTIPLIER,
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


if __name__ == "__main__":
    test_long_prompt_tiers_per_request()
    test_strict_bound_uses_high_tier_when_possible()
