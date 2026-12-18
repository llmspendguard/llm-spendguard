"""Declared batch output survives both public submitters and their provider-door checks."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-batch-declared-output-reaches-create-time-check-")
import os
import sys
import types
from unittest.mock import patch

os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
os.environ.pop("GATE_ALLOW", None)

from spendguard import calls, config, gate, models, submit  # noqa: E402
from spendguard.store.call_corpus import call_corpus_accessors  # noqa: E402

OPENAI_MODEL = "gpt-5-nano"
ANTHROPIC_MODEL = "claude-sonnet-4-5"
DECLARED_OUTPUT = 1200
STALE_DECLARATION = 1
TASKS = ["First independent request", "Second independent request"]
OPENAI_INTENT = "test:declared-openai-public"
ANTHROPIC_INTENT = "test:declared-anthropic-public"
REFUSED_INTENT_SUFFIX = ":cap-refused"
ADMITTED_INTENT_SUFFIX = ":cap-admitted"
CAP_MARGIN = 0.1
FAKE_ID = "offline-batch"
LEDGER_INITIALIZATION_PROVIDER = "offline"
LEDGER_INITIALIZATION_KIND = "test"
LEDGER_INITIALIZATION_INTENT = "test:ledger-initialization"
DECLARED_OUTPUT_CAPABILITIES = ("C029", "C259", "C275")
DECLARED_OUTPUT_CONTRACT = (
    "OpenAI avg_out_tokens (--avg-out) and Anthropic expected_out_tokens denote the same expected output tokens "
    "per request. They inform both the pre-submit estimate and the gate create-time check, never loosen a budget "
    "or scoped cap, and qualified call-class learned history takes precedence."
)


def run_declared_output_public_batch(provider, intent, cap=None, declaration=DECLARED_OUTPUT):
    """Capture real estimates and invoke the real gate before the offline provider boundary."""
    estimates, provider_calls = [], []
    real_decide = gate._decide_and_account
    real_openai_estimate = submit.estimate_submission_jsonl_cost

    def capture_create_estimate(est):
        estimates.append(("create", est.copy()))
        return real_decide(est)

    def capture_openai_presubmit(*args, **kwargs):
        est = real_openai_estimate(*args, **kwargs)
        estimates.append(("presubmit", est.copy()))
        return est

    def offline_files_create(**kwargs):
        gate._gate_openai_files(kwargs)
        provider_calls.append("files.create")
        return types.SimpleNamespace(id=FAKE_ID)

    def offline_openai_batch_create(**kwargs):
        provider_calls.append("batches.create")
        return types.SimpleNamespace(id=FAKE_ID)

    def offline_anthropic_batch_create(**kwargs):
        gate._gate_anthropic(kwargs)
        provider_calls.append("messages.batches.create")
        return types.SimpleNamespace(id=FAKE_ID)

    def offline_openai_client(**kwargs):
        return types.SimpleNamespace(files=types.SimpleNamespace(create=offline_files_create),
                                     batches=types.SimpleNamespace(create=offline_openai_batch_create))

    def offline_anthropic_client(**kwargs):
        return types.SimpleNamespace(messages=types.SimpleNamespace(
            batches=types.SimpleNamespace(create=offline_anthropic_batch_create)))

    real_intent_spend = call_corpus_accessors.resolve_calls_intent_spend
    intent_reads = []

    def observe_intent_spend(queried_intent, window):
        value = real_intent_spend(queried_intent, window)
        intent_reads.append((queried_intent, window, value))
        return value

    fake_openai = types.SimpleNamespace(OpenAI=offline_openai_client)
    fake_anthropic = types.SimpleNamespace(Anthropic=offline_anthropic_client)
    result = None
    refusal = None
    with patch.dict(sys.modules, {"openai": fake_openai, "anthropic": fake_anthropic}), \
         patch.object(gate, "_decide_and_account", capture_create_estimate), \
         patch.object(submit, "estimate_submission_jsonl_cost", capture_openai_presubmit), \
         patch.object(call_corpus_accessors, "resolve_calls_intent_spend", side_effect=observe_intent_spend), \
         patch.object(models, "resolve_effort", side_effect=lambda model, level: level):
        try:
            with config.scoped_intent_cap((intent,), cap) if cap is not None else _no_declared_cap():
                if provider == "openai":
                    result = submit.submit_chat_tasks(TASKS, OPENAI_MODEL, avg_out_tokens=declaration,
                                                      intent=intent, preflight=False)
                else:
                    result = submit.submit_message_batch(TASKS, ANTHROPIC_MODEL,
                                                         expected_out_tokens=declaration,
                                                         intent=intent, preflight=False)
                    if result.get("estimate"):
                        estimates.insert(0, ("presubmit", result["estimate"].copy()))
        except gate.SpendGateRefused as exc:
            refusal = str(exc)
    if cap is not None:
        assert (intent, config.intent_cap_window_s(), 0.0) in intent_reads, intent_reads
    return result, estimates, provider_calls, refusal


from contextlib import nullcontext as _no_declared_cap  # noqa: E402


def assert_declared_batch_estimates(provider, intent):
    result, estimates, provider_calls, refusal = run_declared_output_public_batch(provider, intent)
    assert refusal is None and result and result["batch_id"] == FAKE_ID, (result, refusal)
    assert [kind for kind, _ in estimates] == ["presubmit", "create"], estimates
    pre, create = (entry[1] for entry in estimates)
    assert pre["out_basis"] == "declared" and pre["out_tok"] == DECLARED_OUTPUT * len(TASKS), pre
    assert create["out_basis"] == "declared" and create["out_tok"] == DECLARED_OUTPUT * len(TASKS), create
    assert result["estimate"]["out_basis"] == create["out_basis"], result
    assert pre["cost"] == create["cost"], (pre, create)
    expected_calls = (["files.create", "batches.create"] if provider == "openai"
                      else ["messages.batches.create"])
    assert provider_calls == expected_calls, provider_calls
    return pre["cost"]


def test_openai_declared_output_reaches_upload_gate():
    assert_declared_batch_estimates("openai", OPENAI_INTENT)


def test_anthropic_declared_output_reaches_batch_create_gate():
    assert_declared_batch_estimates("anthropic", ANTHROPIC_INTENT)


def test_scoped_cap_refuses_declared_batch_before_provider_for_both():
    calls.record_call(LEDGER_INITIALIZATION_PROVIDER, OPENAI_MODEL, LEDGER_INITIALIZATION_KIND, 0,
                      intent=LEDGER_INITIALIZATION_INTENT)
    for provider, intent in (("openai", OPENAI_INTENT), ("anthropic", ANTHROPIC_INTENT)):
        cost = assert_declared_batch_estimates(provider, intent)
        result, estimates, provider_calls, refusal = run_declared_output_public_batch(
            provider, intent + REFUSED_INTENT_SUFFIX, cost * (1 - CAP_MARGIN))
        assert refusal is not None, (provider, result, estimates, provider_calls)
        assert not provider_calls, (provider, provider_calls)
        assert f"next ~${cost:.2f}" in refusal, (provider, cost, refusal)
        print(f"{provider} refusal: {refusal}")
        result, _, provider_calls, refusal = run_declared_output_public_batch(
            provider, intent + ADMITTED_INTENT_SUFFIX, cost * (1 + CAP_MARGIN))
        assert refusal is None and result and result["batch_id"] == FAKE_ID and provider_calls, (result, refusal)
        assert calls.intent_spend(intent + ADMITTED_INTENT_SUFFIX, config.intent_cap_window_s()) > 0



def test_undeclared_batch_does_not_inherit_context():
    for provider, intent in (("openai", OPENAI_INTENT), ("anthropic", ANTHROPIC_INTENT)):
        calls.set_context(batch_expected_out=STALE_DECLARATION)
        try:
            result, estimates, provider_calls, refusal = run_declared_output_public_batch(provider, intent, declaration=None)
            create = dict(estimates)["create"]
            assert result and provider_calls and refusal is None
            assert create["out_basis"] != "declared" and create["out_tok"] != STALE_DECLARATION * len(TASKS), create
            assert calls.current()["batch_expected_out"] == STALE_DECLARATION
        finally:
            calls.current().pop("batch_expected_out", None)

def test_declared_output_generated_contracts():
    from spendguard.interface.capability_cli_help_generation import render_capability_cli_help
    from spendguard.interface.capability_registry import CAPABILITIES
    from spendguard.interface.capability_surface_generation import capability_contract_documentation

    capabilities = {cap.id: cap for cap in CAPABILITIES if cap.id in DECLARED_OUTPUT_CAPABILITIES}
    assert set(capabilities) == set(DECLARED_OUTPUT_CAPABILITIES)
    for capability in capabilities.values():
        assert DECLARED_OUTPUT_CONTRACT in capability.description
        for variant in capability.variants:
            assert DECLARED_OUTPUT_CONTRACT in capability_contract_documentation(capability, variant)
        for surface in capability.surfaces:
            if surface.surface == "CLI" and surface.present:
                for name in surface.names:
                    assert DECLARED_OUTPUT_CONTRACT in " ".join(render_capability_cli_help(name).split())


def main():
    test_openai_declared_output_reaches_upload_gate()
    test_anthropic_declared_output_reaches_batch_create_gate()
    test_scoped_cap_refuses_declared_batch_before_provider_for_both()
    test_undeclared_batch_does_not_inherit_context()
    test_declared_output_generated_contracts()
    print("OK test_batch_declared_output_reaches_create_time_check")


if __name__ == "__main__":
    main()
