"""The eval estimate covers serialized output content and chunk packing."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-eval-cost-packing-bound-")
from unittest.mock import patch

from spendguard.manage.admission.billed_ceiling_scope import gate_eval_model
from spendguard.manage.admission.billed_ceiling_door import estimate_eval_billed_cost, plan_actual_eval_billed
from spendguard.store.reference_data import model_catalog

_BAR = "Verify each item"
_WORKER = "worker"
_OUTPUT_BOUND = 90
_PROMPT_BOUND = 2000
_INPUT_LENGTHS = (30, 80, 180, 50, 220, 90, 110)
_OUTPUT_CHARACTERS = ("a", "\x00", "😃", "\\")


def test_eval_cost_packing_bound():
    inputs = ["x" * length for length in _INPUT_LENGTHS]
    judge = gate_eval_model(None)
    with patch("spendguard.manage.admission.billed_ceiling_scope._eval_prompt_fits",
               lambda _judge, prompt, _schema: len(prompt) < _PROMPT_BOUND):
        estimate = estimate_eval_billed_cost(_BAR, inputs, _WORKER, output_chars=_OUTPUT_BOUND)
        assert estimate["reason"] is None
        assert estimate["request_counts"]["chunk"] > 1
        assert estimate["largest_request_strict"] < estimate["strict"], estimate
        for character in _OUTPUT_CHARACTERS:
            for fraction in (0, 1, 2):
                sample = [{"input": item, "output": character * (_OUTPUT_BOUND * ((i + fraction) % 3) // 2)}
                          for i, item in enumerate(inputs)]
                planned = plan_actual_eval_billed(_BAR, sample, judge)
                assert planned["reason"] is None
                assert estimate["strict"] >= planned["strict"]
                assert estimate["largest_request_strict"] >= max(part["strict"] for part in planned["components"])
        saturated = [{"input": item, "output": "\x00" * _OUTPUT_BOUND} for item in inputs]
        assert estimate["strict"] >= plan_actual_eval_billed(_BAR, saturated, judge)["strict"]
        with patch("spendguard.manage.admission.billed_ceiling_door._WORST_JSON_CHARACTER", "a"):
            mutated = estimate_eval_billed_cost(_BAR, inputs, _WORKER, output_chars=_OUTPUT_BOUND)
        saturated_plan = plan_actual_eval_billed(_BAR, saturated, judge)
        mutated_chunks = sum(part["strict"] for part in mutated["components"] if part["kind"] == "chunk")
        actual_chunks = sum(part["strict"] for part in saturated_plan["components"] if part["kind"] == "chunk")
        assert mutated_chunks < actual_chunks
    print("eval serialized content and packing bound: PASS; ordinary-character mutation: DETECTED")


def test_eval_estimate_no_combining_or_unknown_context():
    inputs = ["x" * length for length in _INPUT_LENGTHS]
    with patch("spendguard.manage.admission.billed_ceiling_scope._eval_prompt_fits",
               lambda _judge, prompt, _schema: len(prompt) < _PROMPT_BOUND):
        estimate = estimate_eval_billed_cost(_BAR, inputs, _WORKER, output_chars=_OUTPUT_BOUND)
    assert estimate["reason"] is None, estimate
    assert "combining" not in estimate["request_counts"], estimate
    assert all(part["kind"] != "combining" for part in estimate["components"]), estimate
    judge = gate_eval_model(None)
    original_window = model_catalog.context_window
    with patch.object(model_catalog, "context_window",
                      side_effect=lambda model: None if model == judge else original_window(model)):
        unknown = estimate_eval_billed_cost(_BAR, inputs, _WORKER, output_chars=_OUTPUT_BOUND)
    assert unknown["strict"] is not None and unknown["reason"] is None, unknown
    assert "estimated context_window" in unknown["size_basis"], unknown


def test_eval_estimate_prices_shared_context():
    context = "shared instruction " * _OUTPUT_BOUND
    plain = estimate_eval_billed_cost(_BAR, ["input"], _WORKER, output_chars=_OUTPUT_BOUND)
    enriched = estimate_eval_billed_cost(_BAR, ["input"], _WORKER, output_chars=_OUTPUT_BOUND,
                                         shared_context=context)
    assert enriched["strict"] > plain["strict"]
    plan = plan_actual_eval_billed(_BAR, [{"input": "input", "output": "output"}], gate_eval_model(None),
                                  shared_context=context)
    assert plan["plan"]["requests"][0]["prompt"].count(context) == 1
    assert enriched["strict"] >= plan["strict"]


if __name__ == "__main__":
    assert "The strict figure bounds retry-free judging when each actual item is exactly" in estimate_eval_billed_cost.__doc__
    assert "most output_chars Unicode characters" in estimate_eval_billed_cost.__doc__
    test_eval_cost_packing_bound()
    test_eval_estimate_no_combining_or_unknown_context()
    test_eval_estimate_prices_shared_context()
    print("eval request shape and unknown context: PASS")
