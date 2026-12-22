"""Admission failures preserve their cause and never reach a provider."""
import sqlite3
import sys
import tempfile
from contextlib import ExitStack
from unittest.mock import Mock, patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard import adapters, dispatch, vendor_call, xp_rate_window as rate
from spendguard.generate.execution import execution_accessors

REFUSAL_VENDOR = "refusal-test-vendor"
REFUSAL_MODEL = "refusal-test-model"
REFUSAL_PROMPT = "offline admission test"
REFUSAL_INTENT = "admission-refusal-test"
REFUSAL_BUDGET = 1.0
REFUSAL_NON_TIMING_BUDGET = 24 * 60 * 60
REFUSAL_RPM = 60
REFUSAL_DEADLINE = "deadline_exceeded"
REFUSAL_GOVERNOR = "governor_unavailable"
REFUSAL_GOVERNOR_TEXT = "governor unavailable"
REFUSAL_STORE_CLASS = "RateWindowStoreFailure"
REFUSAL_STORE_TEXT = "shared rate store failed"
REFUSAL_MISSING_SQL = "SELECT * FROM absent_refusal_test_table"
REFUSAL_TIMEOUT_TEXT = "test saturation deadline"
REFUSAL_LABELS = ("governed", "managed")


def refusal_store_error():
    with sqlite3.connect(":memory:") as connection:
        try:
            connection.execute(REFUSAL_MISSING_SQL)
        except sqlite3.OperationalError as error:
            return error
    raise AssertionError("observed no SQLite OperationalError")


def refusal_setup(stack, error=None, timeout=False):
    governor = dispatch.Governor()
    stack.enter_context(patch.object(dispatch, "_GOV", governor))
    stack.enter_context(patch.object(dispatch, "_off", return_value=False))
    stack.enter_context(patch.object(dispatch, "_catalog_rate", return_value=(REFUSAL_RPM, 0)))
    stack.enter_context(patch.object(dispatch, "_learned_conn", return_value=0))
    stack.enter_context(patch.object(dispatch._LearnedLimits, "for_vendor", return_value={}))
    stack.enter_context(patch.object(rate, "_xp_rate_off", return_value=False))
    if timeout:
        stack.enter_context(patch.object(dispatch, "acquire", side_effect=dispatch.DispatchTimeout(REFUSAL_TIMEOUT_TEXT)))
    else:
        stack.enter_context(patch.object(rate, "_commit_rate_window_reservation", side_effect=error))
    transport = Mock(side_effect=AssertionError("provider transport called"))
    stack.enter_context(patch.object(vendor_call, "_attempt", transport))
    stack.enter_context(patch.object(adapters, "_call_guarded", transport))
    stack.enter_context(patch.object(adapters, "provider_for", return_value=REFUSAL_VENDOR))
    stack.enter_context(patch.object(adapters, "_manage_all_enabled", return_value=True))
    return transport


def refusal_check_store_text(text, error, observed):
    for fragment in (REFUSAL_GOVERNOR_TEXT, REFUSAL_STORE_CLASS, REFUSAL_STORE_TEXT, str(error)):
        assert fragment in (text or ""), f"{observed}; missing {fragment!r}"


def vendor_call_names_governor_failure_not_deadline():
    error = refusal_store_error()
    with ExitStack() as stack:
        transport = refusal_setup(stack, error)
        result = vendor_call.call(REFUSAL_VENDOR, REFUSAL_MODEL, REFUSAL_PROMPT, deadline_s=REFUSAL_NON_TIMING_BUDGET)
    observed = f"observed {type(result).__name__} kind={result.kind!r} error={result.error!r}"
    assert result.kind == REFUSAL_GOVERNOR, observed
    refusal_check_store_text(result.error, error, observed)
    try:
        text_read = result.text
    except vendor_call.NotOk:
        pass
    else:
        raise AssertionError(f"{observed}; .text read {text_read!r} instead of raising NotOk")
    assert transport.call_count == 0, f"{observed}; transport calls={transport.call_count}"


def adapters_call_names_governor_failure_not_deadline():
    for label in REFUSAL_LABELS:
        error = refusal_store_error()
        with ExitStack() as stack:
            transport = refusal_setup(stack, error)
            result = adapters.call(REFUSAL_MODEL, REFUSAL_PROMPT, intent=REFUSAL_INTENT,
                                   governed=(label == REFUSAL_LABELS[0]), timeout_s=REFUSAL_NON_TIMING_BUDGET)
        observed = f"observed {type(result).__name__} label={label!r} result={result!r}"
        assert result.get("text") is None, observed
        assert result.get("error", "").startswith(f"dispatch {REFUSAL_GOVERNOR} ({label}): "), observed
        assert REFUSAL_DEADLINE not in result["error"], observed
        refusal_check_store_text(result["error"], error, observed)
        assert transport.call_count == 0, f"{observed}; transport calls={transport.call_count}"


def vendor_call_genuine_timeout_is_still_deadline_exceeded():
    with ExitStack() as stack:
        transport = refusal_setup(stack, timeout=True)
        result = vendor_call.call(REFUSAL_VENDOR, REFUSAL_MODEL, REFUSAL_PROMPT, deadline_s=REFUSAL_BUDGET)
    observed = f"observed {type(result).__name__} kind={result.kind!r} error={result.error!r}"
    assert result.kind == REFUSAL_DEADLINE, observed
    assert transport.call_count == 0, f"{observed}; transport calls={transport.call_count}"


