"""Unknown model rates are estimated; genuinely unpriced batch units retain cap policy."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-unpriced-admission-")

import contextlib
import io
import warnings
from unittest.mock import patch
from contextlib import ExitStack

from spendguard import config, content_tokens, gate, pricing

UNPRICED_TEST_MODEL = "unpriced-admission-model"
UNPRICED_TEST_CAP = 1.0
UNPRICED_TEST_INTENT = "unpriced-admission-intent"


def unpriced_admission_context(capped):
    stack = ExitStack()
    stack.enter_context(patch.object(gate._call_corpus_accessors, "resolve_calls_current", return_value={}))
    stack.enter_context(patch.object(gate, "_allow", return_value=False))
    # The ordinary per-run/per-batch defaults are not one of the covering caps.
    stack.enter_context(patch.object(gate, "_rt_budget", return_value=UNPRICED_TEST_CAP))
    stack.enter_context(patch.object(gate, "_cap", return_value=UNPRICED_TEST_CAP))
    stack.enter_context(patch.object(config, "class_cap", return_value=None))
    stack.enter_context(patch.object(config, "daily_cap", return_value=UNPRICED_TEST_CAP if capped else None))
    stack.enter_context(patch.object(config, "monthly_cap", return_value=None))
    stack.enter_context(patch.object(config, "scoped_intent_authorizations", return_value=[]))
    stack.enter_context(patch.object(config, "intent_cap", return_value=None))
    stack.enter_context(patch.object(config, "matching_intent_family_caps", return_value={}))
    return stack


def assert_unpriced_gate_policy(call, surface):
    for capped in (False, True):
        output = io.StringIO()
        with unpriced_admission_context(capped), contextlib.redirect_stderr(output), warnings.catch_warnings(record=True) as notices:
            warnings.simplefilter("always")
            try:
                call()
            except gate.SpendGateRefused:
                assert capped, "uncapped unpriced call was refused"
            else:
                assert not capped, "capped unpriced call was admitted"
                message = output.getvalue() + " ".join(str(notice.message) for notice in notices)
                assert UNPRICED_TEST_MODEL in message and surface in message.lower(), message
                assert "not captured" in message.lower() and "price" in message.lower(), message


def assert_estimated_realtime_gate_policy(call):
    for capped in (False, True):
        with unpriced_admission_context(capped), \
             patch.object(pricing, "estimated_model_token_cost", wraps=pricing.estimated_model_token_cost) as estimated, \
             patch.object(gate, "_rt_precheck_usd", wraps=gate._rt_precheck_usd) as prechecked, \
             contextlib.redirect_stderr(io.StringIO()):
            call()
            estimated.assert_called()
            prechecked.assert_called()


def test_realtime_typed_unpriced_follows_cap_policy():
    with patch.object(pricing, "realtime_cost", side_effect=pricing.PriceUnknownError(UNPRICED_TEST_MODEL)), \
         patch.object(gate, "_autotune"), patch.object(gate, "_inject_usage"):
        assert_estimated_realtime_gate_policy(
            lambda: gate._rt_precheck_guard(lambda _: (UNPRICED_TEST_MODEL, 1, 1), {}))


def test_unpriced_covering_cap_sources():
    calls_cap_applies = gate._calls_cap_applies
    for cap_source in ("intent", "family", "scoped", "total_daily", "total_monthly", "llm_daily", "llm_monthly"):
        with unpriced_admission_context(False), \
             patch.object(gate._call_corpus_accessors, "resolve_calls_current", return_value={"intent": UNPRICED_TEST_INTENT}), \
             patch.object(config, "intent_cap", return_value=UNPRICED_TEST_CAP if cap_source == "intent" else None), \
             patch.object(config, "matching_intent_family_caps", return_value={UNPRICED_TEST_INTENT: UNPRICED_TEST_CAP} if cap_source == "family" else {}), \
             patch.object(gate, "_calls_cap_applies", side_effect=calls_cap_applies), \
             patch.object(config, "scoped_intent_authorizations", return_value=[UNPRICED_TEST_CAP] if cap_source == "scoped" else []), \
             patch.object(config, "daily_cap", return_value=UNPRICED_TEST_CAP if cap_source == "total_daily" else None), \
             patch.object(config, "monthly_cap", return_value=UNPRICED_TEST_CAP if cap_source == "total_monthly" else None), \
             patch.object(config, "class_cap", side_effect=lambda cls, window, bound_cap_source=cap_source: UNPRICED_TEST_CAP if bound_cap_source == f"{cls}_{window}" else None):
            try:
                gate._handle_unpriced_estimate(pricing.PriceUnknownError(UNPRICED_TEST_MODEL), surface="realtime")
            except gate.SpendGateRefused:
                continue
            raise AssertionError(f"{cap_source} failed to cover the unpriced call")


def test_unpriced_allow_override_and_unrelated_intent_cap():
    calls_cap_applies = gate._calls_cap_applies
    for allow_override in (False, True):
        with unpriced_admission_context(False), \
             patch.object(gate._call_corpus_accessors, "resolve_calls_current", return_value={"intent": UNPRICED_TEST_INTENT}), \
             patch.object(gate, "_allow", return_value=allow_override), \
             patch.object(gate, "_calls_cap_applies", side_effect=calls_cap_applies), \
             patch.object(config, "intent_cap", side_effect=lambda label, allowed=allow_override: UNPRICED_TEST_CAP if allowed or label != UNPRICED_TEST_INTENT else None), \
             patch.object(config, "matching_intent_family_caps", return_value={}), \
             contextlib.redirect_stderr(io.StringIO()) as output:
            gate._handle_unpriced_estimate(pricing.PriceUnknownError(UNPRICED_TEST_MODEL), surface="realtime")
            assert "not captured" in output.getvalue().lower()


def test_batch_typed_unpriced_follows_cap_policy():
    for estimator, submit, kwargs in (
        ("_estimate_openai_jsonl", gate._gate_openai_files, {"purpose": "batch", "file": io.BytesIO(b"{}\n")}),
        ("_estimate_anthropic_requests", gate._gate_anthropic, {"requests": [{}]}),
    ):
        with patch.object(gate, estimator, side_effect=pricing.PriceUnknownError(UNPRICED_TEST_MODEL)), \
             patch.object(gate, "_decide_and_account") as account:
            assert_unpriced_gate_policy(lambda submit=submit, kwargs=kwargs: gate._guard(submit, kwargs, ()), "batch")
            account.assert_not_called()


def test_unpriced_batch_after_image_fallback_is_admitted():
    for estimator, submit, kwargs in (
        ("_estimate_openai_jsonl", gate._gate_openai_files, {"purpose": "batch", "file": io.BytesIO(b"{}\n")}),
        ("_estimate_anthropic_requests", gate._gate_anthropic, {"requests": [{}]}),
    ):
        image_error = content_tokens.ImageTokenRuleMissing("image dimensions unavailable")
        image_error.unknown_dimensions = True
        with unpriced_admission_context(False), patch.object(gate, "_cap", return_value=float("inf")), \
             contextlib.redirect_stderr(io.StringIO()) as output, \
             patch.object(gate, estimator, side_effect=[image_error, pricing.PriceUnknownError(UNPRICED_TEST_MODEL)]), \
             patch.object(gate, "_decide_and_account") as account:
            gate._guard(submit, kwargs, ())
            assert "not captured" in output.getvalue().lower()
            assert UNPRICED_TEST_MODEL in output.getvalue()
            account.assert_not_called()


def test_batch_image_fallback_error_records_cause_and_force():
    for forced in (False, True):
        image_error = content_tokens.ImageTokenRuleMissing("image dimensions unavailable")
        image_error.unknown_dimensions = True
        with unpriced_admission_context(False), patch.object(gate, "_cap", return_value=float("inf")), \
             contextlib.redirect_stderr(io.StringIO()), \
             patch.dict(gate.os.environ, {"GATE_FORCE": "0"}), \
             patch.object(gate, "_estimate_openai_jsonl", side_effect=[image_error, ValueError("fallback bug")]), \
             patch.object(gate, "_log") as logged:
            try:
                gate._guard(gate._gate_openai_files, {"purpose": "batch", "file": io.BytesIO(b"{}\n")}, (), force=forced)
            except gate.BatchEstimateUnavailable as error:
                assert not forced and "fallback bug" in str(error)
            else:
                assert forced
            entry = logged.call_args.args[0]
            assert "ValueError: fallback bug" in entry["cause"]
            assert entry["decision"] == ("estimate_unavailable_override" if forced else "estimate_unavailable_refused")


if __name__ == "__main__":
    test_realtime_typed_unpriced_follows_cap_policy()
    test_unpriced_covering_cap_sources()
    test_unpriced_allow_override_and_unrelated_intent_cap()
    test_batch_typed_unpriced_follows_cap_policy()
    test_unpriced_batch_after_image_fallback_is_admitted()
    test_batch_image_fallback_error_records_cause_and_force()
