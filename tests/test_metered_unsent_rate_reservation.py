"""A metered admission returns only a request that never reached its SDK request callable."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-metered-unsent-rate-")

import os
import time
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import spendguard
spendguard.require()

from spendguard.generate.execution import adapters
from spendguard.manage.token_operations import dispatch, xp_rate_window
from spendguard.store.configuration import config
from spendguard.store.money_ledger import ledger_writer


TEST_PROVIDER = "openai"
TEST_MODEL = "openai:gpt-5.5"
TEST_PROMPT = "reservation lifecycle"
TEST_INTENT = "metered_reservation_lifecycle_test"
TEST_OUTPUT_TOKENS = 128_000
TEST_DEADLINE_S = 5.0
TEST_ESTIMATE = adapters._est_call_tokens(TEST_PROMPT, None, TEST_OUTPUT_TOKENS,
                                          model=TEST_MODEL, intent=TEST_INTENT)
TEST_DIRECT_ESTIMATE = adapters._est_call_tokens(TEST_PROMPT, None, None,
                                                 model=TEST_MODEL, intent=TEST_INTENT)
TEST_TOKEN_CAP = TEST_ESTIMATE + 1
TEST_TPM_ENV = dispatch._dispatch_limit_env_key("tpm_" + TEST_PROVIDER)
TEST_KEY = "vendor:" + TEST_PROVIDER


def reset_test_rate_window():
    def clear_rows():
        with config.ledger_op("xp_rate", xp_rate_window._ensure_xp_rate_schema) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM xp_rate WHERE k=?", (TEST_KEY,))
            connection.commit()
    ledger_writer.run_ledger_write(clear_rows)
    dispatch._GOV._buckets.pop(TEST_KEY, None)


def reserved_tokens():
    with config.ledger_op("xp_rate", xp_rate_window._ensure_xp_rate_schema) as connection:
        return connection.execute(
            "SELECT COALESCE(SUM(tokens), 0) FROM xp_rate WHERE k=?", (TEST_KEY,)
        ).fetchone()[0]


def raw_metered_call():
    return adapters._call_once(TEST_MODEL, TEST_PROMPT, max_tokens=TEST_OUTPUT_TOKENS,
                               timeout_s=TEST_DEADLINE_S, _skip_lane=True)


def fallback_attempt():
    with adapters._metered_fallback_admission(None, TEST_PROVIDER, TEST_MODEL,
                                              TEST_DEADLINE_S, TEST_ESTIMATE):
        return raw_metered_call()


def direct_attempt():
    return adapters.call(TEST_MODEL, TEST_PROMPT, timeout_s=TEST_DEADLINE_S,
                         intent=TEST_INTENT, retries=0,
                         metered_only=True, executor="api", governed=True,
                         _route=False, _coalesce_eligible=False)


def verify_unsent_return(attempt):
    before = reserved_tokens()
    fixed_window_time = time.time()
    original_reserve = xp_rate_window.reserve

    def reject_rate_wait(_duration):
        raise AssertionError("second admission waited")

    def reserve_at_fixed_window(*args, **kwargs):
        return original_reserve(*args, clock=lambda: fixed_window_time,
                                sleep=reject_rate_wait, **kwargs)

    # Both admissions see the same window instant; expiry cannot conceal a leak.
    with patch.object(xp_rate_window, "reserve", side_effect=reserve_at_fixed_window), \
         patch("openai.OpenAI", side_effect=RuntimeError("client construction refused")), \
         patch("spendguard.generate.execution.vendor_call.served_check", return_value="unchecked"):
        first = attempt()
        assert first.get("error"), first
        assert reserved_tokens() == before
        with patch.object(time, "sleep", side_effect=reject_rate_wait):
            second = attempt()
        assert second.get("error"), second
        assert reserved_tokens() == before


def verify_sent_failure_retained(attempt, estimate):
    before = reserved_tokens()

    def sent_then_failed(**_kwargs):
        raise adapters._CallDeadline("provider request entered, then failed")

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=sent_then_failed)),
                             close=lambda: None)
    with patch("openai.OpenAI", return_value=client), \
         patch("spendguard.generate.execution.vendor_call.served_check", return_value="unchecked"):
        result = attempt()
    assert result.get("error"), result
    assert reserved_tokens() == before + estimate


def test_fallback_unsent_reservation_returns():
    reset_test_rate_window()
    verify_unsent_return(fallback_attempt)


def test_fallback_sent_failure_retains_reservation():
    reset_test_rate_window()
    verify_sent_failure_retained(fallback_attempt, TEST_ESTIMATE)


def test_direct_unsent_reservation_returns():
    reset_test_rate_window()
    verify_unsent_return(direct_attempt)


def test_direct_sent_failure_retains_reservation():
    reset_test_rate_window()
    verify_sent_failure_retained(direct_attempt, TEST_DIRECT_ESTIMATE)


if __name__ == "__main__":
    os.environ.setdefault("OPENAI_API_KEY", uuid.uuid4().hex)
    os.environ["SPENDGUARD_ADVISOR_EXECUTOR"] = "api"
    os.environ[TEST_TPM_ENV] = str(TEST_TOKEN_CAP)
    for case in (test_fallback_unsent_reservation_returns,
                 test_fallback_sent_failure_retains_reservation,
                 test_direct_unsent_reservation_returns,
                 test_direct_sent_failure_retains_reservation):
        case()
    print("metered unsent rate reservation: 4 cases passed")
