"""A new intent can be budgeted before the calls ledger has been initialized."""
import os
import subprocess
import sys
import tempfile
from unittest import mock

MODEL = "gpt-5-nano"
INTENT = "fresh-intent-budget-proof"
PROMPT = "budget proof"
DECLARED_OUTPUT_TOKENS = 100000
INPUT_TOKENS = 3
CAP_MULTIPLIER_ABOVE = 2
CAP_MULTIPLIER_BELOW = 0.5
FAKE_FILE_ID = "file-stub"
FAKE_BATCH_ID = "batch-stub"


def run_fresh_intent_budget_case(admit):
    import types
    import spendguard
    spendguard.require()
    from spendguard import calls, config, models, pricing, submit
    from spendguard.manage.admission import gate
    from spendguard.store.call_corpus import call_corpus_accessors

    seen = []
    provider_calls = []
    original_read = call_corpus_accessors.resolve_calls_intent_spend

    def observe_fresh_intent_read(*args, **kwargs):
        try:
            return original_read(*args, **kwargs)
        finally:
            seen.append(True)

    def stub_file_upload(_self, **kwargs):
        provider_calls.append("upload")
        return types.SimpleNamespace(id=FAKE_FILE_ID)

    def stub_batch_create(_self, **kwargs):
        provider_calls.append("batch")
        return types.SimpleNamespace(id=FAKE_BATCH_ID)

    class StubFiles:
        create = gate._wrap_gated(stub_file_upload, False, pre=lambda _self, args, kw: gate._gate_openai_files(kw, args))

    class StubBatches:
        create = stub_batch_create

    class StubClient:
        def __init__(self, **kwargs):
            self.files = StubFiles()
            self.batches = StubBatches()

    basis = pricing.batch_cost(MODEL, INPUT_TOKENS, DECLARED_OUTPUT_TOKENS, provider="openai")
    cap = basis * (CAP_MULTIPLIER_ABOVE if admit else CAP_MULTIPLIER_BELOW)
    with mock.patch.dict(sys.modules, {"openai": types.SimpleNamespace(OpenAI=StubClient), "tiktoken": None}), \
            mock.patch.object(models, "resolve_effort", return_value="minimal"), \
            mock.patch.object(call_corpus_accessors, "resolve_calls_intent_spend", side_effect=observe_fresh_intent_read), \
            config.scoped_intent_cap(INTENT, cap):
        calls.set_context(batch_expected_out=DECLARED_OUTPUT_TOKENS)
        try:
            result = submit.submit_chat_tasks([PROMPT], MODEL, intent=INTENT, preflight=False,
                                              avg_out_tokens=DECLARED_OUTPUT_TOKENS)
        except gate.SpendGateRefused as failure:
            assert not admit, f"fresh ledger refused: {failure}"
            assert "cap" in str(failure).lower() and f"${cap:.2f}" in str(failure), str(failure)
            assert "ledger read failed" not in str(failure).lower(), str(failure)
            assert seen and not provider_calls, (seen, provider_calls)
        else:
            assert admit, f"below-cap request admitted: {result}"
            assert result["batch_id"] == FAKE_BATCH_ID, result
            assert seen and provider_calls == ["upload", "batch"], (seen, provider_calls)


def prove_fresh_intent_admitted():
    run_fresh_intent_budget_case(True)


def prove_fresh_intent_cap_refusal():
    run_fresh_intent_budget_case(False)


def main():
    if len(sys.argv) > 1:
        if sys.argv[1] == "admit":
            prove_fresh_intent_admitted()
        else:
            prove_fresh_intent_cap_refusal()
        return
    for mode in ("admit", "refuse"):
        with tempfile.TemporaryDirectory(prefix="intent-budget-proof-") as home:
            env = dict(os.environ, HOME=home, SPENDGUARD_HOME=home, PYTHONUSERBASE=home,
                       XDG_CONFIG_HOME=home, XDG_CACHE_HOME=home)
            subprocess.run([sys.executable, __file__, mode], env=env, check=True)
    print("fresh intent budget proofs passed")


if __name__ == "__main__":
    main()
