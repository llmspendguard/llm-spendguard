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
        expected = (input_bytes * _TEST_RATES["in_"]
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
        estimated, basis = bound.strict_request_billed_bound(
            _TEST_MODEL, _TEST_PROVIDER, _TEST_REQUEST, with_basis=True)
        assert estimated > 0
        assert "estimated price" in basis and _TEST_PROVIDER in basis


def test_structured_output_vendor_prompt_uses_measured_allowance():
    from spendguard.generate.execution.schema import json_schema_request
    from spendguard.store.reference_data import model_catalog

    model = "claude-opus-5-6"
    request = {"model": model, "messages": [{"role": "user", "content": "hello"}], "max_tokens": 128_000}
    request.update(json_schema_request("anthropic", {"type": "object", "additionalProperties": False,
                                              "properties": {
        "answer": {"type": "string"}}, "required": ["answer"]}, model=model))
    dollars = bound.strict_request_billed_bound(model, "anthropic", request)
    rates = bound.pricing.price(model, provider="anthropic")
    serialized = len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode())
    allowance = model_catalog.ANTHROPIC_FORMAT_PROMPT_ALLOWANCE_TOKENS
    upper_input = (serialized + allowance) * rates["in_"]
    upper_output = request["max_tokens"] * rates["out"]
    assert dollars >= (upper_input + upper_output) / bound.pricing.ONE_MILLION
    assert dollars < (upper_input + upper_output + rates["in_"]) / bound.pricing.ONE_MILLION


def test_explicit_one_hour_cache_uses_one_hour_rate():
    model = "claude-opus-5-6"
    request = {"model": model, "messages": [{"role": "user", "content": "hello"}],
               "system": [{"type": "text", "text": "context", "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
               "max_tokens": _TEST_CAP}
    rates = bound.pricing.price(model, provider="anthropic")
    size = len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode())
    expected = (size * rates["cache_write_1h"] + _TEST_CAP * rates["out"]) / bound.pricing.ONE_MILLION
    assert bound.strict_request_billed_bound(model, "anthropic", request) >= expected
    plain = {**request, "system": "context"}
    assert bound.strict_request_billed_bound(model, "anthropic", plain) < expected


def test_eval_one_line_bound_stays_near_main():
    from spendguard.manage.admission.billed_ceiling_door import plan_actual_eval_billed
    bar = "Return a valid grade."
    sample = [{"input": "one line", "output": "one line"}]
    for model in ("claude-opus-5-5", "claude-opus-5-6"):
        result = plan_actual_eval_billed(bar, sample, model)
        assert result["reason"] is None, result
        assert result["strict"] <= 2.5791, result


def test_catalog_long_context_rate_applies_to_entire_request():
    model = "claude-haiku-5-5"
    rates = bound.pricing.price(model, provider="anthropic")
    tier = rates["long_prompt"]["rates"]
    threshold = rates["long_prompt"]["threshold_prompt_tokens"]
    below = bound.pricing.realtime_cost(model, threshold, 1, provider="anthropic")
    above = bound.pricing.realtime_cost(model, threshold + 1, 1, provider="anthropic")
    assert below == (threshold * rates["in_"] + rates["out"]) / bound.pricing.ONE_MILLION
    assert above == ((threshold + 1) * tier["in_"] + tier["out"]) / bound.pricing.ONE_MILLION


def test_openai_implicit_write_lifetime_and_explicit_no_breakpoint():
    model = "gpt-5.6-sol"
    rates = bound.pricing.price(model, provider="openai")
    request = {"model": model, "messages": [{"role": "user", "content": "hello"}],
               "max_completion_tokens": _TEST_CAP}
    def billed_for(request_shape, input_rate):
        size = len(json.dumps(request_shape, ensure_ascii=False, separators=(",", ":")).encode())
        return (size * input_rate + _TEST_CAP * rates["out"]) / bound.pricing.ONE_MILLION
    implicit = bound.strict_request_billed_bound(model, "openai", request)
    assert implicit >= billed_for(request, rates["cache_write"])
    assert implicit < billed_for(request, rates["cache_write"] + rates["in_"])
    extended = {**request, "prompt_cache_options": {"ttl": "12h"}}
    twelve_hour = bound.strict_request_billed_bound(model, "openai", extended)
    assert twelve_hour >= billed_for(extended, rates["cache_write_12h"])
    assert twelve_hour > implicit
    explicit = {**request, "prompt_cache_options": {"mode": "explicit"}}
    explicit_cost = bound.strict_request_billed_bound(model, "openai", explicit)
    assert explicit_cost >= billed_for(explicit, rates["in_"])
    assert explicit_cost < billed_for(explicit, rates["cache_write"])
    marked = {**explicit, "messages": [{"role": "user", "content": [{"type": "text", "text": "hello",
              "prompt_cache_breakpoint": {"mode": "explicit"}}]}]}
    assert bound.strict_request_billed_bound(model, "openai", marked) >= billed_for(marked, rates["cache_write"])
    marked_twelve_hour = copy.deepcopy(marked)
    marked_twelve_hour["messages"][0]["content"][0]["prompt_cache_breakpoint"]["ttl"] = "12h"
    assert bound.strict_request_billed_bound(model, "openai", marked_twelve_hour) >= billed_for(
        marked_twelve_hour, rates["cache_write_12h"])
    override = {**marked, "prompt_cache_options": {"mode": "explicit", "ttl": "12h"}}
    override = copy.deepcopy(override)
    override["messages"][0]["content"][0]["prompt_cache_breakpoint"]["ttl"] = "30m"
    assert bound.strict_request_billed_bound(model, "openai", override) < billed_for(
        override, rates["cache_write_12h"])
    unclassified_rates = {key: value for key, value in rates.items() if key != "cache_write_behavior"}
    with patch.object(bound.pricing, "price_or_estimated_bound", return_value=(unclassified_rates, "catalogue")):
        assert bound.strict_request_billed_bound(model, "openai", request) >= billed_for(
            request, rates["cache_write"])


def test_claude_cache_markers_select_only_requested_write_rate():
    model = "claude-opus-5-6"
    rates = bound.pricing.price(model, provider="anthropic")
    request = {"model": model, "messages": [{"role": "user", "content": "hello"}],
               "max_tokens": _TEST_CAP}
    def billed_for(request_shape, input_rate):
        size = len(json.dumps(request_shape, ensure_ascii=False, separators=(",", ":")).encode())
        return (size * input_rate + _TEST_CAP * rates["out"]) / bound.pricing.ONE_MILLION
    plain = bound.strict_request_billed_bound(model, "anthropic", request)
    assert plain >= billed_for(request, rates["in_"])
    assert plain < billed_for(request, rates["cache_write"])
    for marker, field in (({"type": "ephemeral"}, "cache_write"),
                          ({"type": "ephemeral", "ttl": "1h"}, "cache_write_1h")):
        marked = {**request, "system": [{"type": "text", "text": "context", "cache_control": marker}]}
        assert bound.strict_request_billed_bound(model, "anthropic", marked) >= billed_for(marked, rates[field])


def test_strict_bound_uses_long_prompt_rate_above_limit():
    model = "claude-haiku-5-5"
    rates = bound.pricing.price(model, provider="anthropic")
    request = {"model": model, "messages": [{"role": "user",
               "content": "x" * rates["long_prompt"]["threshold_prompt_tokens"]}], "max_tokens": _TEST_CAP}
    size = len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode())
    tier = rates["long_prompt"]["rates"]
    expected = (size * tier["in_"] + _TEST_CAP * tier["out"]) / bound.pricing.ONE_MILLION
    assert bound.strict_request_billed_bound(model, "anthropic", request) >= expected


