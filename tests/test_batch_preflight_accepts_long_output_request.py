"""Offline real-SDK proofs for first-request batch preflight."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-batch-preflight-accepts-long-output-request-")
import json
from importlib.resources import files
import os
import tempfile
import uuid
from unittest.mock import patch

os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
os.environ["ANTHROPIC_API_KEY"] = uuid.uuid4().hex

import anthropic  # noqa: E402
import openai  # noqa: E402
import httpx2 as httpx  # noqa: E402
from spendguard import gate, submit  # noqa: E402
from spendguard.generate.execution import vendor_call  # noqa: E402
from spendguard.manage.admission import bulkgate  # noqa: E402

CATALOG = json.loads(files("spendguard.store.reference_data").joinpath("model_catalog.json").read_text())["models"]
PROBE_MODEL = CATALOG["claude-sonnet-4-5"]["id"]
ALTERNATE_MODEL = CATALOG["claude-opus-4-5"]["id"]
LONG_OUTPUT = 128000
EXPECTED_OUTPUT = 1
PROBE_CAP = 16
OPENAI_MODEL = CATALOG["gpt-6.1-terra"]["id"]
PROBE_TEXT = "offline request"
BATCH_ID = "offline-batch"
BATCH_CREATED_AT = "2025-01-01T00:00:00Z"
BATCH_EXPIRES_AT = "2025-01-02T00:00:00Z"
EVENT = {"type": "message_start", "message": {"id": "msg_offline", "type": "message", "role": "assistant", "model": PROBE_MODEL, "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 0}}}


class PreflightEventStream(httpx.SyncByteStream):
    def __init__(self):
        self.closed = False
        self.events_read = 0

    def __iter__(self):
        self.events_read += 1
        yield f"event: message_start\ndata: {json.dumps(EVENT)}\n\n".encode()
        self.events_read += 1
        yield b"event: message_stop\ndata: {\"type\": \"message_stop\"}\n\n"

    def close(self):
        self.closed = True


def test_long_batch_probe_real_sdk(mode="apply"):
    requests_seen = []
    event_stream = PreflightEventStream()
    batch, _ = submit.build_message_batch_requests(submit._assign_batch_ordinals([PROBE_TEXT]), PROBE_MODEL)
    body = batch[0]["params"]
    assert body["max_tokens"] > PROBE_CAP, body
    original = json.dumps(batch, separators=(",", ":")).encode()
    real_client = anthropic.Anthropic

    def serve_preflight_request(request):
        payload = json.loads(request.content)
        requests_seen.append(payload)
        if "requests" in payload:
            assert json.dumps(payload["requests"], separators=(",", ":")).encode() == original
            return httpx.Response(200, json={"id": BATCH_ID, "type": "message_batch", "processing_status": "in_progress", "request_counts": {"processing": 1, "succeeded": 0, "errored": 0, "canceled": 0, "expired": 0}, "created_at": BATCH_CREATED_AT, "expires_at": BATCH_EXPIRES_AT, "archived_at": None, "cancel_initiated_at": None, "ended_at": None, "results_url": None})
        assert payload.get("stream") is True, payload
        assert payload["max_tokens"] == PROBE_CAP and payload["model"] == PROBE_MODEL, payload
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=event_stream)

    def make_inprocess_anthropic(**kwargs):
        return real_client(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(serve_preflight_request)))

    with patch.dict(os.environ, {"SPENDGUARD_AUTOTUNE": mode}), \
         patch.object(gate, "_rt_precheck", wraps=gate._rt_precheck) as admission, \
         patch.object(gate, "_record_rt", wraps=gate._record_rt) as recording, \
         patch.object(bulkgate, "maxtokens", return_value={"recommend": PROBE_CAP}), \
         patch.object(anthropic, "Anthropic", side_effect=make_inprocess_anthropic):
        result = submit.submit_message_batch([PROBE_TEXT], PROBE_MODEL, expected_out_tokens=EXPECTED_OUTPUT)
    assert result["batch_id"] == BATCH_ID, result
    assert admission.call_count == 1 and recording.call_count == 1, (admission.call_count, recording.call_count)
    assert admission.call_args.args[1:] == gate._est_anth_msg({**body, "max_tokens": PROBE_CAP}), admission.call_args
    assert len(requests_seen) == 2, requests_seen
    assert event_stream.closed and event_stream.events_read == 1


def test_openai_batch_probe_real_sdk(mode="apply"):
    requests_seen = []
    real_client = openai.OpenAI

    def serve_openai_preflight(request):
        path = request.url.path
        if path.endswith("/chat/completions"):
            body = json.loads(request.content)
            requests_seen.append(body)
            return httpx.Response(200, json={"id": BATCH_ID, "object": "chat.completion", "created": 0,
                "model": OPENAI_MODEL, "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop"}], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
        if path.endswith("/files"):
            return httpx.Response(200, json={"id": BATCH_ID, "object": "file", "bytes": 1,
                "created_at": 0, "filename": "batch.jsonl", "purpose": "batch"})
        if path.endswith("/batches"):
            return httpx.Response(200, json={"id": BATCH_ID, "object": "batch", "endpoint": "/v1/chat/completions",
                "input_file_id": BATCH_ID, "completion_window": "24h", "status": "validating", "created_at": 0})
        raise AssertionError(path)

    def make_inprocess_openai(**kwargs):
        return real_client(**kwargs, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(serve_openai_preflight)))

    with patch.dict(os.environ, {"SPENDGUARD_AUTOTUNE": mode, "OPENAI_API_KEY": uuid.uuid4().hex}), \
         patch.object(gate, "_rt_precheck", wraps=gate._rt_precheck) as admission, \
         patch.object(gate, "_record_rt", wraps=gate._record_rt) as recording, \
         patch.object(openai, "OpenAI", side_effect=make_inprocess_openai):
        result = submit.submit_chat_tasks([PROBE_TEXT], OPENAI_MODEL, avg_out_tokens=EXPECTED_OUTPUT)
    assert result["batch_id"] == BATCH_ID, result
    assert len(requests_seen) == 1, requests_seen
    assert requests_seen[0]["max_completion_tokens"] == PROBE_CAP, requests_seen
    assert result.get("estimate"), result
    assert admission.call_count == 1 and recording.call_count == 1, (admission.call_count, recording.call_count)
    assert admission.call_args.args[1:] == gate._est_oai_chat(requests_seen[0]), admission.call_args
    assert admission.call_args.args[-1] == PROBE_CAP, admission.call_args



def test_uncapped_jsonl_probe_preserves_uploaded_bytes():
    import sys
    import types
    from spendguard import models

    body = {"model": OPENAI_MODEL, "messages": [{"role": "user", "content": PROBE_TEXT}]}
    original = (json.dumps({"custom_id": "offline", "method": "POST", "url": "/v1/chat/completions", "body": body}) + "\n").encode()
    probes, uploads = [], []
    def client(**kwargs):
        return types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=lambda **kw: probes.append(kw))),
            files=types.SimpleNamespace(create=lambda **kw: (uploads.append(kw["file"].read()) or types.SimpleNamespace(id=BATCH_ID))),
            batches=types.SimpleNamespace(create=lambda **kw: types.SimpleNamespace(id=BATCH_ID)))
    with tempfile.NamedTemporaryFile() as file:
        file.write(original)
        file.flush()
        with patch.dict(sys.modules, {"openai": types.SimpleNamespace(OpenAI=client)}):
            submit.guarded_submit(file.name, OPENAI_MODEL, None, avg_out_tokens=EXPECTED_OUTPUT)
    assert len(probes) == 1 and probes[0][models.tokens_param(OPENAI_MODEL, dialect="openai")] == PROBE_CAP, probes
    assert uploads == [original], uploads


def test_uncapped_anthropic_probe():
    import contextlib
    import types
    probes = []
    @contextlib.contextmanager
    def create(**kwargs):
        probes.append(kwargs)
        yield iter([object()])
    with patch.object(anthropic, "Anthropic", return_value=types.SimpleNamespace(messages=types.SimpleNamespace(create=create))):
        result = submit._preflight_first_request("anthropic", {"params": {"model": PROBE_MODEL, "messages": []}}, "/v1/messages")
    assert result["ok"] and len(probes) == 1 and probes[0]["max_tokens"] == PROBE_CAP, (result, probes)

def test_preflight_hint_origin_and_identity():
    request = {"params": {"model": PROBE_MODEL, "max_tokens": LONG_OUTPUT, "messages": [{"role": "user", "content": PROBE_TEXT}]}}
    def unexpected_transport(req):
        raise AssertionError("SDK refusal must precede transport")
    sdk = anthropic.Anthropic(api_key=uuid.uuid4().hex, http_client=httpx.Client(transport=httpx.MockTransport(unexpected_transport)))
    try:
        sdk.messages.create(**request["params"])
    except ValueError as exc:
        sdk_refusal = exc
    else:
        raise AssertionError("SDK did not refuse the long non-streaming request")
    def refusal_client(**kwargs):
        raise sdk_refusal
    with patch.object(anthropic, "Anthropic", side_effect=refusal_client), patch.object(vendor_call, "closest_served", return_value=(ALTERNATE_MODEL, [])):
        result = submit._preflight_first_request("anthropic", request, "/v1/messages")
    assert "Streaming is required" in result["error"] and not result["hint"], result
    def unknown_response(req):
        return httpx.Response(404, json={"type": "error", "error": {"type": "not_found_error", "message": f"model: {PROBE_MODEL}"}})
    real_client = anthropic.Anthropic
    def unknown_client(**kwargs):
        return real_client(**kwargs, max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(unknown_response)))
    with patch.object(anthropic, "Anthropic", side_effect=unknown_client):
        for suggestion in (PROBE_MODEL, ALTERNATE_MODEL):
            with patch.object(vendor_call, "closest_served", return_value=(suggestion, [])):
                result = submit._preflight_first_request("anthropic", request, "/v1/messages")
            assert ("did you mean" in result["hint"]) == (suggestion != PROBE_MODEL), result


def test_preflight_gate_path():
    assert getattr(anthropic.resources.messages.Messages.create, "_spend_gated", False)
    assert callable(gate._est_anth_msg) and callable(gate._rt_precheck) and callable(gate._record_rt)


def test_refusing_model_batch_wire_uses_json_format():
    model = CATALOG["claude-opus-5-6"]["id"]
    schema = {"type": "object", "additionalProperties": False, "required": ["answer"],
              "properties": {"answer": {"type": "string"}}}
    rows, _ = submit.build_message_batch_requests([PROBE_TEXT], model, schema=schema)
    observed = []

    def serve_batch(request):
        observed.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": BATCH_ID, "type": "message_batch", "processing_status": "in_progress",
            "request_counts": {"processing": 1, "succeeded": 0, "errored": 0, "canceled": 0, "expired": 0},
            "created_at": BATCH_CREATED_AT, "expires_at": BATCH_EXPIRES_AT,
            "archived_at": None, "cancel_initiated_at": None, "ended_at": None, "results_url": None,
        })

    client = anthropic.Anthropic(api_key=uuid.uuid4().hex, max_retries=0,
                                 http_client=httpx.Client(transport=httpx.MockTransport(serve_batch)))
    try:
        client.messages.batches.create(requests=rows)
    finally:
        client.close()
    assert len(observed) == 1
    params = observed[0]["requests"][0]["params"]
    assert "tool_choice" not in params
    assert params["output_config"]["format"]["type"] == "json_schema"
    assert params["output_config"]["effort"] == "medium"


def main():
    for mode in ("apply", ""):
        test_long_batch_probe_real_sdk(mode)
        test_openai_batch_probe_real_sdk(mode)
    test_uncapped_jsonl_probe_preserves_uploaded_bytes()
    test_uncapped_anthropic_probe()
    test_preflight_hint_origin_and_identity()
    test_preflight_gate_path()
    test_refusing_model_batch_wire_uses_json_format()
    print("OK test_batch_preflight_accepts_long_output_request")


if __name__ == "__main__":
    main()
