"""Offline regression for successor-aware asynchronous chat submission."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-batch-successor-submit-")

from unittest.mock import patch

from spendguard.generate.execution import submit, vendor_call

REQUESTED_MODEL = "gpt-5-nano"
SUCCESSOR_MODEL = "gpt-6-luna"
TEST_CAP = 1.0
NOTICE = {"requested_model": REQUESTED_MODEL, "model_used": SUCCESSOR_MODEL,
          "reason": "retired", "basis": "catalog:test", "price_delta_per_mtok": {}}


def test_chat_batch_resolves_successor_before_build_and_admission():
    observed = {}

    def build(tasks_path, model, **kwargs):
        observed["build_model"] = model
        return tasks_path, 1

    def admit(path, model, cap_dollars, **kwargs):
        observed["admitted_model"] = model
        observed["cap"] = cap_dollars
        return "test-batch"

    with patch.object(vendor_call, "known_unserved_reason", return_value="retired"), \
         patch.object(vendor_call, "resolve_unserved_model", return_value=(SUCCESSOR_MODEL, NOTICE)), \
         patch.object(vendor_call, "warn_successor_substitution"), \
         patch.object(submit, "build_chat_batch_jsonl", side_effect=build), \
         patch.object(submit, "guarded_submit", side_effect=admit):
        result = submit.submit_chat_tasks(["test prompt"], REQUESTED_MODEL, cap_dollars=TEST_CAP)
    assert observed == {"build_model": SUCCESSOR_MODEL, "admitted_model": SUCCESSOR_MODEL, "cap": TEST_CAP}
    assert result["substitution_notice"] == NOTICE


if __name__ == "__main__":
    test_chat_batch_resolves_successor_before_build_and_admission()