def test_missing_lifetime_write_rate_uses_marked_vendor_bound():
    model = "gpt-5.6-sol"
    rates = bound.pricing.price(model, provider="openai")
    request = {"model": model, "messages": [{"role": "user", "content": "hello"}],
               "max_completion_tokens": _TEST_CAP, "prompt_cache_options": {"ttl": "12h"}}
    partial = {key: value for key, value in rates.items() if key != "cache_write_12h"}
    with patch.object(bound.pricing, "price_or_estimated_bound", return_value=(partial, "catalogue")):
        amount, basis = bound.strict_request_billed_bound(model, "openai", request, with_basis=True)
    size = len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode())
    assert amount >= (size * rates["cache_write"] + _TEST_CAP * rates["out"]) / bound.pricing.ONE_MILLION
    assert "cache write" in basis and "estimated" in basis


def test_top_level_anthropic_cache_control_is_bounded():
    model = "claude-opus-5-6"
    rates = bound.pricing.price(model, provider="anthropic")
    base = {"model": model, "messages": [{"role": "user", "content": "hello"}], "max_tokens": _TEST_CAP}
    for marker, rate_field in (({"type": "ephemeral"}, "cache_write"),
                               ({"type": "ephemeral", "ttl": "1h"}, "cache_write_1h")):
        request = {**base, "cache_control": marker}
        size = len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode())
        amount = bound.strict_request_billed_bound(model, "anthropic", request)
        assert amount >= (size * rates[rate_field] + _TEST_CAP * rates["out"]) / bound.pricing.ONE_MILLION


if __name__ == "__main__":
    test_bound_refusals_and_complete_content()
    test_structured_output_vendor_prompt_uses_measured_allowance()
    test_explicit_one_hour_cache_uses_one_hour_rate()
    test_eval_one_line_bound_stays_near_main()
    test_catalog_long_context_rate_applies_to_entire_request()
    test_openai_implicit_write_lifetime_and_explicit_no_breakpoint()
    test_claude_cache_markers_select_only_requested_write_rate()
    test_strict_bound_uses_long_prompt_rate_above_limit()
    test_missing_lifetime_write_rate_uses_marked_vendor_bound()
    test_top_level_anthropic_cache_control_is_bounded()
    print("PASS strict request billed bound")
