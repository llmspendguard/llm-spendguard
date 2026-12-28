"""Offline checks for strict request pricing and its fail-closed boundaries."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-request-billed-bound-")
import copy
import json
from unittest.mock import patch

from spendguard.store.reference_data import request_billed_bound as bound


_TEST_MODEL = "test-model"
_TEST_PROVIDER = "anthropic"
_TEST_CAP = 64
_TEST_RATES = {"provider": _TEST_PROVIDER, "in_": 1, "out": 2, "cached_in": 1}
_TEST_REQUEST = {"model": _TEST_MODEL, "messages": [{"role": "user", "content": "hello"}],
                 "max_tokens": _TEST_CAP}


def test_bound_refusals_and_complete_content():
    with patch.object(bound.pricing, "price", return_value=_TEST_RATES):
        priced = bound.strict_request_billed_bound(_TEST_MODEL, _TEST_PROVIDER, _TEST_REQUEST)
        input_bytes = len(json.dumps(_TEST_REQUEST, ensure_ascii=False, separators=(",", ":")).encode())
        expected = (input_bytes * bound.pricing.CACHE_WRITE_1H_MULTIPLIER * _TEST_RATES["in_"]
                    + _TEST_CAP * _TEST_RATES["out"]) / bound.pricing.ONE_MILLION
        assert priced > expected
        longer = copy.deepcopy(_TEST_REQUEST)
        longer["messages"][0]["content"] += "é"
        assert bound.strict_request_billed_bound(_TEST_MODEL, _TEST_PROVIDER, longer) > priced
        cases = [
            (_TEST_PROVIDER, {**_TEST_REQUEST, "max_tokens": None}, "missing_output_cap"),
            ("unverified-provider", _TEST_REQUEST, "reasoning_outside_cap"),
            (_TEST_PROVIDER, {**_TEST_REQUEST, "messages": [{"content": [{"type": "image"}]}]},
             "unsupported_content"),
            (_TEST_PROVIDER, {**_TEST_REQUEST, "tools": [{"type": "web_search"}]}, "unsupported_content"),
            (_TEST_PROVIDER, {**_TEST_REQUEST, "n": 2}, "unsupported_content"),
        ]
        for provider, request, reason in cases:
            try:
                bound.strict_request_billed_bound(_TEST_MODEL, provider, request)
            except bound.UnboundedRequestCost as exc:
                assert exc.reason == reason
            else:
                raise AssertionError(f"Expected refusal: {reason}")
    with patch.object(bound.pricing, "price", side_effect=bound.pricing.PriceUnknownError("missing")):
        try:
            bound.strict_request_billed_bound(_TEST_MODEL, _TEST_PROVIDER, _TEST_REQUEST)
        except bound.UnboundedRequestCost as exc:
            assert exc.reason == "unknown_price"
        else:
            raise AssertionError("Expected unknown price refusal")


def test_structured_output_vendor_prompt_is_bounded_by_context_window():
    from spendguard.generate.execution.schema import json_schema_request
    from spendguard.store.reference_data import model_catalog

    model = "claude-opus-5-6"
    request = {"model": model, "messages": [{"role": "user", "content": "hello"}], "max_tokens": 128_000}
    request.update(json_schema_request("anthropic", {"type": "object", "properties": {
        "answer": {"type": "string"}}, "required": ["answer"]}, model=model))
    dollars = bound.strict_request_billed_bound(model, "anthropic", request)
    rates = bound.pricing.price(model, provider="anthropic")
    window = model_catalog.context_window(model)
    upper_input = window * max(rates["in_"], rates["cached_in"], rates["cache_write_1h"])
    upper_output = request["max_tokens"] * rates["out"]
    assert dollars > (upper_input + upper_output) / bound.pricing.ONE_MILLION


def test_catalog_long_context_rate_applies_to_entire_request():
    model = "claude-haiku-5-5"
    rates = bound.pricing.price(model, provider="anthropic")
    tier = rates["long_context"]
    threshold = tier["threshold_prompt_tokens"]
    below = bound.pricing.realtime_cost(model, threshold, 1, provider="anthropic")
    above = bound.pricing.realtime_cost(model, threshold + 1, 1, provider="anthropic")
    assert below == (threshold * rates["in_"] + rates["out"]) / bound.pricing.ONE_MILLION
    assert above == ((threshold + 1) * tier["in_"] + tier["out"]) / bound.pricing.ONE_MILLION


if __name__ == "__main__":
    test_bound_refusals_and_complete_content()
    test_structured_output_vendor_prompt_is_bounded_by_context_window()
    test_catalog_long_context_rate_applies_to_entire_request()
    print("PASS strict request billed bound")
