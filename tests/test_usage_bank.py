"""Zero-spend guard tests for the usage-shaped reliability bank."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-usage-bank-")
import os
import sys
import tempfile
from unittest import mock

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-usage-bank-")
os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
for imported_name in tuple(sys.modules):
    if imported_name == "spendguard" or imported_name.startswith("spendguard."):
        del sys.modules[imported_name]

from spendguard.analyze.measurement import usage_bank  # noqa: E402
from spendguard.generate.execution import adapters  # noqa: E402


def sample_usage_bank_contract(path=usage_bank.PATH_JSON_STRICT):
    cell = usage_bank.UsageBankCell("openai", path, "low", "gpt-5-nano")
    schema = {"type": "object", "required": ["answer"], "properties": {"answer": {"type": "string"}}}
    return usage_bank.UsageBankSample(cell, "prompt", '{"answer":"ok"}', None, schema, 10, 5)


def main():
    with mock.patch.object(usage_bank, "read_complete_usage_bank_samples", return_value=[]) as read_samples, \
         mock.patch.object(usage_bank, "estimate_usage_bank", return_value={"mode": "estimate"}) as estimate_default:
        assert usage_bank.usage_bank_measurement() == {"mode": "estimate"}
        read_samples.assert_called_once_with()
        estimate_default.assert_called_once_with([], usage_bank.DEFAULT_STABILITY_RUNS)

    assert usage_bank._usage_path("openai", "gpt-5-nano", "live", None) == usage_bank.PATH_CHAT
    assert usage_bank._usage_path("openai", "gpt-5-nano", "batch_deadbeef", None) == usage_bank.PATH_BATCH

    with mock.patch.object(adapters, "call", side_effect=AssertionError("estimate spent")), \
         mock.patch.object(usage_bank, "_cheapest_catalog_model", return_value="gpt-5-nano"), \
         mock.patch.object(usage_bank.pricing, "realtime_cost", return_value=0.01):
        estimate = usage_bank.estimate_usage_bank([sample_usage_bank_contract()], stability_runs=3)
    assert estimate["metered_probes"] == 3
    assert abs(estimate["total_usd"] - 0.03) < 1e-12

    for execute, budget, expected in ((False, 1.0, "--execute"), (True, None, "--budget-usd"),
                                      (True, 0.001, "exceeds budget")):
        try:
            usage_bank.enforce_usage_bank_execution_gate({"total_usd": 0.02}, execute, budget)
        except RuntimeError as error:
            assert expected in str(error)
        else:
            raise AssertionError("metered gate did not refuse")

    passing = sample_usage_bank_contract()
    failing = usage_bank.UsageBankSample(passing.cell, "prompt", "{}", None, passing.schema, 10, 5)
    replay = usage_bank.replay_usage_bank([passing, failing])
    assert replay["covered"] == replay["denominator"] == 1
    assert replay["results"][0]["status"] == usage_bank.STATUS_FAIL

    with mock.patch.object(usage_bank, "_scrub_text", side_effect=lambda text, intent=None: text.replace("secret", "X")):
        payload = {"messages": ["secret", {"tail": "secret"}], "count": 2}
        assert usage_bank.scrub_usage_bank_value(payload) == {
            "messages": ["X", {"tail": "X"}], "count": 2}

    sample = sample_usage_bank_contract(usage_bank.PATH_CHAT)
    with mock.patch.object(usage_bank.spendguard, "require"), \
         mock.patch.object(usage_bank, "_cheapest_catalog_model", return_value="gpt-5-nano"), \
         mock.patch.object(usage_bank.pricing, "realtime_cost", return_value=0.01), \
         mock.patch.object(adapters, "call", return_value={"text": "ok"}) as call:
        receipt = usage_bank.estimate_usage_bank([sample], stability_runs=1)
        assert not call.called
        try:
            usage_bank.execute_usage_bank_metered([sample], receipt, execute=True, budget_usd=1, stability_runs=1)
        except RuntimeError as error:
            assert "UNKNOWN" in str(error)
        else:
            raise AssertionError("missing cost counted as free success")
        changed = usage_bank.UsageBankSample(sample.cell, "different", sample.output, sample.system,
                                             sample.schema, sample.input_tokens, sample.output_tokens)
        try:
            usage_bank.execute_usage_bank_metered([changed], receipt, execute=True, budget_usd=1, stability_runs=1)
        except RuntimeError as error:
            assert "estimate does not match" in str(error)
        else:
            raise AssertionError("stale estimate accepted")
    with mock.patch.object(usage_bank, "_cheapest_catalog_model", return_value=None):
        unpriced = usage_bank.estimate_usage_bank([sample], stability_runs=1)
    assert unpriced["total_usd"] is None and unpriced["rows"][0]["status"] == usage_bank.STATUS_UNPRICED
    try:
        usage_bank.enforce_usage_bank_execution_gate(unpriced, True, 1)
    except RuntimeError as error:
        assert "UNPRICED" in str(error)
    else:
        raise AssertionError("unpriced estimate accepted")

    print("OK test_usage_bank: zero-spend estimate + dual execution gate + replay coverage")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
