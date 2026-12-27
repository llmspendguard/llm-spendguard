"""A refused ledger write cannot subsequently commit."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import sys
import tempfile
import threading
import os
from concurrent.futures import Future as LedgerOutcomeFuture, TimeoutError as LedgerFutureTimeout
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from _private_module_time import ledger_budget_clock
from _pytest_fixture_bridge import run_pytest_style
from _runner_budget_calibration import scaled_test_hang_guard_seconds
from spendguard import config, ledger_writer
from spendguard.ledger_read import LedgerQueryDeadline
from spendguard.store.configuration import ledger_connection
from spendguard.store.spend_search import ledger_read_contracts

OUTCOME_DEADLINE_S = 0.5
OUTCOME_GRACE_S = 2.0
OUTCOME_UNKNOWN_GRACE_S = 0.2
OUTCOME_RESULT = "committed"
OUTCOME_CALLBACK_FAILURE = "callback failed"
OUTCOME_CREATE = "CREATE TABLE commit_outcome_probe (value TEXT)"
OUTCOME_INSERT = "INSERT INTO commit_outcome_probe VALUES (?)"
OUTCOME_COUNT = "SELECT COUNT(*) FROM commit_outcome_probe"


def exercise_ledger_write_outcome(monkeypatch, *, queued=False, commit_boundary=False, unknown=False, callback_failure=False):
    clock_now = [0.0]
    with ledger_budget_clock(lambda: clock_now[0]):
        return exercise_ledger_write_outcome_under_clock(
            monkeypatch, clock_now, queued=queued, commit_boundary=commit_boundary,
            unknown=unknown, callback_failure=callback_failure)


def exercise_ledger_write_outcome_under_clock(monkeypatch, clock_now, *, queued, commit_boundary, unknown,
                                              callback_failure):
    with tempfile.TemporaryDirectory(prefix=__name__) as directory:
        path = Path(directory) / "ledger.sqlite"
        ledger_writer.run_ledger_write(lambda: ledger_writer.current_ledger_writer_connection().execute(OUTCOME_CREATE), path)
        entered = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        callback_ran = threading.Event()
        submitted = threading.Event()
        admission_attempted = threading.Event()
        first_waiting = threading.Event()
        deadline_advanced = threading.Event()
        outcome_grace_waiting = threading.Event()
        outcome = []
        original_check = ledger_connection.require_live_ledger_writer_request
        monkeypatch.setattr(config, "LEDGER_WRITE_IN_FLIGHT_OUTCOME_BUDGET_S",
                            OUTCOME_UNKNOWN_GRACE_S if unknown else OUTCOME_GRACE_S, raising=False)

        def pause_after_live_commit_check():
            original_check()
            if commit_boundary and callback_ran.is_set():
                entered.set()
                assert release.wait(scaled_test_hang_guard_seconds())

        monkeypatch.setattr(ledger_connection, "require_live_ledger_writer_request", pause_after_live_commit_check)

        def insert_outcome_row():
            callback_ran.set()
            connection = ledger_writer.current_ledger_writer_connection()
            connection.execute(OUTCOME_INSERT, (OUTCOME_RESULT,))
            connection.commit()
            if not commit_boundary:
                entered.set()
                assert release.wait(scaled_test_hang_guard_seconds())
            if callback_failure:
                raise ValueError(OUTCOME_CALLBACK_FAILURE)
            return OUTCOME_RESULT

        def hold_writer():
            entered.set()
            assert release.wait(scaled_test_hang_guard_seconds())

        blocker = None
        if queued:
            blocker = threading.Thread(target=lambda: ledger_writer.run_ledger_write(hold_writer, path))
            blocker.start()
            assert entered.wait(scaled_test_hang_guard_seconds())
            entered.clear()
        deadline_at = clock_now[0] + OUTCOME_DEADLINE_S
        original_dispatch = ledger_writer._dispatch_admitted_ledger_write
        original_future = ledger_writer.Future

        def dispatch_with_submission_signal(owner, callback, remaining_deadline):
            if callback is not insert_outcome_row:
                return original_dispatch(owner, callback, remaining_deadline)
            original_put = owner.jobs.put

            def enqueue_and_signal(*args, **kwargs):
                result = original_put(*args, **kwargs)
                submitted.set()
                return result

            with patch.object(owner.jobs, "put", side_effect=enqueue_and_signal):
                return original_dispatch(owner, callback, remaining_deadline)

        monkeypatch.setattr(ledger_writer, "_dispatch_admitted_ledger_write", dispatch_with_submission_signal)

        if not queued and not unknown:
            class ObservedLateOutcomeFuture(LedgerOutcomeFuture):
                def result(self, timeout=None):
                    if not first_waiting.is_set():
                        assert timeout is not None and timeout <= OUTCOME_DEADLINE_S
                        first_waiting.set()
                        assert deadline_advanced.wait(scaled_test_hang_guard_seconds())
                        raise LedgerFutureTimeout()
                    assert timeout == OUTCOME_GRACE_S
                    assert entered.is_set() and not release.is_set()
                    outcome_grace_waiting.set()
                    return super().result(timeout=scaled_test_hang_guard_seconds())

            monkeypatch.setattr(ledger_writer, "Future", ObservedLateOutcomeFuture)

        def call_outcome_write():
            try:
                outcome.append(ledger_writer.run_ledger_write(insert_outcome_row, path, deadline_at=deadline_at))
            except BaseException as error:
                outcome.append(error)
            finally:
                finished.set()

        caller = threading.Thread(target=call_outcome_write)
        if queued:
            owner = ledger_writer._ledger_writer_registry[os.path.realpath(os.fspath(path))]
            original_lock = ledger_writer.deadline_ledger_writer_lock

            @contextmanager
            def observe_queued_admission(lock, **kwargs):
                if threading.current_thread() is caller and lock is owner.admission:
                    admission_attempted.set()
                with original_lock(lock, **kwargs):
                    yield

            monkeypatch.setattr(ledger_writer, "deadline_ledger_writer_lock", observe_queued_admission)
        caller.start()
        try:
            if queued:
                assert admission_attempted.wait(scaled_test_hang_guard_seconds())
            else:
                assert submitted.wait(scaled_test_hang_guard_seconds())
                assert entered.wait(scaled_test_hang_guard_seconds())
            if queued or unknown:
                clock_now[0] = deadline_at
                assert finished.wait(scaled_test_hang_guard_seconds())
            else:
                assert first_waiting.wait(scaled_test_hang_guard_seconds())
                clock_now[0] = deadline_at
                deadline_advanced.set()
                assert outcome_grace_waiting.wait(scaled_test_hang_guard_seconds())
                release.set()
                assert finished.wait(scaled_test_hang_guard_seconds())
        finally:
            release.set()
            caller.join(scaled_test_hang_guard_seconds())
            if blocker is not None:
                blocker.join(scaled_test_hang_guard_seconds())
        assert not caller.is_alive() and (blocker is None or not blocker.is_alive())
        monkeypatch.setattr(ledger_writer, "Future", original_future)
        count = ledger_writer.run_ledger_write(
            lambda: ledger_writer.current_ledger_writer_connection().execute(OUTCOME_COUNT).fetchone()[0], path)
        ledger_writer.close_ledger_writers()
        return outcome[0], count, callback_ran.is_set()


def test_commit_boundary_outcome_matches_durable_row(monkeypatch):
    outcome, count, _ = exercise_ledger_write_outcome(monkeypatch, commit_boundary=True)
    assert ((outcome == OUTCOME_RESULT and count == 1)
            or (isinstance(outcome, LedgerQueryDeadline) and count == 0)), (outcome, count)


def test_cancelled_queued_ledger_write_never_runs(monkeypatch):
    outcome, count, ran = exercise_ledger_write_outcome(monkeypatch, queued=True)
    assert isinstance(outcome, LedgerQueryDeadline) and count == 0 and not ran, (outcome, count, ran)



def test_expired_queued_write_skips_callback_after_live_check(monkeypatch):
    clock_now = [0.0]
    with ledger_budget_clock(lambda: clock_now[0]):
        exercise_expired_queued_write_after_live_check(monkeypatch, clock_now)


def exercise_expired_queued_write_after_live_check(monkeypatch, clock_now):
    with tempfile.TemporaryDirectory(prefix=__name__) as directory:
        path = Path(directory) / "ledger.sqlite"
        ledger_writer.run_ledger_write(lambda: None, path)
        lease_checked, checked, release, finished, ran = (threading.Event() for _ in range(5))
        original = ledger_writer.require_ledger_writer_request_live
        outcome = []

        def pause_after_writer_live_check():
            original()
            if threading.current_thread().name == ledger_writer.LEDGER_WRITER_THREAD_NAME:
                if lease_checked.is_set():
                    checked.set()
                    assert release.wait(scaled_test_hang_guard_seconds())
                else:
                    lease_checked.set()

        monkeypatch.setattr(ledger_writer, "require_ledger_writer_request_live", pause_after_writer_live_check)

        def submit_pre_callback_write():
            try:
                ledger_writer.run_ledger_write(ran.set, path, deadline_at=clock_now[0] + OUTCOME_DEADLINE_S)
            except BaseException as error:
                outcome.append(error)
            finally:
                finished.set()

        caller = threading.Thread(target=submit_pre_callback_write)
        caller.start()
        try:
            assert checked.wait(scaled_test_hang_guard_seconds())
            clock_now[0] = OUTCOME_DEADLINE_S
            assert finished.wait(scaled_test_hang_guard_seconds())
        finally:
            release.set()
            caller.join(scaled_test_hang_guard_seconds())
            ledger_writer.close_ledger_writers()
        assert not caller.is_alive() and isinstance(outcome[0], LedgerQueryDeadline) and not ran.is_set()


def test_running_ledger_write_reports_success(monkeypatch):
    outcome, count, _ = exercise_ledger_write_outcome(monkeypatch)
    assert outcome == OUTCOME_RESULT and count == 1, (outcome, count)


def test_running_ledger_write_reports_callback_error(monkeypatch):
    outcome, count, _ = exercise_ledger_write_outcome(monkeypatch, callback_failure=True)
    assert isinstance(outcome, ValueError) and str(outcome) == OUTCOME_CALLBACK_FAILURE and count == 1


def test_running_ledger_write_reports_unknown(monkeypatch):
    outcome, count, _ = exercise_ledger_write_outcome(monkeypatch, unknown=True)
    unknown_type = getattr(ledger_read_contracts, "LedgerWriteOutcomeUnknown", ())
    assert isinstance(outcome, unknown_type) and "may have committed" in str(outcome) and count == 1, (outcome, count)


if __name__ == "__main__":
    outcome_tests = (test_commit_boundary_outcome_matches_durable_row,
                     test_cancelled_queued_ledger_write_never_runs,
                     test_expired_queued_write_skips_callback_after_live_check,
                     test_running_ledger_write_reports_success,
                     test_running_ledger_write_reports_callback_error,
                     test_running_ledger_write_reports_unknown)
    sys.exit(run_pytest_style({test.__name__: test for test in outcome_tests}))
