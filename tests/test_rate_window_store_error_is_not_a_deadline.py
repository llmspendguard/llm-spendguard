"""A shared-store refusal preserves its cause and retries only transient SQLite failures."""
import sqlite3
import sys
import tempfile
from contextlib import nullcontext
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard import adapters, dispatch, ledger_writer, xp_rate_window as rate
from spendguard.store.spend_search import ledger_read_accessors
from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline, LedgerRequestAbandoned

RATE_TEST_BUDGET = 1.0
RATE_TEST_START = 1000.0
RATE_TEST_CLOCK_TICK = 0.001

RATE_TEST_WINDOW = 1.0
RATE_TEST_LIMITS = [(RATE_TEST_WINDOW, 1, None)]
RATE_TEST_BUSY_RETRIES = 2
RATE_TEST_STORE_FAILURE_CLASS = "RateWindowStoreFailure"
RATE_TEST_STORE_FAILURE_TEXT = "shared rate store failed"
RATE_TEST_REASON = "request abandoned by test"
RATE_TEST_VENDOR = "rate-window-test"
RATE_TEST_MODEL = "rate-window-model"
RATE_TEST_RPM = 60
RATE_TEST_DATABASE = "rate-test.sqlite"
RATE_TEST_TABLE = "rate_test_table"
RATE_TEST_MISSING_SQL = "SELECT * FROM absent_rate_test_table"
RATE_TEST_CREATE_SQL = "CREATE TABLE rate_test_table (value INTEGER)"
RATE_TEST_LANE = "rate-test-lane"
RATE_TEST_CONCURRENCY = "1"
RATE_TEST_WRITE_SQL = "INSERT INTO rate_test_table VALUES (1)"


class RateStoreTestClock:
    def __init__(self):
        self.value = RATE_TEST_START
        self.sleeps = []

    def now(self):
        return self.value

    def sleep(self, duration):
        self.sleeps.append(duration)
        self.value += duration + RATE_TEST_CLOCK_TICK


def rate_test_primary_mask():
    from spendguard.store.spend_search.ledger_read_contracts import LEDGER_READ_SQLITE_PRIMARY_CODE_MASK
    return LEDGER_READ_SQLITE_PRIMARY_CODE_MASK


def capture_rate_sqlite_error(connection, statement):
    try:
        connection.execute(statement)
    except sqlite3.OperationalError as error:
        return error
    raise AssertionError("SQLite did not raise an OperationalError")


def exercise_rate_store_refusal(error):
    clock = RateStoreTestClock()
    with patch.object(rate, "_commit_rate_window_reservation", side_effect=error) as commit:
        try:
            rate.reserve(__name__, RATE_TEST_LIMITS, deadline_s=RATE_TEST_BUDGET, clock=clock.now,
                         elapsed_clock=clock.now, sleep=clock.sleep)
        except Exception as caught:
            assert type(caught).__name__ == RATE_TEST_STORE_FAILURE_CLASS and not isinstance(caught, rate.RateDeadline), f"observed {type(caught).__name__}: {caught}"
            assert RATE_TEST_STORE_FAILURE_TEXT in str(caught), f"observed {type(caught).__name__}: {caught}"
            assert commit.call_count == 1, f"attempts={commit.call_count}; message={caught}"
            assert not clock.sleeps, f"observed {type(caught).__name__}: {caught}"
            assert type(error).__name__ in str(caught) and str(error) in str(caught), f"observed {type(caught).__name__}: {caught}"
            assert "saturated" not in str(caught) and "deadline" not in str(caught), f"observed {type(caught).__name__}: {caught}"
            assert caught.__cause__ is error, f"observed {type(caught).__name__}: {caught}"
        else:
            raise AssertionError("store failure admitted")


def non_transient_store_error_fails_at_once_with_real_reason():
    with sqlite3.connect(":memory:") as connection:
        exercise_rate_store_refusal(capture_rate_sqlite_error(connection, RATE_TEST_MISSING_SQL))


def readonly_store_error_fails_at_once_with_real_reason():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / RATE_TEST_DATABASE
        with sqlite3.connect(path) as connection:
            connection.execute(RATE_TEST_CREATE_SQL)
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as connection:
            exercise_rate_store_refusal(capture_rate_sqlite_error(connection, RATE_TEST_WRITE_SQL))


def exercise_rate_busy_error(callback):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / RATE_TEST_DATABASE
        with sqlite3.connect(path) as holder, sqlite3.connect(path, timeout=0) as contender:
            holder.execute(RATE_TEST_CREATE_SQL)
            holder.execute("BEGIN IMMEDIATE")
            error = capture_rate_sqlite_error(contender, RATE_TEST_WRITE_SQL)
            assert error.sqlite_errorcode & rate_test_primary_mask() == sqlite3.SQLITE_BUSY, 'assertion failed: error.sqlite_errorcode & rate_test_primary_mask() == sqlite3.SQLITE_BUSY'
            callback(error)


