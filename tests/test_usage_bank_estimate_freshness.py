"""Zero-spend regression tests for usage bank estimate freshness."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-usage-bank-estimate-freshness-")
import datetime
import json
import os
import sys
import tempfile
from unittest import mock

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-usage-bank-freshness-")
os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
for imported_name in tuple(sys.modules):
    if imported_name == "spendguard" or imported_name.startswith("spendguard."):
        del sys.modules[imported_name]

from spendguard.analyze.measurement import usage_bank  # noqa: E402
from spendguard.generate.execution import adapters  # noqa: E402


FROZEN_INSTANT = datetime.datetime(2026, 12, 11, 12, 0, tzinfo=datetime.timezone.utc)
ONE_SECOND_STEP = datetime.timedelta(seconds=1)
STUB_PRICE_USD = 0.01
CHANGED_PRICE_USD = 0.02
STUB_RESPONSE_COST_USD = 0.005
BUDGET_USD = 1.0
STABILITY_RUNS = 2
CHANGED_STABILITY_RUNS = 3
PROVIDER_NAME = "openai"
MODEL_NAME = "gpt-5-nano"
SAMPLE_EFFORT = "low"
SAMPLE_PROMPT = "prompt"
CHANGED_SAMPLE_PROMPT = "different prompt"
SAMPLE_OUTPUT = "ok"
SAMPLE_INPUT_TOKENS = 10
SAMPLE_OUTPUT_TOKENS = 5
RESPONSE_TEXT = "ok"
RESPONSE_COST_KEY = "cost"
RESPONSE_TEXT_KEY = "text"
FRESHNESS_REFUSAL = "estimate does not match"


class FrozenUsageBankDatetime(datetime.datetime):
    instant = FROZEN_INSTANT

    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(cls.instant.timestamp(), tz)


def sample_for_estimate_freshness(prompt=SAMPLE_PROMPT):
    cell = usage_bank.UsageBankCell(PROVIDER_NAME, usage_bank.PATH_CHAT, SAMPLE_EFFORT, MODEL_NAME)
    return usage_bank.UsageBankSample(
        cell, prompt, SAMPLE_OUTPUT, None, None, SAMPLE_INPUT_TOKENS, SAMPLE_OUTPUT_TOKENS
    )


def assert_freshness_refusal(samples, receipt, runs, provider_call, case_message):
    provider_call.reset_mock()
    try:
        usage_bank.execute_usage_bank_metered(
            samples, receipt, execute=True, budget_usd=BUDGET_USD, stability_runs=runs
        )
    except RuntimeError as error:
        assert FRESHNESS_REFUSAL in str(error), case_message
    else:
        raise AssertionError(case_message)
    assert not provider_call.called, case_message


def assert_freshness_acceptance(samples, receipt, provider_call, case_message):
    provider_call.reset_mock()
    try:
        result = usage_bank.execute_usage_bank_metered(
            samples, receipt, execute=True, budget_usd=BUDGET_USD, stability_runs=STABILITY_RUNS
        )
    except RuntimeError as error:
        raise AssertionError(case_message) from error
    assert provider_call.call_count == STABILITY_RUNS, case_message
    assert result["actual_api_usd"] == STUB_RESPONSE_COST_USD * STABILITY_RUNS, case_message


def main():
    samples = [sample_for_estimate_freshness()]
    with mock.patch.object(datetime, "datetime", FrozenUsageBankDatetime), \
         mock.patch.object(usage_bank.spendguard, "require"), \
         mock.patch.object(usage_bank, "_cheapest_catalog_model", return_value=MODEL_NAME), \
         mock.patch.object(usage_bank.pricing, "realtime_cost", return_value=STUB_PRICE_USD) as price, \
         mock.patch.object(adapters, "call", return_value={
             RESPONSE_TEXT_KEY: RESPONSE_TEXT, RESPONSE_COST_KEY: STUB_RESPONSE_COST_USD
         }) as provider_call:
        FrozenUsageBankDatetime.instant = FROZEN_INSTANT
        receipt = usage_bank.estimate_usage_bank(samples, stability_runs=STABILITY_RUNS)
        FrozenUsageBankDatetime.instant = FROZEN_INSTANT + ONE_SECOND_STEP
        later_receipt = usage_bank.estimate_usage_bank(samples, stability_runs=STABILITY_RUNS)
        assert receipt[usage_bank.USAGE_BANK_LANES_CONTEXT_KEY] != later_receipt[usage_bank.USAGE_BANK_LANES_CONTEXT_KEY], (
            "non-vacuity: clock boundary no longer changes lanes; boundary case is not exercised"
        )

        FrozenUsageBankDatetime.instant = FROZEN_INSTANT
        assert_freshness_acceptance(samples, receipt, provider_call, "control: same-instant estimate refused")

        FrozenUsageBankDatetime.instant = FROZEN_INSTANT + ONE_SECOND_STEP
        assert_freshness_acceptance(samples, receipt, provider_call, "boundary: unchanged estimate refused")

        surface_receipt = json.loads(json.dumps(usage_bank.usage_bank_json_value(receipt)))
        assert_freshness_acceptance(
            samples, surface_receipt, provider_call, "surface boundary: JSON receipt refused"
        )

        changed_samples = [sample_for_estimate_freshness(CHANGED_SAMPLE_PROMPT)]
        assert_freshness_refusal(
            changed_samples, receipt, STABILITY_RUNS, provider_call, "changed input: stale estimate accepted"
        )

        price.return_value = CHANGED_PRICE_USD
        assert_freshness_refusal(
            samples, receipt, STABILITY_RUNS, provider_call, "changed pricing: stale estimate accepted"
        )
        price.return_value = STUB_PRICE_USD

        assert_freshness_refusal(
            samples, receipt, CHANGED_STABILITY_RUNS, provider_call,
            "changed stability runs: stale estimate accepted"
        )

        assert usage_bank.USAGE_BANK_ESTIMATE_CONTEXT_FIELDS <= receipt.keys(), (
            "classification guard: declared context field missing from estimate"
        )
        assert set(usage_bank.usage_bank_estimate_freshness_basis(receipt)) == (
            receipt.keys() - usage_bank.USAGE_BANK_ESTIMATE_CONTEXT_FIELDS
        ), "classification guard: freshness basis omitted or included wrong fields"

    print("OK test_usage_bank_estimate_freshness: clock boundary and determinant guards")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
