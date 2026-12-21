"""Deadline evidence follows lane failures and metered dispatch."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-adapter-deadline-reporting-")

import builtins
import os
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import anthropic
import pytest
from spendguard import adapters, lane_queue, lane_recovery
from spendguard.generate.execution import vendor_call
from spendguard.manage.admission import LaneRetryableRefusal, LaneUnavailableRefusal

MODEL = "zai:glm-5.2"
PROMPT = "deadline reporting fixture"
LANE_NAME = "fixture-lane"
DEADLINE_S = 30.0
ELAPSED_S = 4.0
OUTPUT_TOKENS = 20
VISION_DEADLINE_S = 120.0


def assert_deadline_refusal_attempt(failure, expected):
    lane = SimpleNamespace(TIMEOUT_S=DEADLINE_S * 2, run_prompt=lambda *args, **kwargs: failure)
    def admitted_lane(*args, **kwargs):
        return adapters._call_once(MODEL, PROMPT, max_tokens=OUTPUT_TOKENS, timeout_s=DEADLINE_S,
                                   intent="deadline-reporting", no_metered_fallback=True, _no_sub=True)
    with (patch.object(adapters, "_call_guarded", side_effect=admitted_lane),
          patch.object(adapters, "_lane_for", return_value=(LANE_NAME, lane)),
          patch.object(adapters, "_adapter_provider_already_admitted", return_value=True),
          patch.object(adapters.config, "api_key", return_value=None)):
        with pytest.raises(expected) as caught:
            adapters.call(MODEL, PROMPT, max_tokens=OUTPUT_TOKENS, timeout_s=DEADLINE_S,
                          intent="deadline-reporting", no_metered_fallback=True,
                          base_fallback=False, _route=False)
        refusal = caught.value
        assert refusal.applied_deadline_s == DEADLINE_S
        assert refusal.deadline_basis == "caller_timeout"
        assert len(refusal.deadline_attempts) == 1
        assert refusal.deadline_attempts[0]["lane"] == LANE_NAME
        assert 0 < refusal.deadline_attempts[0]["timeout_s"] <= DEADLINE_S
        assert refusal.deadline_attempts[0]["elapsed_s"] >= 0


def test_unavailable_refusal_deadline_attempt():
    assert_deadline_refusal_attempt({"error": "deadline elapsed", "deadline_expired": True,
                                    "retry_after_s": ELAPSED_S}, LaneUnavailableRefusal)


def test_retryable_refusal_deadline_attempt():
    assert_deadline_refusal_attempt({"error": "transport failed", "transport_error": True,
                                    "retry_after_s": ELAPSED_S}, LaneRetryableRefusal)


def assert_lane_deadline_basis(timeout, budget, expected_basis, expected_deadline):
    lane = SimpleNamespace(TIMEOUT_S=DEADLINE_S * 2, MIN_TIMEOUT_S=DEADLINE_S,
                           run_prompt=lambda *args, **kwargs: {"text": "ok", "in_tok": 1, "out_tok": 1})
    with (patch.object(adapters, "_lane_for", return_value=(LANE_NAME, lane)),
          patch.object(adapters, "_lane_too_big", return_value=False),
          patch.object(adapters, "_lane_model_cooling", return_value=False),
          patch.object(vendor_call, "time_budget", return_value=budget)):
        result = adapters.call(MODEL, PROMPT, max_tokens=OUTPUT_TOKENS, timeout_s=timeout,
                               _no_guard=True, _route=False, no_substitution=True,
                               no_metered_fallback=True)
    assert result.get("text") == "ok", result
    assert result["deadline_basis"] == expected_basis
    assert result["applied_deadline_s"] == expected_deadline


def test_caller_timeout_deadline_basis():
    assert_lane_deadline_basis(DEADLINE_S, (None, "unknown"), "caller_timeout", DEADLINE_S)


def test_measured_latency_deadline_basis():
    measured = DEADLINE_S * 1.5
    assert_lane_deadline_basis(None, (measured, "measured:model(n=5)"), "measured_latency", measured)


def test_lane_floor_deadline_basis():
    assert_lane_deadline_basis(None, (None, "unknown"), "lane_floor", DEADLINE_S)


def test_lane_cap_clamped_deadline_basis():
    assert_lane_deadline_basis(None, (DEADLINE_S * 3, "measured:model(n=5)"),
                               "lane_cap_clamped", DEADLINE_S * 2)


def test_reasoning_floor_deadline_basis():
    reasoning_floor = DEADLINE_S * 1.5
    assert_lane_deadline_basis(None, (reasoning_floor, "reasoning-floor"), "reasoning_floor", reasoning_floor)


def test_metered_unknown_deadline_reports_success_and_failure():
    real_import = builtins.__import__
    completion = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"),
                                                           finish_reason="stop")],
                                 usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: completion)))
    def fake_openai_import(name, *args, **kwargs):
        if name == "openai":
            return SimpleNamespace(OpenAI=lambda **options: client)
        return real_import(name, *args, **kwargs)
    with (patch("builtins.__import__", side_effect=fake_openai_import),
          patch.object(adapters.config, "api_key", return_value=object()),
          patch.object(vendor_call, "served_check", return_value="served")):
        result = adapters.call("openai:fixture", PROMPT, max_tokens=OUTPUT_TOKENS,
                               metered_only=True, _no_guard=True, _route=False)
    with patch.object(adapters.config, "api_key", return_value=None):
        failure = adapters.call("openai:fixture", PROMPT, max_tokens=OUTPUT_TOKENS,
                                metered_only=True, _no_guard=True, _route=False)
    assert result.get("text") == "ok", result
    assert failure.get("error"), failure
    for outcome in (result, failure):
        assert outcome["applied_deadline_s"] is None
        assert outcome["deadline_basis"] == "provider_default_unknown"
        assert isinstance(outcome["deadline_attempts"], list)
    assert result["deadline_attempts"][0]["provider"] == "openai"
    assert result["deadline_attempts"][0]["timeout_s"] is None
    assert result["deadline_attempts"][0]["elapsed_s"] >= 0


def test_metered_fallback_receives_remaining_deadline():
    now = [0.0]
    observed = []
    original = adapters._call_once
    real_import = builtins.__import__
    completion = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"),
                                                           finish_reason="stop")],
                                 usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kw: completion)))
    def fallback_openai_import(name, *args, **kwargs):
        if name == "openai":
            return SimpleNamespace(OpenAI=lambda **options: client)
        return real_import(name, *args, **kwargs)
    def lane_failure(*args, **kwargs):
        now[0] += ELAPSED_S
        return {"error": "fixture lane failed", "transport_error": True}
    lane = SimpleNamespace(TIMEOUT_S=DEADLINE_S * 2, run_prompt=lane_failure)
    def intercept_metered(model, prompt, **kwargs):
        if kwargs.get("_skip_lane"):
            observed.append(kwargs["timeout_s"])
        return original(model, prompt, **kwargs)
    clock = SimpleNamespace(**(vars(adapters.time) | {"monotonic": lambda: now[0]}))
    with (patch.object(adapters, "time", clock),
          patch("builtins.__import__", side_effect=fallback_openai_import),
          patch.object(adapters.config, "api_key", return_value=object()),
          patch.object(vendor_call, "served_check", return_value="served"),
          patch.object(adapters, "_call_once", side_effect=intercept_metered),
          patch.object(adapters, "_lane_for", return_value=(LANE_NAME, lane)),
          patch.object(adapters, "_lane_too_big", return_value=False),
          patch.object(adapters, "_lane_model_cooling", return_value=False),
          patch.object(adapters, "_authoritative_lane_auth_status", return_value=None),
          patch.object(lane_recovery, "retry_free_lane", side_effect=lambda invoke, proof, **kw: invoke()),
          patch.object(lane_queue, "hold_free_recovery", return_value={"error": "hold exhausted", "_free_hold": {"deadline_exhausted": True}}),
          patch.object(lane_recovery.LaneRecoveryProof, "authorize_metered_recovery"),
          patch.object(lane_recovery.LaneRecoveryProof, "assert_metered_recovery"),
          patch("spendguard.analyze.measurement.reliability.health_reds", return_value=[]),
          patch.object(adapters, "_learn_from_fallback", return_value="transient")):
        result = adapters.call(MODEL, PROMPT, max_tokens=OUTPUT_TOKENS, timeout_s=DEADLINE_S,
                               no_substitution=True, allow_metered_fallback=True, _no_guard=True, _route=False)
    assert observed == [DEADLINE_S - ELAPSED_S]
    assert result["applied_deadline_s"] == DEADLINE_S
    assert result["deadline_basis"] == "caller_timeout"
    assert [attempt.get("lane") or attempt.get("provider") for attempt in result["deadline_attempts"]] == [LANE_NAME, "zai"]
    assert result["deadline_attempts"][0]["elapsed_s"] == ELAPSED_S
    assert result["deadline_attempts"][1]["timeout_s"] == observed[0]


def test_vision_read_timeout_matches_reported_deadline():
    with patch.dict(os.environ):
        from test_anthropic_vision_timeout import MODEL as vision_model, PNG

    observed = []
    message = SimpleNamespace(content=[SimpleNamespace(type="text", text="ok")],
                              usage=SimpleNamespace(input_tokens=1, output_tokens=1,
                                                    cache_creation_input_tokens=0, cache_read_input_tokens=0),
                              stop_reason="end_turn", model=vision_model.split(":", 1)[-1])
    stream = SimpleNamespace(get_final_message=lambda: message)
    def vision_client(**options):
        observed.append(options["timeout"].read)
        return SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: nullcontext(stream)), close=lambda: None)
    with (patch.object(anthropic, "Anthropic", side_effect=vision_client),
          patch.object(adapters.config, "api_key", return_value=object())):
        result = adapters.call(vision_model, PROMPT, images=[PNG], timeout_s=VISION_DEADLINE_S, _route=False)
    assert not result.get("error"), result
    assert observed == [VISION_DEADLINE_S]
    assert result["applied_deadline_s"] == observed[0]


if __name__ == "__main__":
    test_unavailable_refusal_deadline_attempt()
    test_retryable_refusal_deadline_attempt()
    test_caller_timeout_deadline_basis()
    test_measured_latency_deadline_basis()
    test_lane_floor_deadline_basis()
    test_lane_cap_clamped_deadline_basis()
    test_reasoning_floor_deadline_basis()
    test_metered_unknown_deadline_reports_success_and_failure()
    test_metered_fallback_receives_remaining_deadline()
    test_vision_read_timeout_matches_reported_deadline()