def busy_store_is_retried_then_admitted():
    def exercise(error):
        clock = RateStoreTestClock()
        original = rate._commit_rate_window_reservation
        attempts = []
        def transient_then_commit(*args):
            attempts.append(True)
            if len(attempts) <= RATE_TEST_BUSY_RETRIES:
                raise error
            return original(*args)
        with patch.object(rate, "_commit_rate_window_reservation", side_effect=transient_then_commit):
            rate.reserve(busy_store_is_retried_then_admitted.__name__, RATE_TEST_LIMITS,
                         deadline_s=RATE_TEST_BUDGET, clock=clock.now, elapsed_clock=clock.now, sleep=clock.sleep)
        assert len(attempts) == RATE_TEST_BUSY_RETRIES + 1, 'assertion failed: len(attempts) == RATE_TEST_BUSY_RETRIES + 1'
    exercise_rate_busy_error(exercise)


def busy_store_past_deadline_still_reports_deadline():
    def exercise(error, inherited):
        clock = RateStoreTestClock()
        attempts = []

        def resolve_test_deadline(deadline_at):
            if inherited:
                deadline_at = min(deadline_at, RATE_TEST_START + RATE_TEST_BUDGET / 2)
            if clock.now() >= deadline_at:
                raise LedgerQueryDeadline(RATE_TEST_BUDGET)
            return deadline_at

        def busy_attempt(*args):
            attempts.append(True)
            raise error

        def expire_after_retry(duration):
            clock.sleep(duration)
            clock.value += RATE_TEST_BUDGET

        with patch.object(rate, "time", SimpleNamespace(monotonic=clock.now)), \
             patch.object(ledger_read_accessors, "resolve_effective_ledger_admission_deadline",
                          side_effect=resolve_test_deadline), \
             patch.object(ledger_read_accessors, "resolve_ledger_request_scope", return_value=nullcontext()), \
             patch.object(ledger_writer, "run_ledger_write", side_effect=lambda operation, **kwargs: operation()), \
             patch.object(rate, "_commit_rate_window_reservation", side_effect=busy_attempt):
            try:
                rate.reserve(__name__, RATE_TEST_LIMITS, deadline_s=RATE_TEST_BUDGET, clock=clock.now,
                             elapsed_clock=clock.now, sleep=expire_after_retry)
            except rate.RateDeadline as caught:
                if inherited:
                    assert "reservation deadline exhausted" in str(caught), f"observed {type(caught).__name__}: {caught}"
                else:
                    assert "saturated" in str(caught) and "deadline" in str(caught), f"observed {type(caught).__name__}: {caught}"
                assert clock.sleeps and len(attempts) == 1, f"observed {type(caught).__name__}: {caught}"
            else:
                raise AssertionError("busy store admitted")
    exercise_rate_busy_error(lambda error: (exercise(error, False), exercise(error, True)))


def abandoned_request_is_named_not_called_a_deadline():
    exercise_rate_store_refusal(LedgerRequestAbandoned(RATE_TEST_REASON))


def ledger_deadline_still_reports_deadline_exhausted():
    with patch.object(rate, "_commit_rate_window_reservation", side_effect=LedgerQueryDeadline(RATE_TEST_BUDGET)):
        try:
            rate.reserve(__name__, RATE_TEST_LIMITS, deadline_s=RATE_TEST_BUDGET)
        except rate.RateDeadline as caught:
            assert "deadline exhausted" in str(caught), f"observed {type(caught).__name__}: {caught}"
        else:
            raise AssertionError("expired request admitted")


def governor_still_refuses_on_non_transient_store_error():
    with sqlite3.connect(":memory:") as connection:
        error = capture_rate_sqlite_error(connection, RATE_TEST_MISSING_SQL)
        governor = dispatch.Governor()
        with patch.object(dispatch, "_GOV", governor), patch.object(dispatch, "_off", return_value=False), \
             patch.object(rate, "_xp_rate_off", return_value=False), \
             patch.object(dispatch, "_catalog_rate", return_value=(RATE_TEST_RPM, 0)), \
             patch.object(dispatch, "_learned_conn", return_value=0), \
             patch.object(dispatch._LearnedLimits, "for_vendor", return_value={}), \
             patch.object(rate, "_commit_rate_window_reservation", side_effect=error):
            admission = dispatch.admit(RATE_TEST_VENDOR, RATE_TEST_MODEL, RATE_TEST_BUDGET, shed=False)
        observed = f"observed {type(admission).__name__}: {admission.error}"
        assert not admission.ok and not admission.held, observed
        assert RATE_TEST_STORE_FAILURE_CLASS in admission.error and RATE_TEST_STORE_FAILURE_TEXT in admission.error, observed
        assert type(error).__name__ in admission.error and str(error) in admission.error, observed
        assert all(bucket.in_flight == 0 for bucket in governor._buckets.values()), observed