def adapters_call_genuine_timeout_is_still_deadline_exceeded():
    for label in REFUSAL_LABELS:
        with ExitStack() as stack:
            transport = refusal_setup(stack, timeout=True)
            result = adapters.call(REFUSAL_MODEL, REFUSAL_PROMPT, intent=REFUSAL_INTENT,
                                   governed=(label == REFUSAL_LABELS[0]), timeout_s=REFUSAL_BUDGET)
        observed = f"observed {type(result).__name__} label={label!r} result={result!r}"
        assert result.get("text") is None, observed
        assert result.get("error", "").startswith(f"dispatch {REFUSAL_DEADLINE} ({label}): "), observed
        assert transport.call_count == 0, f"{observed}; transport calls={transport.call_count}"


def hand_built_refusal_without_a_kind_is_a_deadline():
    admission = dispatch._Admission(False, False, False, REFUSAL_VENDOR, REFUSAL_MODEL, False)
    kind = getattr(admission, "refusal_kind", None)
    assert kind == REFUSAL_DEADLINE, f"observed {type(admission).__name__} refusal_kind={kind!r} error={admission.error!r}"


def governor_unavailable_is_a_failure_kind_that_is_not_retryable():
    kind = getattr(execution_accessors, "GOVERNOR_UNAVAILABLE", None)
    for name in ("KINDS", "FAILURES"):
        values = getattr(execution_accessors, name)
        assert kind == REFUSAL_GOVERNOR and kind in values, f"observed kind={kind!r} {name}={values!r}"
    assert kind not in execution_accessors.RETRYABLE, f"observed RETRYABLE={execution_accessors.RETRYABLE!r}"


def queue_settle_fails_a_governor_unavailable_row_instead_of_requeueing():
    from _queue_gated_fixture import install_queue_fixture_gates
    from spendguard import lane_queue as lq

    with tempfile.TemporaryDirectory(prefix="spendguard-refusal-queue-") as home, patch.dict(
        "os.environ", {"SPENDGUARD_HOME": home}
    ):
        install_queue_fixture_gates(lq)
        observed_states = {}
        for outcome, expected in ((REFUSAL_GOVERNOR, "failed"), (execution_accessors.TRANSPORT_ERROR, "pending")):
            intent = f"{REFUSAL_INTENT}-{outcome}"
            rid = lq.enqueue(intent, REFUSAL_PROMPT)
            row = next(row for row in lq.lease(2) if row["intent"] == intent)
            lq.settle(row["id"], {"outcome": outcome, "text": None, "error": REFUSAL_STORE_TEXT})
            with lq._queue_op() as connection:
                state, attempts = connection.execute(
                    "SELECT state, attempts FROM lane_queue WHERE id=?", (rid,)
                ).fetchone()
            assert attempts < lq.MAX_ATTEMPTS_DEFAULT, f"observed attempts={attempts}"
            observed_states[outcome] = (state, expected)
        for outcome in (execution_accessors.TRANSPORT_ERROR, REFUSAL_GOVERNOR):
            state, expected = observed_states[outcome]
            assert state == expected, f"observed outcome={outcome!r} state={state!r}"


def first_ok_files_governor_unavailable_as_a_failure():
    transport = Mock(side_effect=AssertionError("provider transport called"))
    result = vendor_call.Result(REFUSAL_GOVERNOR, REFUSAL_VENDOR, REFUSAL_MODEL, error=REFUSAL_GOVERNOR_TEXT)
    with patch.object(vendor_call, "call", return_value=result), patch.object(vendor_call, "_attempt", transport):
        fan = vendor_call.first_ok([(REFUSAL_VENDOR, REFUSAL_MODEL)], REFUSAL_PROMPT,
                                   deadline_s=REFUSAL_NON_TIMING_BUDGET, wait_for_inflight=True)
    observed = f"observed {type(fan).__name__} result kind={result.kind!r} error={result.error!r} fan={fan!r}"
    assert not fan["complete"] and not fan["ok"] and fan["failed"] == [result], observed
    assert transport.call_count == 0, f"{observed}; transport calls={transport.call_count}"


if __name__ == "__main__":
    cases = (vendor_call_names_governor_failure_not_deadline, adapters_call_names_governor_failure_not_deadline,
             vendor_call_genuine_timeout_is_still_deadline_exceeded, adapters_call_genuine_timeout_is_still_deadline_exceeded,
             hand_built_refusal_without_a_kind_is_a_deadline, governor_unavailable_is_a_failure_kind_that_is_not_retryable,
             queue_settle_fails_a_governor_unavailable_row_instead_of_requeueing,
             first_ok_files_governor_unavailable_as_a_failure)
    failures = 0
    for case in cases:
        try:
            case()
            print(f"[OK] {case.__name__}", flush=True)
        except Exception as error:
            failures += 1
            print(f"[FAIL] {case.__name__}: {type(error).__name__}: {error}", flush=True)
    sys.exit(bool(failures))
