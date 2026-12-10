"""The eval estimate covers serialized output content and chunk packing."""
from unittest.mock import patch

from spendguard.manage.admission.billed_ceiling_scope import gate_eval_model
from spendguard.manage.admission.billed_ceiling_door import estimate_eval_billed_cost, plan_actual_eval_billed

_BAR = "Verify each item"
_WORKER = "worker"
_OUTPUT_BOUND = 90
_PROMPT_BOUND = 1200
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


if __name__ == "__main__":
    test_eval_cost_packing_bound()
