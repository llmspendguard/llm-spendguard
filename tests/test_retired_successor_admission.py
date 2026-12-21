"""Retired-model substitution respects explicit model pins and spending caps."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-retired-successor-admission-")

import socket
import sys
import uuid
from unittest.mock import patch

import httpx
import openai

from spendguard import adapters, config, pricing, vendor_call
from spendguard.manage.admission import gate
from spendguard.store.reference_data import reference_data_accessors
from test_retired_successor_contract import (
    OUTPUT_TOKENS, PROMPT, PROVIDER, REQUESTED, SUCCESSOR, RetiredSuccessorLaneFixture,
)

CAP_INTENT = "retired-successor-admission-cap"
CAP_INPUT_TOKENS = 0


def test_retired_successor_explicit_pin_refuses_with_explanation():
    lane = RetiredSuccessorLaneFixture()
    with patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")), \
         patch.object(vendor_call, "served_check", return_value="served"), \
         patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[SUCCESSOR]), \
         patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=[REQUESTED]), \
         patch.object(adapters, "_executor", return_value="codex"), \
         patch.object(adapters, "_lane_for", return_value=("codex", lane)), \
         patch.object(adapters, "_lane_too_big", return_value=False), \
         patch.object(adapters, "_lane_model_cooling", return_value=False):
        try:
            result = adapters.call(f"{PROVIDER}:{REQUESTED}", PROMPT, max_tokens=OUTPUT_TOKENS,
                                   intent="retired-successor-pin", retries=0, no_metered_fallback=True,
                                   no_substitution=True, base_fallback=False)
        except gate.SpendGateRefused as failure:
            explanation = str(failure)
        else:
            explanation = result.get("error") or ""
    assert all(model != SUCCESSOR for model, _ in lane.sent), lane.sent
    assert REQUESTED in explanation and "unserved" in explanation.lower(), explanation


def test_retired_successor_intent_cap_refuses_before_provider():
    sent = []
    price = pricing.realtime_cost(SUCCESSOR, CAP_INPUT_TOKENS, OUTPUT_TOKENS, provider=PROVIDER)
    assert price > 0
    client = openai.OpenAI(api_key=uuid.uuid4().hex, max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(
                               lambda request: sent.append(request))))
    with client, patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")), \
         patch.object(openai, "OpenAI", return_value=client), \
         patch.object(config, "api_key", return_value=uuid.uuid4().hex), \
         patch.object(vendor_call, "served_check", return_value="served"), \
         patch.object(vendor_call, "known_unserved_reason", return_value="retired"), \
         patch.object(vendor_call, "resolve_unserved_model", wraps=vendor_call.resolve_unserved_model) as resolve, \
         patch.object(reference_data_accessors, "resolve_live_model_ids", return_value=[SUCCESSOR]), \
         patch.object(adapters, "_executor", return_value="api"), \
         config.scoped_intent_cap(CAP_INTENT, price / 2):
        try:
            result = adapters.call(f"{PROVIDER}:{REQUESTED}", PROMPT, max_tokens=OUTPUT_TOKENS,
                                   intent=CAP_INTENT, retries=0, metered_only=True)
        except gate.SpendGateRefused:
            pass
        else:
            assert result.get("error") and "cap" in result["error"].lower(), result
    assert resolve.called, "successor resolution did not run"
    assert not sent, sent


if __name__ == "__main__":
    gate.install(register_interpreter=False)
    test_retired_successor_explicit_pin_refuses_with_explanation()
    test_retired_successor_intent_cap_refuses_before_provider()
