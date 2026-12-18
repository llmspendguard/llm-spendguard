"""Bounded snapshots bypass legacy pool saturation; direct leases remain bounded."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)
import sys
import threading
import time
from unittest.mock import patch

from _pytest_fixture_bridge import run_pytest_style
from _runner_budget_calibration import measure_isolated_runner_budget_scale

_, runner_budget_scale = measure_isolated_runner_budget_scale()


from spendguard import config, ledger, ledger_read
from spendguard.store.configuration import ledger_connection

import pytest

ADMISSION_REPRO_CAP = 1
ADMISSION_REPRO_DEADLINE_S = 0.01
ADMISSION_REPRO_HOLD_MULTIPLIER = 9000
ADMISSION_REPRO_SCHEDULING_MULTIPLIER = 1500


def test_ambient_scope_bounded_reads_bypass_saturated_legacy_pool():
    current = ledger.SpendLedger()
    for accessor in (lambda: current.get(__name__), lambda: current.history(__name__),
                     current.verify_audit_chain):
        assert_bounded_read_ignores_saturated_legacy_pool(current, accessor)


def test_ambient_scope_refuses_direct_read_pool_admission():
    current = ledger.SpendLedger()

    def borrow_ambient_direct_pool():
        with config.managed_ledger_read_connection(current.db_path):
            pass

    assert_ambient_pool_refusal(current, borrow_ambient_direct_pool)


def assert_ambient_pool_refusal(current, accessor):
    occupied = threading.Event()
    release = threading.Event()
    hold_s = ADMISSION_REPRO_DEADLINE_S * ADMISSION_REPRO_HOLD_MULTIPLIER

    def occupy_ambient_deadline_pool():
        with config.managed_ledger_read_connection(current.db_path):
            occupied.set()
            release.wait(timeout=hold_s)

    with patch.object(ledger_connection, "ledger_read_pool_settings", return_value=(ADMISSION_REPRO_CAP, hold_s)):
        holder = threading.Thread(target=occupy_ambient_deadline_pool)
        holder.start()
        try:
            assert occupied.wait(timeout=config.LEDGER_WRITE_TIMEOUT_S)
            started = time.monotonic()
            with pytest.raises(ledger_read.LedgerQueryDeadline):
                with ledger_read.ledger_request_scope(deadline_s=ADMISSION_REPRO_DEADLINE_S):
                    accessor()
            assert time.monotonic() - started < (
                ADMISSION_REPRO_DEADLINE_S * ADMISSION_REPRO_SCHEDULING_MULTIPLIER) * runner_budget_scale
            assert holder.is_alive(), "scope expiry must precede holder release"
        finally:
            release.set()
            holder.join(timeout=config.LEDGER_WRITE_TIMEOUT_S)
        assert not holder.is_alive()


def assert_bounded_read_ignores_saturated_legacy_pool(current, accessor):
    occupied = threading.Event()
    release = threading.Event()
    hold_s = ADMISSION_REPRO_DEADLINE_S * ADMISSION_REPRO_HOLD_MULTIPLIER

    def occupy_independent_read_legacy_pool():
        with config.managed_ledger_read_connection(current.db_path):
            occupied.set()
            release.wait(timeout=hold_s)

    with patch.object(ledger_connection, "ledger_read_pool_settings", return_value=(ADMISSION_REPRO_CAP, hold_s)):
        holder = threading.Thread(target=occupy_independent_read_legacy_pool)
        holder.start()
        try:
            assert occupied.wait(timeout=config.LEDGER_WRITE_TIMEOUT_S)
            with ledger_read.ledger_request_scope(
                    deadline_s=ledger_read.DEFAULT_LEDGER_READ_TIME_BUDGET_S):
                accessor()
            assert holder.is_alive(), "bounded snapshot must complete before legacy lease release"
        finally:
            release.set()
            holder.join(timeout=config.LEDGER_WRITE_TIMEOUT_S)
        assert not holder.is_alive()


def test_aggregate_bounded_read_bypasses_saturated_legacy_pool():
    current = ledger.SpendLedger()
    hold_s = ADMISSION_REPRO_DEADLINE_S * ADMISSION_REPRO_HOLD_MULTIPLIER
    for accessor in (current.spent_dec, current.running_llm_total_dec):
        occupied = threading.Event()
        release = threading.Event()

        def occupy_aggregate_deadline_pool(occupied=occupied, release=release):
            with config.managed_ledger_read_connection(current.db_path):
                occupied.set()
                release.wait(timeout=hold_s)

        with patch.object(ledger_connection, "ledger_read_pool_settings", return_value=(ADMISSION_REPRO_CAP, hold_s)):
            holder = threading.Thread(target=occupy_aggregate_deadline_pool)
            holder.start()
            try:
                assert occupied.wait(timeout=config.LEDGER_WRITE_TIMEOUT_S)
                accessor(deadline_s=ledger_read.DEFAULT_LEDGER_READ_TIME_BUDGET_S)
                assert holder.is_alive(), "bounded snapshot must precede legacy lease release"
            finally:
                release.set()
                holder.join(timeout=config.LEDGER_WRITE_TIMEOUT_S)
            assert not holder.is_alive()


if __name__ == "__main__":
    sys.exit(run_pytest_style(globals()))
