"""Lane deadlines reflect prompt size and respect an explicit caller deadline."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-lane-prompt-deadline-")

from types import SimpleNamespace
from unittest.mock import patch
import json

from spendguard import adapters
from spendguard.generate.execution import vendor_call
from spendguard.manage.admission import admission_accessors
from spendguard.store.call_corpus import call_corpus_accessors

SHORT_PROMPT = "x" * 100
LONG_PROMPT = "x" * 10000
LANE_DEFAULT_S = 3000            # the limit of a call that states no timeout
LANE_CEILING_S = 4000            # the limit of a timeout the caller states
CALLER_BOUND_S = 30
OUTPUT_TOKENS = 100
SYSTEM_TEXT = "system instructions"
JOB_INTENT = "lane-deadline-sizing-test"


def test_lane_prompt_sizes_and_caller_bound():
    budgets = []
    def capture_lane_budget(prompt, **kwargs):
        budgets.append(kwargs["timeout"])
        return {"text": "ok", "in_tok": 1, "out_tok": 1, "latency": 0.1}

    lane = SimpleNamespace(TIMEOUT_S=LANE_DEFAULT_S, run_prompt=capture_lane_budget)
    def measured_latency(*, near_chars, **kwargs):
        return {"n": 5, "p99": near_chars / 10}

    with (patch.object(adapters, "_lane_for", return_value=("zai-coding", lane)),
          patch.object(adapters, "_lane_too_big", return_value=False),
          patch.object(adapters.config, "lane_deadline_ceiling_s", return_value=LANE_CEILING_S),
          patch.object(adapters, "_lane_model_cooling", return_value=False),
          patch.object(admission_accessors, "resolve_latency", side_effect=measured_latency)):
        for prompt, timeout, basis in ((SHORT_PROMPT, None, "measured_latency"),
                                       (LONG_PROMPT, None, "measured_latency"),
                                       (LONG_PROMPT, CALLER_BOUND_S, "caller_timeout")):
            result = adapters.call("zai:glm-5.2", prompt, max_tokens=OUTPUT_TOKENS, timeout_s=timeout,
                                   _no_guard=True, _route=False, no_substitution=True,
                                   no_metered_fallback=True)
            assert result.get("text") == "ok", result
            assert result["deadline_basis"] == basis
            assert result["applied_deadline_s"] >= budgets[-1] > 0
    assert budgets[1] - budgets[0] > CALLER_BOUND_S, budgets
    assert 0 < budgets[2] <= CALLER_BOUND_S, budgets


def test_lane_deadline_unknown_ceiling_and_system_size():
    budgets = []
    lane = SimpleNamespace(TIMEOUT_S=LANE_DEFAULT_S, run_prompt=lambda prompt, **kwargs: (
        budgets.append(kwargs["timeout"]) or {"text": "ok", "in_tok": 1, "out_tok": 1, "latency": 0.1}))
    with (patch.object(adapters, "_lane_for", return_value=("zai-coding", lane)),
          patch.object(adapters, "_lane_too_big", return_value=False),
          patch.object(adapters.config, "lane_deadline_ceiling_s", return_value=LANE_CEILING_S),
          patch.object(adapters, "_lane_model_cooling", return_value=False),
          patch.object(vendor_call, "time_budget", side_effect=[(None, "unknown"), (LANE_CEILING_S * 2, "measured")]) as sizing):
        for timeout, basis in ((None, "lane_floor"), (None, "lane_cap_clamped"),
                               (LANE_CEILING_S * 2, "lane_ceiling_clamped")):
            result = adapters.call("zai:glm-5.2", LONG_PROMPT, system=SYSTEM_TEXT, intent=JOB_INTENT,
                                   max_tokens=OUTPUT_TOKENS, timeout_s=timeout, _no_guard=True, _route=False,
                                   no_substitution=True, no_metered_fallback=True)
            assert result.get("text") == "ok", result
            assert result["deadline_basis"] == basis
            assert result["applied_deadline_s"] >= budgets[-1] > 0
    assert 0 < budgets[0] <= adapters.LANE_MIN_TIMEOUT_S
    assert LANE_DEFAULT_S - 1 < budgets[1] <= LANE_DEFAULT_S
    assert LANE_CEILING_S - 1 < budgets[2] <= LANE_CEILING_S
    assert sizing.call_count == 2
    assert all(call.kwargs == {"sig": vendor_call.class_sig("glm-5.2", JOB_INTENT),
                               "in_chars": len(LONG_PROMPT) + len(SYSTEM_TEXT)}
               for call in sizing.call_args_list)


def test_lane_attempt_records_sizing_basis():
    def report_failed_attempt(prompt, **kwargs):
        kwargs["failure_callback"]({"error": "test failure"})
        return {"text": "ok", "in_tok": 1, "out_tok": 1, "latency": 0.1}

    lane = SimpleNamespace(TIMEOUT_S=LANE_DEFAULT_S, LANE_SUPPORTS_FAILURE_CALLBACK=True,
                           run_prompt=report_failed_attempt)
    with (patch.object(adapters, "_lane_for", return_value=("zai-coding", lane)),
          patch.object(adapters, "_lane_too_big", return_value=False),
          patch.object(adapters.config, "lane_deadline_ceiling_s", return_value=LANE_CEILING_S),
          patch.object(adapters, "_lane_model_cooling", return_value=False),
          patch.object(vendor_call, "time_budget", return_value=(LANE_CEILING_S, "measured:test")) as sizing,
          patch.object(call_corpus_accessors, "resolve_calls_record_call") as record):
        result = adapters.call("zai:glm-5.2", SHORT_PROMPT, max_tokens=OUTPUT_TOKENS,
                               _no_guard=True, _route=False, no_substitution=True, no_metered_fallback=True)
    assert result.get("text") == "ok", result
    assert sizing.call_args.kwargs["sig"] == vendor_call.class_sig("glm-5.2", None)
    failures = [json.loads(call.kwargs["provider_error"]) for call in record.call_args_list
                if call.kwargs.get("outcome") == "lane_failure"]
    assert len(failures) == 1
    assert failures[0]["budget_basis"] == "measured:test"
    assert failures[0]["budget_s"] == LANE_DEFAULT_S


if __name__ == "__main__":
    test_lane_prompt_sizes_and_caller_bound()
    test_lane_deadline_unknown_ceiling_and_system_size()
    test_lane_attempt_records_sizing_basis()
