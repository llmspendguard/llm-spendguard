"""Offline unit tests for the Anthropic Message Batch COLLECT path (callio.collect_message_batch) — the SETTLE twin
of submit.submit_message_batch. NO network, NO spend: the anthropic client is the shared _fake_anthropic fake, returning
canned retrieve()/results() objects mirroring the REAL SDK shape. Sets its OWN fake ANTHROPIC_API_KEY (the suite strips
real keys — else green-local / red-keyless-CI).

Pins:
  · a succeeded text result → results[custom_id] = joined text; usage summed on BOTH axes (in_tok AND out_tok);
  · a succeeded forced-tool/schema result → results[custom_id] = JSON of tool_use.input;
  · an errored result → failed[custom_id], never in results (no silent drop);
  · a result with no custom_id → anomalies (nothing to key it by);
  · a batch not ENDED (or with no results_url) → not_ready [batch_id], its results never pulled;
  · in_tok is the TOTAL read-side input = fresh + cache_read (the input half fetch_anthropic omits), summed + per-row to the corpus.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-message-batch-collect-")
import json
import os
import sys
import tempfile
from types import SimpleNamespace

os.environ["SPENDGUARD_HOME"] = os.environ.get("SPENDGUARD_HOME") or tempfile.mkdtemp(prefix="sg-msgcollect-")
os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
os.environ["ANTHROPIC_API_KEY"] = "sk-ant-test-FAKE"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from _fake_anthropic import (FakeAnthropic, FakeBatches, batch_obj, succeeded_text,   # noqa: E402
                             succeeded_tool, errored, result_no_custom_id)
from _script_checks import record_script_check
from spendguard import callio                                                          # noqa: E402

MODEL = "claude-haiku-4-5"


def main():
    fails = []


    fb = FakeBatches(
        batches={"b_ok": batch_obj("b_ok", "ended", 4),
                 "b_wait": batch_obj("b_wait", "in_progress", 0, results_url=None)},
        results={"b_ok": [
            succeeded_text("t1", "hello answer", 120, 30, cache_read=50),   # fresh 120 + cache_read 50 → total in_tok 170
            succeeded_tool("t2", {"label": "spam"}, 200, 15),
            SimpleNamespace(custom_id="json", result=SimpleNamespace(type="succeeded", message=SimpleNamespace(
                content=[SimpleNamespace(type="thinking", thinking="reasoned"),
                         SimpleNamespace(type="text", text='{"label":"ham"}')],
                stop_reason="end_turn", usage=SimpleNamespace(input_tokens=10, output_tokens=5,
                cache_read_input_tokens=0, cache_creation_input_tokens=0)))),
            SimpleNamespace(custom_id="cut", result=SimpleNamespace(type="succeeded", message=SimpleNamespace(
                content=[SimpleNamespace(type="text", text='{"label":')], stop_reason="max_tokens",
                usage=SimpleNamespace(input_tokens=10, output_tokens=5,
                cache_read_input_tokens=0, cache_creation_input_tokens=0)))),
            SimpleNamespace(custom_id="refused", result=SimpleNamespace(type="succeeded", message=SimpleNamespace(
                content=[SimpleNamespace(type="text", text='{"label":"misleading"}')], stop_reason="refusal",
                usage=SimpleNamespace(input_tokens=0, output_tokens=0,
                cache_read_input_tokens=0, cache_creation_input_tokens=0)))),
            errored("t3", "server overloaded"),
            result_no_custom_id(),
        ]})
    _orig = callio._anthropic_client
    callio._anthropic_client = lambda: FakeAnthropic(fb)
    try:
        out = callio.collect_message_batch(["b_ok", "b_wait"], "test:collect", MODEL, record_io=False)

        record_script_check(fails, "succeeded text → results[custom_id] = joined text", out["results"].get("t1") == "hello answer", str(out["results"].get("t1")))
        record_script_check(fails, "succeeded forced-tool → results[custom_id] = JSON of tool_use.input",
           out["results"].get("t2") == json.dumps({"label": "spam"}), str(out["results"].get("t2")))
        record_script_check(fails, "errored result → failed[custom_id], not in results", "t3" in out["failed"] and "t3" not in out["results"], str(out["failed"]))
        record_script_check(fails, "result with no custom_id → anomalies (nothing to key it by)", len(out["anomalies"]) == 1, str(out["anomalies"]))
        record_script_check(fails, "JSON text after thinking is collected", out["results"].get("json") == '{"label":"ham"}', str(out["results"]))
        record_script_check(fails, "cut-off JSON is failed, never complete", "cut" in out["failed"] and "cut" not in out["results"], str(out["failed"]))
        record_script_check(fails, "refusal text is failed, never complete", "refused" in out["failed"] and "refused" not in out["results"], str(out["failed"]))
        record_script_check(fails, "collected counts only complete rows", out["collected"] == 3, str(out["collected"]))
        record_script_check(fails, "not-ended batch → not_ready, results never pulled", out["not_ready"] == ["b_wait"], str(out["not_ready"]))
        record_script_check(fails, "usage includes complete and truncated rows", out["usage"]["in_tok"] == 390, str(out["usage"]["in_tok"]))
        record_script_check(fails, "usage.cache_read summed separately (50)", out["usage"]["cache_read"] == 50, str(out["usage"]["cache_read"]))
        record_script_check(fails, "usage.out_tok summed across succeeded", out["usage"]["out_tok"] == 55, str(out["usage"]["out_tok"]))

        out2 = callio.collect_message_batch("b_wait", "test:collect", MODEL, require_ready=False)
        record_script_check(fails, "no results_url → not_ready even with require_ready=False", out2["not_ready"] == ["b_wait"], str(out2["not_ready"]))

        # record_io=True captures REAL in_tok+out_tok into the corpus (monkeypatch the module-global recorder)
        captured = {}
        _real_rec = callio.record_io_sample

        def _spy(intent, provider, model, batch_id, cid, prompt, text, in_tok=0, out_tok=0):
            captured[cid] = (in_tok, out_tok)
            return True

        callio.record_io_sample = _spy
        try:
            fb.results_map = {"b_ok": [succeeded_text("r1", "x", 77, 9, cache_read=8)]}   # fresh 77 + cache_read 8 → 85
            callio.collect_message_batch("b_ok", "test:collect", MODEL, record_io=True)
        finally:
            callio.record_io_sample = _real_rec
        record_script_check(fails, "record_io=True captures REAL in_tok(total)+out_tok (both axes)", captured.get("r1") == (85, 9), str(captured.get("r1")))
    finally:
        callio._anthropic_client = _orig

    print(f"\n{'[FAIL]' if fails else 'OK'} test_message_batch_collect: {len(fails)} failure(s)")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
