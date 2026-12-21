"""Judge sizing uses sourced catalog windows and names missing facts."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-eval-judge-facts-")

from unittest.mock import patch  # noqa: E402
from spendguard.generate.execution import resolve_output_budget, resolve_safe_input_chars  # noqa: E402
from spendguard.manage.admission import billed_ceiling_scope, sample_judging  # noqa: E402
from spendguard.store.reference_data import model_record  # noqa: E402

JUDGE_FAMILIES = ("gemini-4-hydrogen", "gemini-helium")
JUDGE_EFFORTS = ("low", "medium", "high", "xhigh")
MISSING_JUDGE = "fixture-unknown-judge"


def test_served_gemini_judge_limits_have_catalog_provenance():
    for family in JUDGE_FAMILIES:
        for effort in JUDGE_EFFORTS:
            model = f"{family}-{effort}"
            fact = (model_record(model) or {}).get("context_window") or {}
            assert fact.get("value") and fact.get("source") and fact.get("verified"), model
            assert resolve_safe_input_chars(model, reply_tokens=resolve_output_budget(model), prompt_tokens=0), model


def test_unknown_judge_limit_names_fact_and_catalog_remedy():
    with patch("spendguard.generate.execution.resolve_safe_input_chars", return_value=None):
        result = sample_judging._plan_sample_judge_requests(
            MISSING_JUDGE, "bar", ["sample"], billed_ceiling_scope._eval_prompt_fits, {})
    assert "unknown_judge_input_limit" in result["failure"]
    assert MISSING_JUDGE in result["failure"]
    assert "context_window" in result["failure"] and "catalog" in result["failure"]


if __name__ == "__main__":
    test_served_gemini_judge_limits_have_catalog_provenance()
    test_unknown_judge_limit_names_fact_and_catalog_remedy()
