"""A prompt alone does not describe a call — the SYSTEM message and the output contract shape the answer.

WHY THIS GUARD EXISTS. call_io stored prompt + output and nothing about the request. Replaying those prompts
bare produced answers 10-32x larger than the originals, and the harness reported it as "median |token error|
1,107%" against the estimator. It was not the estimator. The originals were schema-forced -- one true answer was
the four tokens `NO`, another `{"shadow_parent":"ranitidine","confidence":"high"}` -- and replayed without
their contract the models wrote prose. The tell: the two intents whose originals were free-text landed at
-10% and -31%, while every schema-forced one blew out. A missing field, not a wrong number.

`fetch_openai` also took msgs[-1] alone, which keeps the question and discards the instructions.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-callio-request-shape-")
import os, sys, tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-reqshape-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

import json                                     # noqa: E402

from spendguard import callio, config                    # noqa: E402
from spendguard.store.call_corpus.content_compression import read_decoded_call_io_by_key  # noqa: E402

failures = 0


def check(label, ok, extra=""):
    global failures
    if not ok:
        failures += 1
    print(f"  [{'OK' if ok else 'FAIL'}] {label}" + (f"  — {extra}" if not ok and extra else ""))


SCHEMA = {"type": "json_schema", "json_schema": {"name": "verdict"}}
callio.record_io_sample("probe", "openai", "gpt-5.5", "batch_1", "cid_1", "is X a Y?", "NO", out_tok=4,
              system="Answer with exactly YES or NO.", req_schema=SCHEMA, req_max_tokens=16)

c = config.fresh_ledger_conn(callio._ensure_callio_schema)
data = read_decoded_call_io_by_key(c, "custom_id", "cid_1")
row = (data[2], data[3], data[5]) if data else None
check("the SYSTEM message is stored", row and row[0] == "Answer with exactly YES or NO.", str(row))
check("the output CONTRACT is stored", row and json.loads(row[1]) == SCHEMA, str(row[1] if row else None))
check("the request's max_tokens is stored", row and row[2] == 16, str(row[2] if row else None))

# A later capture that learns the shape must backfill a row that predates it -- strictly new information.
callio.record_io_sample("probe", "openai", "gpt-5.5", "batch_2", "cid_2", "q", "a", out_tok=3)
callio.record_io_sample("probe", "openai", "gpt-5.5", "batch_2", "cid_2", "q", "a", out_tok=3,
              system="sys-later", req_max_tokens=32)
data2 = read_decoded_call_io_by_key(c, "custom_id", "cid_2")
row2 = (data2[2], data2[5]) if data2 else None
check("a row captured before the shape existed is BACKFILLED, not left blank",
      row2 and row2[0] == "sys-later" and row2[1] == 32, str(row2))

class _StreamingResponse:
    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def iter_bytes(self):
        return ((line + "\n").encode() for line in self._lines)


class _Files:
    def __init__(self, payloads):
        self._payloads = payloads
        self.with_streaming_response = self

    def content(self, file_id):
        return _StreamingResponse(self._payloads[file_id])


class _Batches:
    @staticmethod
    def retrieve(_batch_id):
        return type("Batch", (), {"output_file_id": "out", "input_file_id": "in"})()


request_body = {
    "model": "gpt-5.5",
    "messages": [
        {"role": "system", "content": "Answer with exactly YES or NO."},
        {"role": "user", "content": "is X a Y?"},
    ],
    "response_format": SCHEMA,
    "max_tokens": 16,
}
output_line = json.dumps({
    "custom_id": "cid_wire",
    "response": {"body": {"choices": [{"message": {"content": "NO"}, "finish_reason": "stop"}],
                          "usage": {"completion_tokens": 4}}},
})
input_line = json.dumps({"custom_id": "cid_wire", "body": request_body})
fake_client = type("Client", (), {
    "batches": _Batches(),
    "files": _Files({"out": [output_line], "in": [input_line]}),
})()
added, error = callio.fetch_openai(fake_client, "batch_wire", "wire", "gpt-5.5", 10, 1)
wire_data = read_decoded_call_io_by_key(c, "custom_id", "cid_wire")
wire_row = (wire_data[0], wire_data[2], wire_data[3], wire_data[5]) if wire_data else None
check("fetch_openai records one sampled request without error", added == 1 and error is None)
check("fetch_openai keeps the system role and the question, dropping neither",
      wire_row and wire_row[0] == "is X a Y?" and wire_row[1] == "Answer with exactly YES or NO.", str(wire_row))
check("fetch_openai extracts the output contract", wire_row and json.loads(wire_row[2]) == SCHEMA, str(wire_row))
check("fetch_openai extracts the request's max_tokens", wire_row and wire_row[3] == 16, str(wire_row))

print(f"\n{'[FAIL]' if failures else 'OK'} test_callio_request_shape: {failures} failure(s)")
sys.exit(1 if failures else 0)
