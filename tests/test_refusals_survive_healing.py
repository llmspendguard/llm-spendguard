"""Spend refusals must escape budget healing, discovery, and worker boundaries."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-refusals-survive-healing-")
from unittest.mock import patch
from contextvars import ContextVar

from spendguard.generate.execution import adapters, execution_accessors, vendor_call
from spendguard.manage.admission.spend_refusal_error import SpendGateRefused
from spendguard.store.reference_data import models, reference_data_accessors

HEAL_START_BUDGET = adapters._MIN_LEARNED_MAX_OUTPUT * 4
TEST_MODEL = "refusal-test-model"
TEST_VENDOR = "refusal-test-provider"
TEST_REASONING = "refusal-test-effort"
TEST_PROMPT = "refusal-test-prompt"
TEST_DEADLINE = 10
TEST_CONTEXT = ContextVar("refusal_test_context", default=None)


def reject_refusal_test(*args, **kwargs):
    raise SpendGateRefused("test refusal")


def assert_healing_refusal_escapes():
    with patch.object(models, "_rejected_param", return_value="reasoning_effort"), \
            patch.object(models, "profile", return_value={"provider": TEST_VENDOR}), \
            patch.object(reference_data_accessors, "resolve_effort_discovery", side_effect=reject_refusal_test):
        try:
            models.heal_reasoning(TEST_MODEL, {"reasoning_effort": TEST_REASONING}, RuntimeError())
        except SpendGateRefused:
            return
    raise AssertionError("effort discovery swallowed a spend refusal")


def assert_budget_refusal_escapes():
    try:
        adapters._heal_token_budget(reject_refusal_test, HEAL_START_BUDGET, TEST_MODEL)
    except SpendGateRefused:
        return
    raise AssertionError("budget healing swallowed a spend refusal")


def assert_batch_effort_refusal_escapes():
    with patch.object(models, "normalize_reasoning", return_value=TEST_REASONING), \
            patch.object(models, "profile", return_value={"provider": "openai"}), \
            patch.object(reference_data_accessors, "resolve_effort_discovery", side_effect=reject_refusal_test):
        try:
            models.resolve_effort(TEST_MODEL, TEST_REASONING)
        except SpendGateRefused:
            return
    raise AssertionError("batch effort discovery swallowed a spend refusal")


def assert_worker_refusal_escapes():
    with patch.object(execution_accessors, "resolve_call", side_effect=reject_refusal_test):
        try:
            vendor_call._attempt(TEST_VENDOR, TEST_MODEL, TEST_PROMPT, None, HEAL_START_BUDGET, TEST_DEADLINE)
        except SpendGateRefused:
            return
    raise AssertionError("vendor worker converted a spend refusal to a result")


def assert_worker_context_propagates():
    marker = object()
    token = TEST_CONTEXT.set(marker)
    try:
        with patch.object(execution_accessors, "resolve_call", side_effect=lambda *a, **k: {"marker": TEST_CONTEXT.get()}):
            result = vendor_call._attempt(TEST_VENDOR, TEST_MODEL, TEST_PROMPT, None, HEAL_START_BUDGET, TEST_DEADLINE)
        assert result["marker"] is marker, "vendor worker lost the ambient context"
    finally:
        TEST_CONTEXT.reset(token)


if __name__ == "__main__":
    import sys
    failures = []
    for check in (assert_budget_refusal_escapes, assert_healing_refusal_escapes, assert_batch_effort_refusal_escapes,
                  assert_worker_refusal_escapes,
                  assert_worker_context_propagates):
        try:
            check()
            print(f"[OK] {check.__name__}")
        except AssertionError as failure:
            failures.append(str(failure))
            print(f"[FAIL] {failure}")
    sys.exit(bool(failures))
