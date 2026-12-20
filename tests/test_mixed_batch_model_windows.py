"""Each batch request is checked against its own model's context window."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-mixed-model-windows-")

import json
import io
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.generate.execution import submit
from spendguard.manage.admission import gate

SMALL_MODEL = "claude-haiku-4-5"
LARGE_MODEL = "claude-sonnet-4-6"
SMALL_INPUT = 100
LARGE_INPUT = 300_000
SMALL_WINDOW = 200_000
LARGE_WINDOW = 1_000_000
BATCH_CHAT_MODEL = "gpt-5.5"
BATCH_EMBED_MODEL = "text-embedding-3-small"
BATCH_OUTPUT_LIMIT = 64
BATCH_TEXT = "A message with several words."
BATCH_INSTRUCTION = "Be concise."
CHAT_ENDPOINT = "/v1/chat/completions"
RESPONSES_ENDPOINT = "/v1/responses"
EMBEDDINGS_ENDPOINT = "/v1/embeddings"
UNKNOWN_ENDPOINT = "/v1/unsupported-test-endpoint"
TINY_BATCH_CAP = "0.0001"
HIGH_BATCH_CAP = "1000"


def test_batch_endpoint_estimates_match_across_submit_and_upload():
    chat = {"url": CHAT_ENDPOINT, "body": {"model": BATCH_CHAT_MODEL,
            "messages": [{"role": "system", "content": BATCH_INSTRUCTION},
                         {"role": "user", "content": BATCH_TEXT}], "max_tokens": BATCH_OUTPUT_LIMIT}}
    responses = {"url": RESPONSES_ENDPOINT, "body": {"model": BATCH_CHAT_MODEL,
                 "instructions": BATCH_INSTRUCTION, "input": BATCH_TEXT, "max_output_tokens": BATCH_OUTPUT_LIMIT}}
    embedding = {"url": EMBEDDINGS_ENDPOINT, "body": {"model": BATCH_EMBED_MODEL, "input": BATCH_TEXT}}
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "requests.jsonl"
        estimates = []
        for row in (chat, responses, embedding):
            payload = json.dumps(row)
            path.write_text(payload, encoding="utf-8")
            estimates.append((submit.estimate_submission_jsonl_cost(
                path, row["body"]["model"], avg_out_tokens=BATCH_OUTPUT_LIMIT),
                gate._estimate_openai_jsonl(payload.encode(), declared_out=BATCH_OUTPUT_LIMIT)))
        for submit_estimate, gate_estimate in estimates:
            for field in ("in_tok", "out_tok", "cost"):
                assert submit_estimate[field] == gate_estimate[field], (field, submit_estimate, gate_estimate)
        for entry in range(2):
            for field in ("in_tok", "out_tok", "cost"):
                assert estimates[0][entry][field] == estimates[1][entry][field]
        assert estimates[2][0]["in_tok"] > 0 and estimates[2][0]["out_tok"] == 0
        assert estimates[2][0]["cost"] > 0


def test_batch_unknown_endpoint_is_refused_by_both_estimators():
    row = {"url": UNKNOWN_ENDPOINT, "body": {"model": BATCH_CHAT_MODEL, "input": BATCH_TEXT}}
    payload = json.dumps(row)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "requests.jsonl"
        path.write_text(payload, encoding="utf-8")
        for estimate in (lambda: submit.estimate_submission_jsonl_cost(path, BATCH_CHAT_MODEL),
                         lambda: gate._estimate_openai_jsonl(payload.encode())):
            try:
                estimate()
            except ValueError as error:
                assert UNKNOWN_ENDPOINT in str(error)
            else:
                raise AssertionError(f"unknown endpoint {UNKNOWN_ENDPOINT} was accepted")


def test_batch_upload_refuses_unknown_endpoint():
    payload = json.dumps({"url": UNKNOWN_ENDPOINT, "body": {"model": BATCH_CHAT_MODEL, "input": BATCH_TEXT}})
    try:
        gate._gate_openai_files({"purpose": "batch", "file": io.BytesIO(payload.encode())})
    except ValueError as error:
        assert UNKNOWN_ENDPOINT in str(error)
    else:
        raise AssertionError(f"upload accepted unknown endpoint {UNKNOWN_ENDPOINT}")


def test_batch_upload_guard_enforces_missing_and_unsupported_endpoint():
    body = {"model": BATCH_CHAT_MODEL, "messages": [{"role": "user", "content": BATCH_TEXT}],
            "max_tokens": BATCH_OUTPUT_LIMIT}
    with patch.dict(os.environ, {"GATE_CAP": HIGH_BATCH_CAP, "GATE_FORCE": "0"}, clear=False):
        for name in ("GATE_ALLOW", "GATE_DISABLE"):
            os.environ.pop(name, None)
        def guarded_upload(row):
            gate._guard(gate._gate_openai_files,
                        {"purpose": "batch", "file": io.BytesIO(json.dumps(row).encode())}, ())
        guarded_upload({"body": body})
        os.environ["GATE_CAP"] = TINY_BATCH_CAP
        for force in (None, "0"):
            if force is None:
                os.environ.pop("GATE_FORCE", None)
            else:
                os.environ["GATE_FORCE"] = force
            row = {"body": body}
            try:
                guarded_upload(row)
            except gate.SpendGateRefused:
                pass
            else:
                raise AssertionError(f"unsafe upload admitted: {row}")
            os.environ["GATE_RT_BUDGET"] = TINY_BATCH_CAP
            try:
                gate._rt_precheck_guard(gate._est_oai_chat, body)
            except gate.SpendGateRefused:
                pass
            else:
                raise AssertionError("over-cap realtime request admitted")


def test_batch_upload_guard_refuses_unsupported_endpoint():
    payload = json.dumps({"url": UNKNOWN_ENDPOINT, "body": {"model": BATCH_CHAT_MODEL, "input": BATCH_TEXT}})
    try:
        gate._guard(gate._gate_openai_files, {"purpose": "batch", "file": io.BytesIO(payload.encode())}, ())
    except gate.SpendGateRefused:
        pass
    else:
        raise AssertionError(f"guard admitted unsupported endpoint {UNKNOWN_ENDPOINT}")


def test_mixed_batch_checks_each_model_window():
    def check_window(model, tokens, requests, per_item_max=None):
        limit = {SMALL_MODEL: SMALL_WINDOW, LARGE_MODEL: LARGE_WINDOW}[model]
        return {"model": model} if per_item_max > limit else {}

    rows = [{"params": {"model": model, "messages": [{"content": size}], "max_tokens": 1}}
            for model, size in ((SMALL_MODEL, SMALL_INPUT), (LARGE_MODEL, LARGE_INPUT))]
    openai_rows = [{"url": "/v1/chat/completions", "body": row["params"]} for row in rows]
    with patch.object(gate, "_content_tokens", side_effect=lambda content, **kwargs: content), \
         patch("spendguard.content_tokens.count_detail", side_effect=lambda content, **kwargs: (content, {"images": 0, "pdf_pages": 0})), \
         patch.object(gate, "_warn_implausible", side_effect=check_window), \
         patch.object(gate.pricing, "batch_cost", return_value=1):
        anthropic = gate._estimate_anthropic_requests(rows)
        openai = gate._estimate_openai_jsonl("\n".join(map(json.dumps, openai_rows)).encode())
    assert not anthropic["implausible"]
    assert not openai["implausible"]

    rows[0]["params"]["messages"][0]["content"] = LARGE_INPUT
    with patch.object(gate, "_content_tokens", side_effect=lambda content, **kwargs: content), \
         patch("spendguard.content_tokens.count_detail", side_effect=lambda content, **kwargs: (content, {"images": 0, "pdf_pages": 0})), \
         patch.object(gate, "_warn_implausible", side_effect=check_window), \
         patch.object(gate.pricing, "batch_cost", return_value=1):
        assert gate._estimate_anthropic_requests(list(reversed(rows)))["implausible"]["model"] == SMALL_MODEL
        assert gate._estimate_openai_jsonl("\n".join(map(json.dumps, reversed(openai_rows))).encode())["implausible"]["model"] == SMALL_MODEL


def test_mixed_batch_missing_model_is_not_borrowed():
    rows = [{"params": {"model": SMALL_MODEL, "messages": [], "max_tokens": 1}},
            {"params": {"messages": [], "max_tokens": 1}}]
    for estimate, payload in ((gate._estimate_anthropic_requests, rows),
                              (gate._estimate_openai_jsonl, "\n".join(
                                  json.dumps({"url": "/v1/chat/completions", "body": row["params"]})
                                  for row in rows).encode())):
        try:
            estimate(payload)
        except ValueError:
            pass
        else:
            raise AssertionError("a row without a model must not borrow a prior model")


if __name__ == "__main__":
    test_batch_upload_guard_enforces_missing_and_unsupported_endpoint()
    test_batch_upload_guard_refuses_unsupported_endpoint()
    test_batch_upload_refuses_unknown_endpoint()
    test_batch_endpoint_estimates_match_across_submit_and_upload()
    test_batch_unknown_endpoint_is_refused_by_both_estimators()
    test_mixed_batch_missing_model_is_not_borrowed()
    test_mixed_batch_checks_each_model_window()
