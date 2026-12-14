"""Committed reads bypass writer admission; schema setup keeps its deadline."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)
import sys
import threading
from contextlib import contextmanager
from unittest.mock import patch

from _pytest_fixture_bridge import run_pytest_style

from spendguard import budget, config, ledger, ledger_read, ledger_writer
from spendguard.store.spend_search import ledger_read as ledger_read_implementation

# Bounds hangs only; this is not a performance claim.
LEDGER_ADMISSION_HANG_LIMIT_S = 60
LEDGER_ADMISSION_HOLD_LIMIT_S = 2 * LEDGER_ADMISSION_HANG_LIMIT_S
LEDGER_ADMISSION_INITIAL_REFUSAL_S = 0.02
LEDGER_ADMISSION_REFUSAL_GROWTH = 2
# The holder keeps writer admission for its whole hold, not the default write budget.
LEDGER_ADMISSION_HOLDER_BUDGET_S = LEDGER_ADMISSION_HOLD_LIMIT_S + LEDGER_ADMISSION_HANG_LIMIT_S
WRITER_REPRO_JOB = __name__
WRITER_SETUP_REPRO_POOL_KEY = __name__


@contextmanager
def occupy_ledger_writer_for_admission_test(ledger_path=None):
    occupied = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def hold_admission_test_writer_callback():
        occupied.set()
        release.wait(timeout=LEDGER_ADMISSION_HOLD_LIMIT_S)
        finished.set()

    holder = threading.Thread(
        target=ledger_writer.run_ledger_write,
        args=(hold_admission_test_writer_callback, ledger_path),
        daemon=True,
    )
    assert ledger_writer.config is config
    assert ledger_read_implementation.config is config
    try:
        with patch.object(config, "LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S",
                          LEDGER_ADMISSION_HOLDER_BUDGET_S):
            holder.start()
            assert occupied.wait(timeout=LEDGER_ADMISSION_HANG_LIMIT_S), "writer did not enter callback"
        yield lambda: holder.is_alive() and not finished.is_set()
    finally:
        active_exception = sys.exc_info()[1]
        release.set()
        if holder.ident is not None:
            holder.join(timeout=LEDGER_ADMISSION_HANG_LIMIT_S)
        if holder.is_alive():
            if active_exception is not None:
                active_exception.add_note("ledger writer did not stop during cleanup")
            else:
                raise AssertionError("ledger writer did not stop during cleanup")


def test_committed_total_snapshot_returns_before_writer_release():
    current = ledger.SpendLedger()
    committed_total = current.running_llm_total_dec(deadline_s=LEDGER_ADMISSION_HANG_LIMIT_S)
    with occupy_ledger_writer_for_admission_test(current.db_path) as writer_holding:
        assert current.running_llm_total_dec(deadline_s=LEDGER_ADMISSION_HANG_LIMIT_S) == committed_total
        assert writer_holding(), "snapshot must return before writer release"


def test_budget_first_touch_avoids_occupied_writer_admission():
    ledger.SpendLedger()
    budget._reset_ledger()
    with occupy_ledger_writer_for_admission_test() as writer_holding:
        for setup_accessor in (
                lambda: budget.spent_all_time(deadline_s=LEDGER_ADMISSION_HANG_LIMIT_S),
                lambda: budget.spent_since(None, deadline_s=LEDGER_ADMISSION_HANG_LIMIT_S),
                lambda: budget.spent_by_job(WRITER_REPRO_JOB, deadline_s=LEDGER_ADMISSION_HANG_LIMIT_S)):
            assert setup_accessor() == 0
            assert writer_holding(), "budget read must return before writer release"
        assert getattr(budget._LEDGER_TL, "led", None) is None


def test_request_scope_schema_admission_is_inside_deadline():
    ledger.SpendLedger()
    budget._reset_ledger()
    admission_entered = threading.Event()
    original_admission = ledger_writer.admit_live_ledger_writer

    def observe_schema_writer_admission(*args, **kwargs):
        admission_entered.set()
        return original_admission(*args, **kwargs)

    with occupy_ledger_writer_for_admission_test() as writer_holding:
        with patch.object(ledger_writer, "admit_live_ledger_writer", observe_schema_writer_admission):
            deadline_s = LEDGER_ADMISSION_INITIAL_REFUSAL_S
            # Expiry before admission proves nothing; grow the deadline until it
            # expires inside writer admission. Connection setup reports TimeoutError.
            while deadline_s < config.LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S:
                admission_entered.clear()
                try:
                    with ledger_read.ledger_request_scope(deadline_s=deadline_s):
                        with config.ledger_op(WRITER_SETUP_REPRO_POOL_KEY, lambda connection: None):
                            raise AssertionError("schema admission must expire before yielding")
                except (ledger_read.LedgerQueryDeadline, TimeoutError) as refusal:
                    assert writer_holding(), "setup deadline must precede writer release"
                    if admission_entered.is_set():
                        assert isinstance(refusal, ledger_read.LedgerQueryDeadline), repr(refusal)
                        assert refusal.budget == deadline_s, f"{refusal.budget=}, {deadline_s=}"
                        break
                else:
                    raise AssertionError("setup admission must refuse the expired read")
                deadline_s *= LEDGER_ADMISSION_REFUSAL_GROWTH
            else:
                raise AssertionError("schema setup never reached writer admission before the deadline")


if __name__ == "__main__":
    sys.exit(run_pytest_style(globals()))
