"""A metered admission returns only a request that never reached its SDK request callable."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-metered-unsent-rate-")

import contextvars
import io
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stderr
from types import SimpleNamespace
from unittest.mock import patch

from _private_module_time import ledger_budget_clock, private_module_time
from _runner_budget_calibration import scaled_test_hang_guard_seconds

import spendguard
spendguard.require()

from spendguard.generate.execution import adapters
from spendguard.generate.execution import execution_accessors, vendor_call
from spendguard.manage.token_operations import dispatch, lane_queue, lane_recovery, xp_rate_window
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
TEST_CONCURRENT_REQUESTS = 2
TEST_RENDEZVOUS_TIMEOUT_S = 1.0
TEST_ORIGINAL_ERROR = "caller failed before provider entry"
TEST_CLEANUP_ERROR = "cleanup write refused"
TEST_LANE_ERROR = "subscription lane missed"
TEST_LANE_NAME = "codex"
TEST_CLIENT_ERROR = "client construction refused"
TEST_API_KEY_ENV = "OPENAI_API_KEY"


@contextmanager
def frozen_metered_reservation_deadline_clock():
    clock_origin = time.monotonic()
    original_reserve = xp_rate_window.reserve

    def reserve_with_frozen_elapsed_clock(*args, **kwargs):
        return original_reserve(*args, elapsed_clock=lambda: clock_origin, **kwargs)

    with ExitStack() as clock_patches:
        clock_patches.enter_context(ledger_budget_clock(lambda: clock_origin, adapters, dispatch,
                                                         lane_queue, vendor_call, xp_rate_window))
        clock_patches.enter_context(patch.object(xp_rate_window, "reserve",
                                                 side_effect=reserve_with_frozen_elapsed_clock))
        yield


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


def reserved_ids():
    with config.ledger_op("xp_rate", xp_rate_window._ensure_xp_rate_schema) as connection:
        return {row[0] for row in connection.execute(
            "SELECT reservation_id FROM xp_rate WHERE k=?", (TEST_KEY,)
        )}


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
        with ExitStack() as no_wait:
            for module in (adapters, dispatch, lane_queue, vendor_call, xp_rate_window):
                no_wait.enter_context(patch.object(
                    module, "time", private_module_time(module, sleep=reject_rate_wait)))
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


class FirstMarkerExitRendezvous:
    """Force both old marker reads to finish before either old marker write."""

    def __init__(self):
        self.lock = threading.Lock()
        self.count_lock = threading.Lock()
        self.exits = 0
        self.second_exit = threading.Event()

    def __enter__(self):
        self.lock.acquire()
        return self

    def __exit__(self, *_exception):
        self.lock.release()
        with self.count_lock:
            self.exits += 1
            first_exit = self.exits == 1
            if self.exits == TEST_CONCURRENT_REQUESTS:
                self.second_exit.set()
        if first_exit:
            assert self.second_exit.wait(scaled_test_hang_guard_seconds())


def test_copied_admission_claims_one_row_per_concurrent_provider_entry():
    reset_test_rate_window()
    with frozen_metered_reservation_deadline_clock(), \
            patch.dict(os.environ, {TEST_TPM_ENV: str(TEST_ESTIMATE * TEST_CONCURRENT_REQUESTS + 1)}):
        dispatch.acquire(TEST_PROVIDER, TEST_MODEL, TEST_DEADLINE_S,
                         skip_lane=True, est_tokens=TEST_ESTIMATE)
        try:
            attempt = execution_accessors.metered_rate_attempt_context.get().__self__
            attempt.lock = FirstMarkerExitRendezvous()
            contexts = [contextvars.copy_context() for _ in range(TEST_CONCURRENT_REQUESTS)]
            start = threading.Barrier(TEST_CONCURRENT_REQUESTS)
            entered = []

            def provider_entry(context):
                start.wait(scaled_test_hang_guard_seconds())
                return context.run(execution_accessors.admit_prepared_provider_call,
                                   lambda: entered.append(reserved_ids()))

            with ThreadPoolExecutor(max_workers=TEST_CONCURRENT_REQUESTS) as pool:
                futures = [pool.submit(provider_entry, context) for context in contexts]
                for future in futures:
                    future.result(timeout=scaled_test_hang_guard_seconds())
            assert len(entered) == TEST_CONCURRENT_REQUESTS, entered
            assert len(reserved_ids()) == TEST_CONCURRENT_REQUESTS, reserved_ids()
            assert reserved_tokens() == TEST_ESTIMATE * TEST_CONCURRENT_REQUESTS
        finally:
            dispatch.release(TEST_PROVIDER, TEST_MODEL, skip_lane=True)


def test_failed_return_preserves_original_error_and_expires_row():
    reset_test_rate_window()
    with frozen_metered_reservation_deadline_clock():
        dispatch.acquire(TEST_PROVIDER, TEST_MODEL, TEST_DEADLINE_S,
                         skip_lane=True, est_tokens=TEST_ESTIMATE)
        attempt = execution_accessors.metered_rate_attempt_context.get().__self__
        identifier = attempt.initial.identifier
        assert identifier in reserved_ids()
        recorded = io.StringIO()
        with redirect_stderr(recorded), \
             patch("spendguard.store.money_ledger.run_ledger_write", side_effect=RuntimeError(TEST_CLEANUP_ERROR)):
            try:
                try:
                    raise ValueError(TEST_ORIGINAL_ERROR)
                finally:
                    dispatch.release(TEST_PROVIDER, TEST_MODEL, skip_lane=True)
            except ValueError as error:
                assert str(error) == TEST_ORIGINAL_ERROR
            else:
                raise AssertionError("original caller failure was replaced")
        assert reserved_ids() == {identifier}
        assert reserved_tokens() == TEST_ESTIMATE
        future = time.time() + max(window for window, _, _ in attempt.limits) + TEST_RENDEZVOUS_TIMEOUT_S
        replacement = dispatch._MeteredRateRowHandle()
        xp_rate_window.reserve(TEST_KEY, attempt.limits, TEST_ESTIMATE, deadline_s=TEST_DEADLINE_S,
                               clock=lambda: future, reservation=replacement)
        assert reserved_ids() == {replacement.identifier}
        assert reserved_tokens() == TEST_ESTIMATE
        assert identifier in recorded.getvalue() and TEST_CLEANUP_ERROR in recorded.getvalue(), recorded.getvalue()


def test_lane_miss_handoff_returns_unsent_metered_reservation():
    reset_test_rate_window()
    lane_module = SimpleNamespace(run_prompt=lambda *_args, **_kwargs: {"error": TEST_LANE_ERROR})
    with frozen_metered_reservation_deadline_clock(), \
         patch.dict(os.environ, {TEST_API_KEY_ENV: uuid.uuid4().hex}), \
         patch.object(adapters, "_lane_for", return_value=(TEST_LANE_NAME, lane_module)), \
         patch.object(adapters, "_authoritative_lane_auth_status", return_value=None), \
         patch.object(lane_queue, "hold_free_recovery", return_value={
             "error": TEST_LANE_ERROR, "_free_hold": {"deadline_exhausted": True}}), \
         patch.object(lane_recovery.LaneRecoveryProof, "authorize_metered_recovery",
                      lambda self, *_args: setattr(self, "gate_authorized", True)), \
         patch("openai.OpenAI", side_effect=RuntimeError(TEST_CLIENT_ERROR)):
        result = adapters._call_once(TEST_MODEL, TEST_PROMPT, max_tokens=TEST_OUTPUT_TOKENS,
                                     timeout_s=TEST_DEADLINE_S, executor=TEST_LANE_NAME,
                                     allow_metered_fallback=True, _no_sub=True, intent=TEST_INTENT)
    assert result.get("error") and TEST_CLIENT_ERROR in result["error"], result
    assert result.get("fell_from") == TEST_LANE_NAME, result
    assert reserved_ids() == set(), reserved_ids()


if __name__ == "__main__":
    os.environ.setdefault(TEST_API_KEY_ENV, uuid.uuid4().hex)
    os.environ["SPENDGUARD_ADVISOR_EXECUTOR"] = "api"
    os.environ[TEST_TPM_ENV] = str(TEST_TOKEN_CAP)
    for case in (test_fallback_unsent_reservation_returns,
                 test_fallback_sent_failure_retains_reservation,
                 test_direct_unsent_reservation_returns,
                 test_direct_sent_failure_retains_reservation,
                 test_copied_admission_claims_one_row_per_concurrent_provider_entry,
                 test_failed_return_preserves_original_error_and_expires_row,
                 test_lane_miss_handoff_returns_unsent_metered_reservation):
        case()
    print("metered unsent rate reservation: 7 cases passed")
