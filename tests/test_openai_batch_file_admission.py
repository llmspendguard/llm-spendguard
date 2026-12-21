"""OpenAI batch admission must estimate each input file once across SDK surfaces."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-openai-batch-file-")

import asyncio
import io
import json
import os
import subprocess
import sys
import uuid
from unittest.mock import patch

import httpx
import openai

from spendguard import gate
from spendguard.gate import SpendGateRefused

FILE_CONTENT = b'{"custom_id":"item","body":{"model":"model"}}\n'
ESTIMATE = {"cost": 1, "model": "model", "provider": "openai", "requests": 1}
READ_ERROR = "file content unavailable"


def _batch_file_transport(file_id, *, unreadable=False):
    observed = {"reads": 0, "submits": 0}

    def respond(request):
        parts = request.url.path.strip("/").split("/")
        if parts[-1] == "content":
            observed["reads"] += 1
            return httpx.Response(404 if unreadable else 200, content=READ_ERROR.encode() if unreadable else FILE_CONTENT)
        if parts[-1] == "files":
            return httpx.Response(200, json={"id": file_id, "object": "file", "bytes": len(FILE_CONTENT),
                                             "created_at": 0, "filename": "input", "purpose": "batch"})
        if parts[-1] == "batches":
            observed["submits"] += 1
            return httpx.Response(200, json={"id": uuid.uuid4().hex, "object": "batch", "status": "validating",
                                             "input_file_id": file_id, "endpoint": "/v1/chat/completions",
                                             "completion_window": "24h", "created_at": 0})
        raise AssertionError(request.url.path)

    return httpx.MockTransport(respond), observed


def _batch_file_fake_estimate(content, **_kwargs):
    assert content == FILE_CONTENT
    return dict(ESTIMATE)


def _batch_file_gate_patches(bookings, records, *, real_booking=False):
    from contextlib import ExitStack
    stack = ExitStack()
    stack.enter_context(patch.object(gate, "_disabled", return_value=False))
    stack.enter_context(patch.object(gate, "_estimate_openai_jsonl", side_effect=_batch_file_fake_estimate))
    stack.enter_context(patch.object(gate, "_meta_gate", return_value=False))
    for name in ("_batch1_check", "_bulkgate_check", "_budget_check", "_decide", "_worst_case_check"):
        stack.enter_context(patch.object(gate, name))
    if real_booking:
        from spendguard import config
        stack.enter_context(patch.object(config, "budget_backend", return_value="sqlite"))
    else:
        stack.enter_context(patch.object(gate, "record_accepted_batch_estimate", side_effect=bookings.append))
    stack.enter_context(patch.object(gate, "_log", side_effect=records.append))
    stack.enter_context(patch.dict(os.environ, {"GATE_FORCE": "0"}))
    return stack


def test_openai_batch_uploaded_file_is_booked_once_on_resubmit():
    file_id = uuid.uuid4().hex
    transport, observed = _batch_file_transport(file_id)
    bookings, records = [], []
    with _batch_file_gate_patches(bookings, records):
        gate.install()
        with openai.OpenAI(api_key=uuid.uuid4().hex, http_client=httpx.Client(transport=transport)) as client:
            uploaded = client.files.create(file=io.BytesIO(FILE_CONTENT), purpose="batch")
            for _ in range(2):
                client.batches.create(input_file_id=uploaded.id, endpoint="/v1/chat/completions", completion_window="24h")
    assert observed["submits"] == 2
    assert len(bookings) == 1, bookings


def test_openai_batch_external_file_is_read_and_booked_once():
    file_id = uuid.uuid4().hex
    transport, observed = _batch_file_transport(file_id)
    bookings, records = [], []
    with _batch_file_gate_patches(bookings, records):
        gate.install()
        with openai.OpenAI(api_key=uuid.uuid4().hex, http_client=httpx.Client(transport=transport)) as client:
            for _ in range(2):
                client.batches.create(input_file_id=file_id, endpoint="/v1/chat/completions", completion_window="24h")
    assert observed["reads"] >= 1, observed
    assert observed["submits"] == 2
    assert len(bookings) == 1, bookings


def test_openai_batch_unreadable_file_refuses_or_records_force():
    file_id = uuid.uuid4().hex
    transport, observed = _batch_file_transport(file_id, unreadable=True)
    bookings, records = [], []
    with _batch_file_gate_patches(bookings, records):
        gate.install()
        with openai.OpenAI(api_key=uuid.uuid4().hex, http_client=httpx.Client(transport=transport)) as client:
            try:
                client.batches.create(input_file_id=file_id, endpoint="/v1/chat/completions", completion_window="24h")
            except SpendGateRefused as error:
                assert "estimate" in str(error).lower()
            else:
                raise AssertionError("unreadable file was submitted")
            assert observed["submits"] == 0
            with patch.dict(os.environ, {"GATE_FORCE": "1"}):
                client.batches.create(input_file_id=file_id, endpoint="/v1/chat/completions", completion_window="24h")
    assert observed["submits"] == 1
    assert {record.get("decision") for record in records} >= {"estimate_unavailable_refused", "estimate_unavailable_override"}


def test_async_openai_batch_external_file_is_read_and_booked_once():
    async def run_case():
        file_id = uuid.uuid4().hex
        transport, observed = _batch_file_transport(file_id)
        bookings, records = [], []
        with _batch_file_gate_patches(bookings, records):
            gate.install()
            async with openai.AsyncOpenAI(api_key=uuid.uuid4().hex, http_client=httpx.AsyncClient(transport=transport)) as client:
                for _ in range(2):
                    await client.batches.create(input_file_id=file_id, endpoint="/v1/chat/completions", completion_window="24h")
        assert observed["reads"] >= 1, observed
        assert observed["submits"] == 2
        assert len(bookings) == 1, bookings
    asyncio.run(run_case())


def _batch_file_durable_child(file_id):
    transport, _observed = _batch_file_transport(file_id)
    with _batch_file_gate_patches([], [], real_booking=True):
        gate.install()
        with openai.OpenAI(api_key=uuid.uuid4().hex, http_client=httpx.Client(transport=transport)) as client:
            client.batches.create(input_file_id=file_id, endpoint="/v1/chat/completions", completion_window="24h")


def test_openai_batch_file_dedup_survives_concurrent_processes():
    from spendguard import budget

    file_id = uuid.uuid4().hex
    env = dict(os.environ, SG_BATCH_FILE_CHILD=file_id)
    children = [subprocess.Popen([sys.executable, __file__], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                for _ in range(2)]
    try:
        for child in children:
            stdout, stderr = child.communicate(timeout=60)
            assert child.returncode == 0, (stdout, stderr)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.communicate()
    rows = budget._ledger().query()
    batch_rows = [row for row in rows if row.get("batch_usd") and float(row["batch_usd"]) == ESTIMATE["cost"]]
    assert len(batch_rows) == 1, batch_rows


if __name__ == "__main__":
    if os.environ.get("SG_BATCH_FILE_CHILD"):
        _batch_file_durable_child(os.environ["SG_BATCH_FILE_CHILD"])
        sys.exit(0)
    failures = []
    for check in (test_openai_batch_uploaded_file_is_booked_once_on_resubmit,
                  test_openai_batch_external_file_is_read_and_booked_once,
                  test_openai_batch_unreadable_file_refuses_or_records_force,
                  test_async_openai_batch_external_file_is_read_and_booked_once,
                  test_openai_batch_file_dedup_survives_concurrent_processes):
        try:
            check()
        except Exception as error:
            failures.append((check.__name__, repr(error)))
    if failures:
        raise AssertionError(json.dumps(failures))
