"""Exercise the public ceiling through the adapter and a real offline SDK client."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-billed-ceiling-adapter-integration-")
import json
import math
import uuid
from unittest.mock import patch

import httpx
import openai

from spendguard.generate.execution import adapters
from spendguard.manage.admission import gate
from spendguard.manage.admission.billed_ceiling_scope import (
    BilledCeilingRefused, UnboundedBilledRequestRefused, billed_request_ceiling,
)
from spendguard.store.reference_data import pricing

_MODEL_ID = uuid.uuid4().hex
_MODEL = f"openai:{_MODEL_ID}"
_KEY = uuid.uuid4().hex
_INTENT = uuid.uuid4().hex
_OUTPUT_CAP = 64
_WORKER_TIMEOUT = 10
_RATES = {"provider": "openai", "in_": 1, "out": 2, "cached_in": 1}


def verify_adapter_ceiling_at_sdk_transport():
    hits = []

    def respond(request):
        hits.append(request)
        return httpx.Response(200, json={
            "id": uuid.uuid4().hex, "object": "chat.completion", "created": 0, "model": _MODEL_ID,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "answer"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    client = openai.OpenAI(api_key=_KEY, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(respond)))
    options = {"max_tokens": _OUTPUT_CAP, "intent": _INTENT, "measurement": True, "metered_only": True,
               "no_substitution": True, "_route": False, "_no_guard": True, "retries": 0, "_probe": True}
    try:
        with patch.object(pricing, "price", return_value=_RATES), patch.object(adapters.config, "api_key", return_value=_KEY), \
                patch.object(openai, "OpenAI", return_value=client), patch.object(gate, "_disabled", return_value=True):
            with billed_request_ceiling(1) as scope:
                result = adapters.call(_MODEL, "hello", timeout_s=_WORKER_TIMEOUT, **options)
                assert result["text"] == "answer"
                state = scope.billed_ceiling_snapshot()
                assert len(hits) == 1 and state["admitted"] == 1
                assert state["requests"][0]["intent"] == _INTENT
                assert state["requests"][0]["outcome"] == "reported_usage"
            with billed_request_ceiling(0) as scope:
                try:
                    adapters.call(_MODEL, "hello", timeout_s=_WORKER_TIMEOUT, **options)
                except BilledCeilingRefused:
                    pass
                else:
                    raise AssertionError("adapter sent a request beyond the public ceiling")
                assert len(hits) == 1 and scope.billed_ceiling_snapshot()["refused"] == 1
    finally:
        client.close()


def verify_adapter_healing_ceiling_propagates():
    from spendguard.store.reference_data import models

    hits = []
    charges = []

    def reject_knob(request):
        hits.append(request)
        if len(hits) == 1:
            return httpx.Response(400, json={"error": {"message": "rejected", "type": "invalid_request_error",
                                                       "param": "temperature"}})
        output_tokens = json.loads(request.content)["max_completion_tokens"]
        charges.append(pricing.realtime_cost(_MODEL_ID, 1, output_tokens, provider="openai"))
        return httpx.Response(200, json={
            "id": uuid.uuid4().hex, "object": "chat.completion", "created": 0, "model": _MODEL_ID,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "answer"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": output_tokens, "total_tokens": output_tokens + 1},
        })

    client = openai.OpenAI(api_key=_KEY, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(reject_knob)))
    options = {"max_tokens": _OUTPUT_CAP, "intent": _INTENT, "measurement": True, "metered_only": True,
               "no_substitution": True, "_route": False, "_no_guard": True, "retries": 0, "_probe": True,
               "temperature": 0}
    try:
        with patch.object(pricing, "price", return_value=_RATES), patch.object(adapters.config, "api_key", return_value=_KEY), \
                patch.object(openai, "OpenAI", return_value=client), patch.object(gate, "_disabled", return_value=True), \
                patch.object(models, "mark_gen_unsupported"):
            with billed_request_ceiling(1) as scope:
                adapters.call(_MODEL, "hello", timeout_s=_WORKER_TIMEOUT, **options)
                state = scope.billed_ceiling_snapshot()
                assert len(hits) == 2, len(hits)
                assert state["admitted"] == 2
                assert [record["outcome"] for record in state["requests"]] == ["unknown_charge", "reported_usage"]
                total = state["requests"][0]["reserved"] + sum(charges)
                assert math.isclose(state["settled"] + state["outstanding"], total) and total <= state["ceiling"]
                first_bound = state["requests"][0]["reserved"]
            hits.clear()
            charges.clear()
            with billed_request_ceiling(first_bound) as scope:
                try:
                    adapters.call(_MODEL, "hello", timeout_s=_WORKER_TIMEOUT, **options)
                except BilledCeilingRefused:
                    pass
                else:
                    raise AssertionError("healing swallowed the ceiling refusal")
                state = scope.billed_ceiling_snapshot()
                assert len(hits) == 1 and state["admitted"] == 1 and state["refused"] == 1
                total = state["requests"][0]["reserved"] + sum(charges)
                assert math.isclose(state["settled"] + state["outstanding"], total) and total <= state["ceiling"]
    finally:
        client.close()


def verify_effort_discovery_scope_intent():
    from spendguard.generate.execution import vendor_call
    from spendguard.store.call_corpus import call_corpus_accessors

    hits = []
    charges = []

    def probe_reply(request):
        hits.append(request)
        output_tokens = json.loads(request.content)["max_completion_tokens"]
        charges.append(pricing.realtime_cost(_MODEL_ID, 1, output_tokens, provider="openai"))
        return httpx.Response(200, json={
            "id": uuid.uuid4().hex, "object": "chat.completion", "created": 0, "model": _MODEL_ID,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "answer"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": output_tokens, "total_tokens": output_tokens + 1},
        })

    client = openai.OpenAI(api_key=_KEY, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(probe_reply)))
    try:
        with patch.object(pricing, "price", return_value=_RATES), patch.object(adapters.config, "api_key", return_value=_KEY), \
                patch.object(openai, "OpenAI", return_value=client), patch.object(gate, "_disabled", return_value=True), \
                patch.object(vendor_call, "caps", return_value={}), patch.object(vendor_call, "_write_efforts"):
            with call_corpus_accessors.resolve_calls_context(intent=_INTENT), billed_request_ceiling(1) as scope:
                vendor_call.discover_efforts("openai", _MODEL_ID, refresh=True)
                state = scope.billed_ceiling_snapshot()
                assert hits
                assert len(hits) == state["admitted"]
                assert all(row["intent"] == "spendguard:effort-probe" for row in state["requests"])
                assert math.isclose(state["settled"], sum(charges)) and sum(charges) <= state["ceiling"]
                first_bound = state["requests"][0]["reserved"]
            hits.clear()
            charges.clear()
            with call_corpus_accessors.resolve_calls_context(intent=_INTENT), billed_request_ceiling(first_bound) as scope:
                try:
                    vendor_call.discover_efforts("openai", _MODEL_ID, refresh=True)
                except BilledCeilingRefused:
                    pass
                else:
                    raise AssertionError("discovery retry escaped its ceiling")
                state = scope.billed_ceiling_snapshot()
                assert len(hits) == 1 and state["refused"] == 1
                assert math.isclose(state["settled"], sum(charges)) and sum(charges) <= state["ceiling"]
            hits.clear()
            charges.clear()
            with call_corpus_accessors.resolve_calls_context(intent=_INTENT), billed_request_ceiling(0) as scope:
                try:
                    vendor_call.discover_efforts("openai", _MODEL_ID, refresh=True)
                except BilledCeilingRefused:
                    pass
                else:
                    raise AssertionError("discovery swallowed the ceiling refusal")
                assert not hits and scope.billed_ceiling_snapshot()["refused"] == 1
    finally:
        client.close()


def verify_unsafe_legacy_heal_is_refused():
    hits = []

    def reject_output_cap(request):
        hits.append(request)
        return httpx.Response(400, json={"error": {"message": "rejected", "type": "invalid_request_error",
                                                   "param": "max_completion_tokens"}})

    client = openai.OpenAI(api_key=_KEY, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(reject_output_cap)))
    options = {"max_tokens": _OUTPUT_CAP, "intent": _INTENT, "measurement": True, "metered_only": True,
               "no_substitution": True, "_route": False, "_no_guard": True, "retries": 0, "_probe": True}
    try:
        with patch.object(pricing, "price", return_value=_RATES), patch.object(adapters.config, "api_key", return_value=_KEY), \
                patch.object(openai, "OpenAI", return_value=client), patch.object(gate, "_disabled", return_value=True):
            with billed_request_ceiling(1) as scope:
                try:
                    adapters.call(_MODEL, "hello", timeout_s=_WORKER_TIMEOUT, **options)
                except UnboundedBilledRequestRefused as exc:
                    assert exc.reason == "reasoning_outside_cap"
                else:
                    raise AssertionError("unsafe legacy budget rung was not refused")
                state = scope.billed_ceiling_snapshot()
                assert len(hits) == 1 and state["admitted"] == 1 and state["refused"] == 1
    finally:
        client.close()


def verify_adapter_retransmit_reservations():
    hits = []
    charges = []

    def rate_limited_then_success(request):
        hits.append(request)
        if len(hits) == 1:
            return httpx.Response(429, json={"error": {"message": "limited", "type": "rate_limit_error",
                                                       "param": "temperature"}})
        output_tokens = json.loads(request.content)["max_completion_tokens"]
        charges.append(pricing.realtime_cost(_MODEL_ID, 1, output_tokens, provider="openai"))
        return httpx.Response(200, json={
            "id": uuid.uuid4().hex, "object": "chat.completion", "created": 0, "model": _MODEL_ID,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "answer"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": output_tokens, "total_tokens": output_tokens + 1},
        })

    client = openai.OpenAI(api_key=_KEY, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(rate_limited_then_success)))
    options = {"intent": _INTENT, "measurement": True, "metered_only": True, "no_substitution": True,
               "_route": False, "retries": 0, "_conn_tries": 1}
    try:
        with patch.object(pricing, "price", return_value=_RATES), patch.object(adapters.config, "api_key", return_value=_KEY), \
                patch.object(openai, "OpenAI", return_value=client), patch.object(gate, "_disabled", return_value=True), \
                patch.object(adapters, "output_budget", return_value=_OUTPUT_CAP):
            with billed_request_ceiling(1) as scope:
                result = adapters.call(_MODEL, "hello", timeout_s=_WORKER_TIMEOUT, **options)
                state = scope.billed_ceiling_snapshot()
                assert result["truncated"], result
                assert len(hits) == 2 and state["admitted"] == 2
                assert [row["outcome"] for row in state["requests"]] == ["unknown_charge", "reported_usage"]
                total = state["requests"][0]["reserved"] + sum(charges)
                assert math.isclose(state["settled"] + state["outstanding"], total) and total <= state["ceiling"]
                first_bound = state["requests"][0]["reserved"]
            hits.clear()
            charges.clear()
            with billed_request_ceiling(first_bound) as scope:
                try:
                    adapters.call(_MODEL, "hello", timeout_s=_WORKER_TIMEOUT, **options)
                except BilledCeilingRefused:
                    pass
                else:
                    raise AssertionError("retransmit escaped its ceiling")
                state = scope.billed_ceiling_snapshot()
                assert len(hits) == 1 and state["refused"] == 1
                total = state["requests"][0]["reserved"] + sum(charges)
                assert math.isclose(state["settled"] + state["outstanding"], total) and total <= state["ceiling"]
    finally:
        client.close()


def verify_adapter_truncation_reservations(empty=False):
    hits = []
    charges = []

    def truncated_then_success(request):
        hits.append(request)
        output_tokens = json.loads(request.content)["max_completion_tokens"] if len(hits) == 1 else 1
        charges.append(pricing.realtime_cost(_MODEL_ID, 1, output_tokens, provider="openai"))
        return httpx.Response(200, json={
            "id": uuid.uuid4().hex, "object": "chat.completion", "created": 0, "model": _MODEL_ID,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "" if empty and len(hits) == 1 else "answer"},
                         "finish_reason": "length" if not empty and len(hits) == 1 else "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": output_tokens, "total_tokens": output_tokens + 1},
        })

    def adjustable_budget(model, requested=None, **kwargs):
        return _OUTPUT_CAP if "internal_tiny" in kwargs else _OUTPUT_CAP * 2

    client = openai.OpenAI(api_key=_KEY, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(truncated_then_success)))
    options = {"max_tokens": _OUTPUT_CAP, "intent": _INTENT, "measurement": True, "metered_only": True,
               "no_substitution": True, "_route": False, "retries": 1}
    try:
        with patch.object(pricing, "price", return_value=_RATES), patch.object(adapters.config, "api_key", return_value=_KEY), \
                patch.object(openai, "OpenAI", return_value=client), patch.object(gate, "_disabled", return_value=True), \
                patch.object(adapters, "output_budget", side_effect=adjustable_budget):
            with billed_request_ceiling(1) as scope:
                result = adapters.call(_MODEL, "hello", timeout_s=_WORKER_TIMEOUT, **options)
                state = scope.billed_ceiling_snapshot()
                assert result["text"] == "answer", result
                assert len(hits) == 2 and state["admitted"] == 2
                assert all(row["outcome"] == "reported_usage" for row in state["requests"])
                assert math.isclose(state["settled"], sum(charges))
                assert sum(charges) <= state["ceiling"]
                first_bound = state["requests"][0]["reserved"]
            hits.clear()
            charges.clear()
            with billed_request_ceiling(first_bound) as scope:
                try:
                    adapters.call(_MODEL, "hello", timeout_s=_WORKER_TIMEOUT, **options)
                except BilledCeilingRefused:
                    pass
                else:
                    raise AssertionError("truncation retry escaped its ceiling")
                state = scope.billed_ceiling_snapshot()
                assert len(hits) == 1 and state["refused"] == 1
                assert math.isclose(state["settled"], sum(charges)) and sum(charges) <= state["ceiling"]
    finally:
        client.close()


def verify_adapter_timeout_retains_reservation():
    hits = []

    def timeout_response(request):
        hits.append(request)
        raise httpx.ReadTimeout("timeout", request=request)

    client = openai.OpenAI(api_key=_KEY, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(timeout_response)))
    options = {"max_tokens": _OUTPUT_CAP, "intent": _INTENT, "measurement": True, "metered_only": True,
               "no_substitution": True, "_route": False, "_no_guard": True, "retries": 0, "_probe": True}
    try:
        with patch.object(pricing, "price", return_value=_RATES), patch.object(adapters.config, "api_key", return_value=_KEY), \
                patch.object(openai, "OpenAI", return_value=client), patch.object(gate, "_disabled", return_value=True):
            with billed_request_ceiling(1) as scope:
                try:
                    adapters.call(_MODEL, "hello", timeout_s=_WORKER_TIMEOUT, **options)
                except UnboundedBilledRequestRefused as exc:
                    assert exc.reason == "reasoning_outside_cap"
                state = scope.billed_ceiling_snapshot()
                assert len(hits) == 1 and state["admitted"] == 1
                assert state["requests"][0]["outcome"] == "unknown_charge"
                assert state["settled"] == 0 and state["outstanding"] == state["requests"][0]["reserved"] > 0
                assert state["settled"] <= state["ceiling"]
    finally:
        client.close()


if __name__ == "__main__":
    verify_adapter_ceiling_at_sdk_transport()
    verify_adapter_healing_ceiling_propagates()
    verify_effort_discovery_scope_intent()
    verify_unsafe_legacy_heal_is_refused()
    verify_adapter_retransmit_reservations()
    verify_adapter_truncation_reservations()
    verify_adapter_truncation_reservations(empty=True)
    verify_adapter_timeout_retains_reservation()
    print("PASS billed ceiling adapter integration")
