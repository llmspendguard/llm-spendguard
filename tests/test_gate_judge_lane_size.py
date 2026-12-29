"""Offline checks for model and lane sizing of gate judge evidence."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gate-judge-size-")
from unittest import mock  # noqa: E402
import contextlib  # noqa: E402
import json  # noqa: E402

from spendguard.generate import execution  # noqa: E402
from spendguard.generate.execution import vendor_call  # noqa: E402
from spendguard.manage.admission import billed_ceiling_scope, sample_judging  # noqa: E402
from spendguard.manage.admission.spend_refusal_error import LaneUnavailableRefusal  # noqa: E402

# The fit check now includes the judge's system text and schema, so the whole first chunk needs this window.
LANE_WINDOW = 2000
MODEL_WINDOW = 100000
SAMPLE_SIZE = 400


def test_gate_batches_fit_catalog_and_lane_and_keep_whole_items():
    samples = [f"item-{i}:" + chr(65 + i) * SAMPLE_SIZE for i in range(4)]
    with mock.patch.object(execution, "resolve_output_budget", return_value=1), \
         mock.patch.object(execution, "resolve_safe_input_chars", return_value=MODEL_WINDOW), \
         mock.patch.object(execution, "judge_lane_prompt_fits", side_effect=lambda model, prompt: len(prompt) < LANE_WINDOW):
        plan = sample_judging._plan_sample_judge_requests("judge", "each output passes", samples,
                                                          billed_ceiling_scope._eval_prompt_fits, {})
    assert plan["method"] == "chunked" and plan["failure"] is None, plan
    chunks = [request["chunk"] for request in plan["requests"] if request["kind"] == "chunk"]
    assert len(chunks) > 1
    assert [entry["item"] for chunk in chunks for entry in chunk] == samples

    def fake_judge(model, prompt, **kwargs):
        assert len(prompt) < LANE_WINDOW
        if "decidable" in kwargs["schema"].get("properties", {}):
            payload = {"decidable": True, "criterion": "each output passes", "aggregation": "all",
                       "minimum_fraction": None, "allows_exemptions": False}
        else:
            items = json.loads(prompt.split("\nITEMS:\n", 1)[1])
            payload = {"items": [{"key": item["key"], "result": "fail" if item["key"] == 3 else "pass",
                                   "finding": "checked"} for item in items]}
        return {"text": json.dumps(payload)}

    with mock.patch.object(execution, "resolve_output_budget", return_value=1), \
         mock.patch.object(execution, "resolve_safe_input_chars", return_value=MODEL_WINDOW), \
         mock.patch.object(execution, "judge_lane_prompt_fits", side_effect=lambda model, prompt: len(prompt) < LANE_WINDOW):
        verdict = sample_judging._run_whole_sample_eval(
            "sig", "each output passes", samples, "judge", True, "meta", billed_ceiling_scope._eval_prompt_fits,
            {}, "system", lambda result: result, lambda result: json.loads(result["text"]), fake_judge,
            lambda **kwargs: contextlib.nullcontext(), lambda *args, **kwargs: None, LaneUnavailableRefusal, 1)
    assert not verdict["pass"] and verdict["score"] == 0.75 and verdict["calls"] > 2


def test_catalog_window_limits_full_judge_prompt():
    with mock.patch.object(execution, "resolve_output_budget", return_value=1), \
         mock.patch.object(execution, "resolve_safe_input_chars", return_value=LANE_WINDOW), \
         mock.patch.object(execution, "judge_lane_prompt_fits", return_value=True):
        assert not billed_ceiling_scope._eval_prompt_fits("judge", "x" * LANE_WINDOW, {})


def test_oversized_sample_names_its_index():
    plan = sample_judging._plan_sample_judge_requests("judge", "bar", ["small", "oversized"],
        lambda model, prompt, schema: "oversized" not in prompt, {})
    assert "item 1" in plan["failure"]


FAN_COMPATIBILITY_VENDOR_COUNT = 2


def test_fan_budget_tracker_accepts_historical_vendor_count():
    allow, record = vendor_call._fan_budget_tracker(None, FAN_COMPATIBILITY_VENDOR_COUNT)
    assert callable(allow) and callable(record)


def test_size_refusal_reports_measurement_without_login():
    for window, expected in ((None, "window unknown for model judge"), (MODEL_WINDOW, f"{MODEL_WINDOW} tokens")):
        with mock.patch("spendguard.analyze.measurement.record_decision") as recorded, \
             mock.patch("spendguard.store.reference_data.model_record",
                        return_value={"context_window": {"value": window}}):
            try:
                vendor_call._record_lane_metering_transition("codex", "too-big", "judge", prompt_chars=1200,
                                                            lane_window_chars=1000)
            except LaneUnavailableRefusal as exc:
                message = str(exc)
                assert "1200 chars" in message and "~300 estimated tokens" in message
                assert "lane limit 1000 chars" in message
                assert expected in message and "None" not in message
                assert "advisor.lane_models" in message and "split" in message and "login" not in message
                assert message.split("; fix:", 1)[1] in recorded.call_args.kwargs["why"]
            else:
                raise AssertionError("size refusal was not raised")


if __name__ == "__main__":
    test_gate_batches_fit_catalog_and_lane_and_keep_whole_items()
    test_catalog_window_limits_full_judge_prompt()
    test_oversized_sample_names_its_index()
    test_fan_budget_tracker_accepts_historical_vendor_count()
    test_size_refusal_reports_measurement_without_login()