def exercise_shed_rate_store_failure(metered_timeout):
    with sqlite3.connect(":memory:") as connection:
        error = capture_rate_sqlite_error(connection, RATE_TEST_MISSING_SQL)
        governor = dispatch.Governor()
        with patch.object(dispatch, "_GOV", governor), patch.object(dispatch, "_off", return_value=False), \
             patch.object(dispatch, "_xp_off", return_value=True), \
             patch.object(adapters, "_lane_for", return_value=(RATE_TEST_LANE, object())), \
             patch.dict("os.environ", {"SPENDGUARD_DISPATCH_LANE_CONCURRENCY": RATE_TEST_CONCURRENCY,
                                      "SPENDGUARD_DISPATCH_VENDOR_CONCURRENCY": RATE_TEST_CONCURRENCY}), \
             patch.object(dispatch, "_catalog_rate", return_value=(RATE_TEST_RPM, 0)), \
             patch.object(dispatch, "_learned_conn", return_value=0), \
             patch.object(dispatch._LearnedLimits, "for_vendor", return_value={}):
            with patch.object(rate, "_xp_rate_off", return_value=True):
                dispatch.acquire(RATE_TEST_VENDOR, RATE_TEST_MODEL, RATE_TEST_BUDGET)
                if metered_timeout:
                    dispatch.acquire(RATE_TEST_VENDOR, RATE_TEST_MODEL, RATE_TEST_BUDGET, skip_lane=True)
            try:
                with patch.object(rate, "_xp_rate_off", return_value=False), \
                     patch.object(rate, "_commit_rate_window_reservation", side_effect=error):
                    try:
                        admission = dispatch.admit(RATE_TEST_VENDOR, RATE_TEST_MODEL, RATE_TEST_BUDGET, shed=True)
                    except Exception as caught:
                        raise AssertionError(f"observed {type(caught).__name__}: {caught}") from caught
            finally:
                if metered_timeout:
                    dispatch.release(RATE_TEST_VENDOR, RATE_TEST_MODEL, skip_lane=True)
                dispatch.release(RATE_TEST_VENDOR, RATE_TEST_MODEL)
        observed = f"observed {type(admission).__name__}: {admission.error}"
        assert isinstance(admission, dispatch._Admission), observed
        assert not admission.ok and not admission.shed and not admission.held, observed
        assert len(governor._buckets) == 2 and all(bucket.in_flight == 0 for bucket in governor._buckets.values()), observed
        if metered_timeout:
            assert "dispatch slot" in admission.error and "deadline" in admission.error, observed
            assert "governor unavailable" not in admission.error, observed
        else:
            assert "dispatch.admit: governor unavailable" in admission.error, observed
            assert RATE_TEST_STORE_FAILURE_CLASS in admission.error and RATE_TEST_STORE_FAILURE_TEXT in admission.error, observed
            assert str(error) in admission.error, observed


def admit_shed_path_refuses_on_store_failure_instead_of_raising():
    exercise_shed_rate_store_failure(False)


def admit_shed_path_still_reports_a_genuine_metered_timeout():
    exercise_shed_rate_store_failure(True)

def acquire_or_none_propagates_store_failure_without_holding_slot():
    with sqlite3.connect(":memory:") as connection:
        error = capture_rate_sqlite_error(connection, RATE_TEST_MISSING_SQL)
        governor = dispatch.Governor()
        with patch.object(dispatch, "_GOV", governor), patch.object(dispatch, "_off", return_value=False), \
             patch.object(rate, "_xp_rate_off", return_value=False), \
             patch.object(dispatch, "_catalog_rate", return_value=(RATE_TEST_RPM, 0)), \
             patch.object(dispatch, "_learned_conn", return_value=0), \
             patch.object(dispatch._LearnedLimits, "for_vendor", return_value={}), \
             patch.object(rate, "_commit_rate_window_reservation", side_effect=error):
            try:
                slot = dispatch.acquire_or_none(RATE_TEST_VENDOR, RATE_TEST_MODEL, RATE_TEST_BUDGET)
            except Exception as caught:
                observed = f"observed {type(caught).__name__}: {caught}"
                assert type(caught).__name__ == RATE_TEST_STORE_FAILURE_CLASS and not isinstance(caught, rate.RateDeadline), observed
                assert RATE_TEST_STORE_FAILURE_TEXT in str(caught) and str(error) in str(caught), observed
                assert caught.__cause__ is error, observed
                assert all(bucket.in_flight == 0 for bucket in governor._buckets.values()), observed
            else:
                raise AssertionError(f"observed {type(slot).__name__}: {slot}")


if __name__ == "__main__":
    cases = [non_transient_store_error_fails_at_once_with_real_reason,
             readonly_store_error_fails_at_once_with_real_reason,
             busy_store_is_retried_then_admitted, busy_store_past_deadline_still_reports_deadline,
             abandoned_request_is_named_not_called_a_deadline, ledger_deadline_still_reports_deadline_exhausted,
             governor_still_refuses_on_non_transient_store_error,
             admit_shed_path_refuses_on_store_failure_instead_of_raising,
             admit_shed_path_still_reports_a_genuine_metered_timeout,
             acquire_or_none_propagates_store_failure_without_holding_slot]
    failures = 0
    for case in cases:
        try:
            case()
            print(f"PASS {case.__name__}", flush=True)
        except Exception as error:
            failures += 1
            print(f"FAIL {case.__name__}: {type(error).__name__}: {error}", flush=True)
    sys.exit(bool(failures))
