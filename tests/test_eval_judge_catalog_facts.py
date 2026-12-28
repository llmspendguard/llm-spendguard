"""Judge sizing uses sourced catalog windows and names missing facts."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-eval-judge-facts-")

from spendguard.generate.execution import resolve_output_budget, resolve_safe_input_chars  # noqa: E402
from spendguard.manage.admission import billed_ceiling_scope, sample_judging  # noqa: E402
from spendguard.store.reference_data import model_record  # noqa: E402

JUDGE_FAMILIES = ("gemini-4-hydrogen", "gemini-helium")
JUDGE_EFFORTS = ("low", "medium", "high", "xhigh")
MISSING_JUDGE = "anthropic:fixture-unknown-judge"


def test_served_gemini_judge_limits_have_catalog_provenance():
    for family in JUDGE_FAMILIES:
        for effort in JUDGE_EFFORTS:
            model = f"{family}-{effort}"
            fact = (model_record(model) or {}).get("context_window") or {}
            assert fact.get("value") and fact.get("source") and fact.get("verified"), model
            assert resolve_safe_input_chars(model, reply_tokens=resolve_output_budget(model), prompt_tokens=0), model


def test_unknown_judge_limit_names_fact_and_catalog_remedy():
    result = sample_judging._plan_sample_judge_requests(
        MISSING_JUDGE, "bar", ["sample"], billed_ceiling_scope._eval_prompt_fits, {})
    assert result["failure"] is None, result
    assert "estimated context_window" in result["size_basis"]
    assert "anthropic chat models" in result["size_basis"]
    assert "add a sourced context_window fact" in result["size_basis"]


def test_public_unknown_judge_estimate_and_plan_bound_actual_sample():
    from spendguard.manage.admission.billed_ceiling_door import estimate_eval_billed_cost, plan_actual_eval_billed
    from spendguard.store.reference_data import model_catalog
    assert model_catalog.model_record(MISSING_JUDGE) is None
    windows = [model_catalog.context_window(identifier) for identifier, record in model_catalog.all_records().items()
               if record.get("provider") == "anthropic" and (record.get("capabilities") or {}).get("mode") == "chat"]
    smallest = min(window for window in windows if window is not None)
    window, basis = model_catalog.prompt_fit_context_window(MISSING_JUDGE, "anthropic")
    assert window == smallest and "estimated" in basis
    sample = [{"input": "sample", "output": "answer"}]
    estimate = estimate_eval_billed_cost("bar", ["sample"], "worker", output_chars=len("answer"), model=MISSING_JUDGE)
    plan = plan_actual_eval_billed("bar", sample, MISSING_JUDGE)
    assert estimate["reason"] is None and plan["reason"] is None, (estimate, plan)
    assert estimate["strict"] >= plan["strict"]
    assert estimate["size_basis"] == basis and plan["size_basis"] == basis
    assert estimate["price_basis"] and plan["price_basis"]


if __name__ == "__main__":
    test_served_gemini_judge_limits_have_catalog_provenance()
    test_unknown_judge_limit_names_fact_and_catalog_remedy()
    test_public_unknown_judge_estimate_and_plan_bound_actual_sample()
