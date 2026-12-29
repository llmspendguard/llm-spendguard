"""Eval ceilings exercise the real adapter and SDK reservation door offline."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-eval-ceiling-real-adapter-")
import json
import math
import os
import uuid
from unittest.mock import patch

import anthropic
import httpx
import httpx2
import openai

from spendguard.generate.execution import adapters, providers
from spendguard import model_catalog
from spendguard.manage.admission import bulkgate
from spendguard.manage.admission.billed_ceiling_door import plan_actual_eval_billed
from spendguard.manage.admission.billed_ceiling_scope import BilledBoundViolation
from spendguard.manage.admission import estimate_eval_billed_cost
from spendguard.manage.admission import budget
from spendguard.store.configuration import config_store
from spendguard.store.reference_data import models, pricing

assert os.environ.get("SPENDGUARD_HOME"), "set an isolated SPENDGUARD_HOME before startup"
_OPENAI_PROVIDER = "openai"
_INPUT = "Evaluate this source."
_OUTPUT = "A complete answer."
_BAR = "The answer must address the source."
_RESULT = {"pass": True, "score": 1, "rationale": "The answer addresses the source."}
TEST_MODES = ("clean", "preflight", "rate_limit", "truncated", "empty", "timeout", "overflow", "violation")


def _eval_test_openai_model():
    for model in pricing.PRICING:
        try:
            if (providers.provider_for(model) == _OPENAI_PROVIDER
                    and models.tokens_param(model) == "max_completion_tokens"
                    and model_catalog.context_window(model) and pricing.max_output_tokens(model)):
                return model
        except (ValueError, KeyError, TypeError):
            continue
    raise AssertionError("no boundable OpenAI test model in catalog")


def test_eval_real_openai_door(mode):
    model = _eval_test_openai_model()
    sample = [{"input": _INPUT, "output": _OUTPUT * (2 if mode == "overflow" else 1)}]
    estimate = estimate_eval_billed_cost(_BAR, [_INPUT], model, output_chars=len(_OUTPUT), model=model)
    assert estimate["reason"] is None, estimate
    hits = []
    planned = plan_actual_eval_billed(_BAR, sample, model)["components"][0]["request"]
    input_bound = len(json.dumps(planned, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))

    def respond(request):
        body = json.loads(request.content)
        hits.append(body)
        if mode == "timeout":
            raise httpx.ReadTimeout("offline timeout", request=request)
        if mode == "rate_limit":
            return httpx.Response(429, json={"error": {"message": "limited", "type": "rate_limit_error"}})
        cap = body["max_completion_tokens"] - (mode in ("clean", "overflow"))
        if mode == "violation":
            cap += body["max_completion_tokens"]
        content = "" if mode == "empty" else json.dumps(_RESULT)
        return httpx.Response(200, json={
            "id": uuid.uuid4().hex, "object": "chat.completion", "created": 0, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                         "finish_reason": "length" if mode == "truncated" else "stop"}],
            "usage": {"prompt_tokens": input_bound, "completion_tokens": cap,
                      "total_tokens": input_bound + cap},
        })

    key = uuid.uuid4().hex
    client = openai.OpenAI(api_key=key, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(respond)))
    signature = uuid.uuid4().hex
    meta_budget = max(
        estimate["strict"], config_store.meta_cap(),
        pricing.realtime_cost(model, model_catalog.context_window(model), pricing.max_output_tokens(model)),
    ) * len(TEST_MODES) * (len(TEST_MODES) + len(sample) + len(planned))
    try:
        with patch.dict(os.environ, {"OPENAI_API_KEY": key, "GATE_META_BUDGET": str(meta_budget)}), patch.object(openai, "OpenAI", return_value=client):
            ceiling = 0.0 if mode == "preflight" else estimate["strict"]
            try:
                verdict = bulkgate.eval_job(signature, _BAR, sample, model=model, approved_eval_billed_usd=ceiling)
            except BilledBoundViolation:
                assert mode == "violation"
                status = bulkgate.gate_status(signature)
                assert status["eval_verdict"] is False and status["eval_failure"] == "billed_bound_violation", status
                assert status["eval_scope_bound_violation_count"] == 1, status
                assert status["eval_scope_bound_violations"] and hits, status
                print("PASS real eval adapter violation")
                return
        assert mode != "violation", "scope exit failed to raise the bound violation"
        status = bulkgate.gate_status(signature)
        assert status["eval_verdict"] == verdict["pass"], (status, verdict)
        assert verdict["eval_scope_settled_usd"] + verdict["eval_scope_outstanding_usd"] <= ceiling, verdict
        if mode == "overflow":
            assert (verdict["pass"] and hits) or (not hits and verdict["failure"] == "eval_plan_exceeds_ceiling"), verdict
        elif mode == "preflight":
            assert not hits and verdict["failure"] == "eval_plan_exceeds_ceiling", verdict
            assert status["eval_verdict"] is False, status
        elif mode == "clean":
            assert verdict["pass"] and len(hits) == 1 and verdict["eval_scope_admitted"] == 1, verdict
            assert all(hits[0].get(key) == value for key, value in planned.items()), (hits[0], planned)
            assert estimate["strict"] >= verdict["eval_planned_strict_usd"] >= verdict["eval_scope_settled_usd"] > 0
            assert math.isclose(verdict["eval_scope_settled_usd"],
                                pricing.realtime_cost(model, input_bound, hits[0]["max_completion_tokens"] - 1,
                                                      provider=_OPENAI_PROVIDER))
        else:
            assert hits and not verdict["pass"] and verdict["failure"], verdict
            if mode in ("rate_limit", "timeout"):
                assert len(hits) == verdict["eval_scope_admitted"] == 1, verdict
                assert verdict["eval_scope_refused"] == 0 and verdict["eval_scope_outstanding_usd"] > 0, verdict
                assert status["eval_method"] == "whole" and status["eval_calls"] == 1, status
        print(f"PASS real eval adapter {mode}")
    finally:
        client.close()


def test_eval_real_anthropic_door(model=None):
    model = model or bulkgate.gate_eval_model()
    assert providers.provider_for(model) == "anthropic", model
    sample = [{"input": _INPUT, "output": _OUTPUT}]
    estimate = estimate_eval_billed_cost(_BAR, [_INPUT], model, output_chars=len(_OUTPUT), model=model)
    hits = []
    planned = plan_actual_eval_billed(_BAR, sample, model)["components"][0]["request"]
    input_bound = len(json.dumps(planned, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))

    def respond(request):
        body = json.loads(request.content)
        hits.append(body)
        events = [
            {"type": "message_start", "message": {"id": uuid.uuid4().hex, "type": "message", "role": "assistant",
                "content": [], "model": model, "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": input_bound, "output_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": json.dumps(_RESULT)}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": body["max_tokens"] - 1}},
            {"type": "message_stop"},
        ]
        content = "".join("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n" for event in events)
        return httpx2.Response(200, text=content, headers={"content-type": "text/event-stream"})

    key = uuid.uuid4().hex
    client = anthropic.Anthropic(api_key=key, max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(respond)))
    meta_budget = max(
        estimate["strict"], config_store.meta_cap(),
        pricing.realtime_cost(model, model_catalog.context_window(model), pricing.max_output_tokens(model)),
    ) * (len(TEST_MODES) + len(sample) + len(planned))
    try:
        meta_budget = max(meta_budget, budget.meta_spent_today() + estimate["strict"])
        env = {"ANTHROPIC_API_KEY": key, "GATE_META_BUDGET": str(meta_budget)}
        with patch.dict(os.environ, env), patch.object(anthropic, "Anthropic", return_value=client):
            verdict = bulkgate.eval_job(uuid.uuid4().hex, _BAR, sample, model=model,
                                       approved_eval_billed_usd=estimate["strict"])
        assert verdict["pass"] and len(hits) == 1 and verdict["eval_scope_admitted"] == 1, verdict
        assert all(hits[0].get(key) == value for key, value in planned.items()), (hits[0], planned)
        if model == "claude-opus-5-6":
            assert "tool_choice" not in hits[0], hits[0]
            assert hits[0]["output_config"]["format"]["type"] == "json_schema", hits[0]
            assert hits[0]["output_config"]["effort"] == "medium", hits[0]
        assert estimate["strict"] >= verdict["eval_planned_strict_usd"] >= verdict["eval_scope_settled_usd"] > 0
        assert math.isclose(verdict["eval_scope_settled_usd"],
                            pricing.realtime_cost(model, input_bound, hits[0]["max_tokens"] - 1, provider="anthropic"))
        print("PASS real eval adapter anthropic")
    finally:
        client.close()


def test_eval_unboundable_provider():
    model = None
    for candidate in pricing.PRICING:
        try:
            if providers.provider_for(candidate) == "xai":
                model = candidate
                break
        except ValueError:
            continue
    assert model, "no unboundable provider model in catalog"
    estimate = estimate_eval_billed_cost(_BAR, [_INPUT], model, output_chars=len(_OUTPUT), model=model)
    assert estimate["strict"] is None and estimate["reason"] == "reasoning_outside_cap", estimate
    with patch.object(openai, "OpenAI", side_effect=AssertionError("SDK must not be called")):
        verdict = bulkgate.eval_job(uuid.uuid4().hex, _BAR, [{"input": _INPUT, "output": _OUTPUT}],
                                   model=model, approved_eval_billed_usd=0)
    assert not verdict["pass"] and verdict["failure"] == estimate["reason"], verdict
    print("PASS real eval unboundable provider")


def test_anthropic_dynamic_map_completes_with_local_validation():
    model = "claude-opus-5-6"
    contract = {"type": "object", "additionalProperties": {"type": "string"}}
    answer = {"generated_key": "value"}
    hits = []

    def respond(request):
        body = json.loads(request.content)
        hits.append(body)
        events = [
            {"type": "message_start", "message": {"id": uuid.uuid4().hex, "type": "message", "role": "assistant",
                "content": [], "model": model, "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": json.dumps(answer)}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ]
        content = "".join("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n" for event in events)
        return httpx2.Response(200, text=content, headers={"content-type": "text/event-stream"})

    key = uuid.uuid4().hex
    client = anthropic.Anthropic(api_key=key, max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(respond)))
    try:
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": key}), patch.object(anthropic, "Anthropic", return_value=client):
            result = adapters.call("anthropic:" + model, _INPUT, schema=contract,
                                   metered_only=True, no_substitution=True)
        assert result.get("error") is None and result.get("parsed") == answer, result
        assert result["schema_fallback_reason"] and len(hits) == 1
        assert "tool_choice" not in hits[0] and "format" not in hits[0].get("output_config", {})
        assert json.loads(hits[0]["messages"][-1]["content"].splitlines()[-1]) == contract
    finally:
        client.close()


def test_eval_chunk_boundary_real_openai(storm=False):
    from spendguard.generate.execution import execution_accessors
    from spendguard.manage.admission.sample_judging import _eval_chunk_plan

    candidates = []
    for candidate in pricing.PRICING:
        try:
            if (providers.provider_for(candidate) == _OPENAI_PROVIDER
                    and models.tokens_param(candidate) == "max_completion_tokens"
                    and model_catalog.context_window(candidate) and pricing.max_output_tokens(candidate)):
                candidates.append(candidate)
        except (ValueError, KeyError, TypeError):
            continue
    model = min(candidates, key=model_catalog.context_window)
    capacity = execution_accessors.resolve_safe_input_chars(
        model, reply_tokens=execution_accessors.resolve_output_budget(model), prompt_tokens=0)
    task = _INPUT * (capacity // (3 * len(_INPUT)))
    sample_item = {"input": task, "output": _OUTPUT}
    boundary = 1
    while len(_eval_chunk_plan(model, "\x00" * len(_BAR), [sample_item] * (boundary + 1), bulkgate._eval_prompt_fits)) == 1:
        boundary += 1
    key = uuid.uuid4().hex
    hits = []
    billed = []

    def respond(request):
        body = json.loads(request.content)
        hits.append(body)
        if storm:
            from spendguard.manage.admission.billed_ceiling_scope import _billed_ceiling_context
            snapshot = _billed_ceiling_context.get()[-1].billed_ceiling_snapshot()
            assert snapshot["settled"] + snapshot["outstanding"] <= snapshot["ceiling"], snapshot
        if storm and len(hits) == 1:
            return httpx.Response(429, json={"error": {"message": "limited", "type": "rate_limit_error"}})
        if storm and len(hits) == 2:
            raise httpx.ReadTimeout("offline timeout", request=request)
        schema = body["response_format"]["json_schema"]["schema"]
        properties = schema["properties"]
        if "items" in properties:
            prompt = body["messages"][-1]["content"]
            entries = json.loads(prompt.split("ITEMS:\n", 1)[1])
            result = {"items": [{"key": item["key"], "result": "pass", "finding": "ok"} for item in entries]}
        elif "decidable" in properties:
                result = {"decidable": True, "criterion": _BAR, "aggregation": "all", "minimum_fraction": None,
                          "allows_exemptions": False}
        else:
            result = _RESULT
        # SDK wire controls are not part of the priced model request.
        priced = {k: v for k, v in body.items() if k != "stream"}
        input_tokens = len(json.dumps(priced, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))
        output_tokens = body["max_completion_tokens"] - 1
        billed.append(pricing.realtime_cost(model, input_tokens, output_tokens, provider=_OPENAI_PROVIDER))
        return httpx.Response(200, json={"id": uuid.uuid4().hex, "object": "chat.completion", "created": 0,
            "model": model, "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(result)},
                                        "finish_reason": "stop"}],
            "usage": {"prompt_tokens": input_tokens, "completion_tokens": output_tokens,
                      "total_tokens": input_tokens + output_tokens}})

    client = openai.OpenAI(api_key=key, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(respond)))
    try:
        for count in ((boundary + 1,) if storm else (boundary, boundary + 1)):
            sample = [sample_item] * count
            estimate = estimate_eval_billed_cost(_BAR, [task] * count, model, output_chars=len(_OUTPUT), model=model)
            hits.clear()
            billed.clear()
            # The simulated, saturated token usage can exceed the default meta budget;
            # the per-eval reservation ceiling remains active and is the subject here.
            whole_window_cost = pricing.realtime_cost(
                model, model_catalog.context_window(model), pricing.max_output_tokens(model))
            meta_budget = max(estimate["strict"], config_store.meta_cap(), whole_window_cost) * (boundary + 2) * len(TEST_MODES)
            env = {"OPENAI_API_KEY": key, "GATE_META_BUDGET": str(meta_budget)}
            with patch.dict(os.environ, env), patch.object(openai, "OpenAI", return_value=client):
                verdict = bulkgate.eval_job(uuid.uuid4().hex, _BAR, sample, model=model,
                                           approved_eval_billed_usd=estimate["strict"])
            if storm:
                assert not verdict["pass"] and verdict["failure"], verdict
                # The first admitted failure ends this task and retains its reservation.
                assert len(hits) == 1 == verdict["eval_scope_admitted"], verdict
                assert verdict["eval_scope_refused"] == 0 and verdict["eval_scope_outstanding_usd"] > 0, verdict
                assert verdict["eval_scope_settled_usd"] + verdict["eval_scope_outstanding_usd"] <= estimate["strict"]
                print(f"PASS real eval mixed storm: {len(hits)} SDK hits; {verdict['failure']}")
                continue
            assert verdict["pass"], verdict
            assert len(hits) == len(plan_actual_eval_billed(_BAR, sample, model)["components"])
            assert estimate["strict"] >= verdict["eval_planned_strict_usd"] >= sum(billed), (estimate, verdict, billed)
            assert math.isclose(verdict["eval_scope_settled_usd"], sum(billed))
            print(f"PASS real eval chunk boundary {count}")
    finally:
        client.close()


if __name__ == "__main__":
    for test_mode in TEST_MODES:
        test_eval_real_openai_door(test_mode)

    test_eval_real_anthropic_door()
    test_eval_real_anthropic_door("claude-opus-5-6")
    test_eval_unboundable_provider()
    test_anthropic_dynamic_map_completes_with_local_validation()
    test_eval_chunk_boundary_real_openai()
    test_eval_chunk_boundary_real_openai(storm=True)
