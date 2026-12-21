"""A retired requested model completes on its catalog successor, with durable disclosure."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-retired-successor-contract-")

import json
import socket
import sys
import uuid
import warnings
from unittest.mock import patch

import httpx
import openai

from spendguard import adapters, calls, config, vendor_call
from spendguard.manage.admission import gate
from spendguard.store.reference_data import reference_data_accessors

REQUESTED = "gpt-5-nano"
SUCCESSOR = "gpt-6-luna"
PROVIDER = "openai"
PROMPT = "offline successor contract"
OUTPUT_TOKENS = 32


class RetiredSuccessorLaneFixture:
    """A codex lane that reports exactly what was sent to it."""
    MIN_TIMEOUT_S = 1
    TIMEOUT_S = 5

    def __init__(self):
        self.sent = []

    def run_prompt(self, prompt, system=None, model=None, **kwargs):
        self.sent.append((model, prompt))
        if model == REQUESTED:
            return {"error": "model unavailable", "status_code": 400, "error_code": "model_not_found"}
        return {"text": "successor answer", "error": None, "in_tok": 1, "out_tok": 1}


def assert_retired_successor_disclosure(result, previous):
    assert result.get("error") is None, result
    assert result.get("text") == "successor answer", result
    notice = result["substitution_notice"]
    assert notice["requested_model"].split(":")[-1] == REQUESTED
    assert notice["model_used"].split(":")[-1] == SUCCESSOR
    assert notice["reason"] in {"retired", "not_served_on_lane", "model_not_found"}
    assert notice["basis"] and notice["price_delta_per_mtok"] is not None
    row = calls._calls_db().execute(
        "SELECT routing_snapshot_json FROM calls WHERE rowid > ? AND served_model = ? ORDER BY rowid DESC LIMIT 1",
        (previous, SUCCESSOR),
    ).fetchone()
    assert row is not None and json.loads(row[0])["substitution_notice"] == notice


def test_retired_successor_metered_provider_rejection(metered_only=False):
    sent = []

    def respond(request):
        body = json.loads(request.content)
        sent.append((body["model"], body["messages"]))
        if body["model"] == REQUESTED:
            return httpx.Response(404, json={"error": {"code": "model_not_found", "message": "model unavailable"}})
        return httpx.Response(200, json={"id": uuid.uuid4().hex, "object": "chat.completion", "created": 0,
            "model": body["model"], "choices": [{"index": 0, "message": {"role": "assistant", "content": "successor answer"},
            "finish_reason": "stop"}], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

    client = openai.OpenAI(api_key=uuid.uuid4().hex, max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(respond)))
    try:
        with patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")), \
             patch.object(openai, "OpenAI", return_value=client), \
             patch.object(config, "api_key", return_value=uuid.uuid4().hex), \
             patch.object(vendor_call, "served_check", return_value="served"), \
             patch.object(reference_data_accessors, "resolve_live_model_ids", return_value=[SUCCESSOR]), \
             patch.object(adapters, "_executor", return_value="api"):
            previous = calls._calls_db().execute("SELECT COALESCE(MAX(rowid), 0) FROM calls").fetchone()[0]
            with warnings.catch_warnings(record=True):
                result = adapters.call(f"{PROVIDER}:{REQUESTED}", PROMPT, max_tokens=OUTPUT_TOKENS,
                                       intent="retired-successor-metered", retries=0, allow_metered_fallback=True,
                                       metered_only=metered_only, _coalesce_eligible=False)
            assert "substitution_notice" in result, (metered_only, sent, result)
            assert_retired_successor_disclosure(result, previous)
            assert sent[-1][0] == SUCCESSOR and sent[-1][1][0]["content"] == PROMPT
    finally:
        client.close()


def test_retired_successor_metered_only_provider_rejection():
    test_retired_successor_metered_provider_rejection(metered_only=True)


def test_retired_successor_codex_lane():
    lane = RetiredSuccessorLaneFixture()
    with patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")), \
         patch.object(vendor_call, "served_check", return_value="served"), \
         patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[SUCCESSOR]), \
         patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=[REQUESTED]), \
         patch.object(adapters, "_executor", return_value="codex"), \
         patch.object(adapters, "_lane_for", return_value=("codex", lane)), \
         patch.object(adapters, "_lane_too_big", return_value=False), \
         patch.object(adapters, "_lane_model_cooling", return_value=False):
        previous = calls._calls_db().execute("SELECT COALESCE(MAX(rowid), 0) FROM calls").fetchone()[0]
        with warnings.catch_warnings(record=True):
            result = adapters.call(f"{PROVIDER}:{REQUESTED}", PROMPT, max_tokens=OUTPUT_TOKENS,
                                   intent="retired-successor-codex", retries=0, no_metered_fallback=True)
        assert_retired_successor_disclosure(result, previous)
        assert lane.sent[-1] == (SUCCESSOR, PROMPT)


def test_codex_rejection_persists_classification_and_successor_notice():
    lane = RetiredSuccessorLaneFixture()
    substitute = vendor_call.served_substitute
    with patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")), \
         patch.object(vendor_call, "served_check", return_value="served"), \
         patch.object(vendor_call, "known_unserved_reason", return_value=None), \
         patch.object(vendor_call, "served_substitute", side_effect=lambda *args, **kwargs: substitute(*args, **kwargs) if kwargs.get("force") else (None, None)), \
         patch.object(reference_data_accessors, "resolve_lane_model_ids", return_value=[REQUESTED, SUCCESSOR]), \
         patch.object(reference_data_accessors, "resolve_lane_unserved_ids", side_effect=lambda *_: [REQUESTED] if lane.sent else []), \
         patch.object(adapters, "_executor", return_value="codex"), \
         patch.object(adapters, "_lane_for", return_value=("codex", lane)), \
         patch.object(adapters, "_lane_too_big", return_value=False), \
         patch.object(adapters, "_authoritative_lane_auth_status", return_value={"authed": True}), \
         patch.object(adapters, "_lane_model_cooling", return_value=False):
        previous = calls._calls_db().execute("SELECT COALESCE(MAX(rowid), 0) FROM calls").fetchone()[0]
        with warnings.catch_warnings(record=True):
            result = adapters.call(f"{PROVIDER}:{REQUESTED}", PROMPT, max_tokens=OUTPUT_TOKENS,
                                   intent="rejected-codex-successor-classification", retries=0,
                                   no_metered_fallback=True)
        assert lane.sent[0] == (REQUESTED, PROMPT) and lane.sent[-1] == (SUCCESSOR, PROMPT), (lane.sent, result)
        assert_retired_successor_disclosure(result, previous)
        assert result["substitution_notice"]["reason"] == "model_not_found"
        failure = calls._calls_db().execute(
            "SELECT disposition_reason, provider_error FROM calls WHERE rowid > ? AND outcome = ? AND model = ?",
            (previous, "lane_failure", REQUESTED),
        ).fetchone()
        assert failure and failure[0] == "model_not_served", failure
        assert json.loads(failure[1])["result"]["error_code"] == "model_not_found"


if __name__ == "__main__":
    gate.install(register_interpreter=False)
    if "--lane" not in sys.argv:
        test_retired_successor_metered_provider_rejection()
        test_retired_successor_metered_only_provider_rejection()
    if "--metered" not in sys.argv:
        test_retired_successor_codex_lane()
        test_codex_rejection_persists_classification_and_successor_notice()
