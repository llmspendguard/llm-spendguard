"""Offline concurrent governance faults; exact source mutations must turn each guard red."""
import concurrent.futures
import contextlib
import inspect
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

import pytest

# This script also runs as a subprocess child (sys.path[0] is tests/chaos); the
# runner-budget calibration helper lives one level up in tests/.
_GOVERNANCE_CHAOS_TESTS_DIRECTORY = str(pathlib.Path(__file__).resolve().parents[1])
if _GOVERNANCE_CHAOS_TESTS_DIRECTORY not in sys.path:
    sys.path.insert(0, _GOVERNANCE_CHAOS_TESTS_DIRECTORY)

from _runner_budget_calibration import runner_budget_scale_from_environment_or_measurement  # noqa: E402

from spendguard import adapters, dispatch, xp_rate_window  # noqa: E402
from spendguard.generate.execution import execution_accessors  # noqa: E402
from spendguard.store.money_ledger import ledger_writer  # noqa: E402
from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline  # noqa: E402

GOVERNANCE_CHAOS_WORKERS = 4
GOVERNANCE_CHAOS_CALLERS = 12
GOVERNANCE_CHAOS_RUNNER_SCALE = runner_budget_scale_from_environment_or_measurement()
GOVERNANCE_CHAOS_RPM = 60
GOVERNANCE_CHAOS_VENDOR = "governance-chaos"
GOVERNANCE_CHAOS_MODEL = "governance-chaos-model"
GOVERNANCE_CHAOS_REASON = "broken governance store: " + "full failure detail; " * 12 + "tail evidence"
GOVERNANCE_CHAOS_MUTATIONS = ("intact", "dispatch_admit_open", "sqlite_reserve_open")
GOVERNANCE_CHAOS_CHILD_FLAG = "SPENDGUARD_GOVERNANCE_CHAOS_CHILD"
# Reference-machine child budget; the subprocess timeout must scale with the calibrated
# runner speed or a slow runner trips this fixed limit instead of the assertion.
GOVERNANCE_CHAOS_PROCESS_BUDGET_S = 60 * GOVERNANCE_CHAOS_RUNNER_SCALE
# No scenario here measures how long the store may take. The runner's kill limit is the
# only wall-clock bound: where the store must be reached, the admission deadline and the
# ledger's own budgets are that same limit, so scheduling delay cannot pick the outcome.
# Where a budget must run out, the writer is held on an event until every caller refused.
GOVERNANCE_CHAOS_DEADLINE_S = GOVERNANCE_CHAOS_PROCESS_BUDGET_S
GOVERNANCE_CHAOS_EXPIRING_STARTUP_BUDGET_S = 0.01
GOVERNANCE_CHAOS_STARTUP_REASON = "LedgerStartupDeadline: Ledger writer or schema startup exceeded its budget"
GOVERNANCE_CHAOS_WRITER_COLD_START_SCENARIO = "writer_cold_start"
GOVERNANCE_CHAOS_WRITER_STARTUP_EXPIRY_SCENARIO = "writer_startup_expiry"


def install_governance_admit_mutation(mutation):
    """Replace only the fixed production arm, preserving the rest of each complete function."""
    if mutation == "dispatch_admit_open":
        target = dispatch.admit
        closed = ('return _Admission(False, False, False, vendor, model, False,\n'
                  '                          error=f"dispatch.admit: governor unavailable for {vendor}/{model} "\n'
                  '                                f"({type(_ge).__name__}: {_ge})",\n'
                  '                          refusal_kind=_execution_accessors.GOVERNOR_UNAVAILABLE)')
        opened = "return _Admission(True, False, False, vendor, model, False)"
    elif mutation == "sqlite_reserve_open":
        target = xp_rate_window.reserve
        closed = ('raise RateWindowStoreFailure(f"xp_rate_window.reserve: \'{key}\' shared rate store failed "\n'
                  '                                         f"({type(error).__name__}: {error})") from error')
        opened = "return clock() - t0"
    else:
        assert mutation == "intact", mutation
        return
    source = inspect.getsource(target)
    assert source.count(closed) == 1, "production mutation target drifted"
    exec(compile(source.replace(closed, opened), inspect.getsourcefile(target), "exec"), target.__globals__)


def admit_and_finish_governance_caller(_caller_index):
    """Finish a wrongly admitted call at once, so no other caller waits out its deadline for the slot."""
    admission = dispatch.admit(
        GOVERNANCE_CHAOS_VENDOR, GOVERNANCE_CHAOS_MODEL, GOVERNANCE_CHAOS_DEADLINE_S, shed=False)
    if admission.ok:
        admission.release()
    return admission


@contextlib.contextmanager
def governance_chaos_ledger_budgets(startup_budget_s):
    """Give writer start-up its scenario's budget; keep other ledger work inside the kill limit."""
    with patch.object(xp_rate_window.config, "LEDGER_STARTUP_BUDGET_S", startup_budget_s), \
            patch.object(xp_rate_window.config, "LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S",
                         GOVERNANCE_CHAOS_PROCESS_BUDGET_S):
        yield


def exercise_governance_fault_contract(mutation):
    install_governance_admit_mutation(mutation)
    # Scope fake lane readiness to this wave: no real CLI discovery, no metered transport, no API keys.
    with patch.object(adapters, "_lane_for", return_value=None), \
            patch.object(dispatch, "_off", return_value=False), \
            patch.object(xp_rate_window, "_xp_rate_off", return_value=False), \
            governance_chaos_ledger_budgets(GOVERNANCE_CHAOS_PROCESS_BUDGET_S):
        if mutation != "sqlite_reserve_open":
            with patch.object(dispatch.Governor, "_global_sem", side_effect=OSError(GOVERNANCE_CHAOS_REASON)):
                with concurrent.futures.ThreadPoolExecutor(max_workers=GOVERNANCE_CHAOS_WORKERS) as pool:
                    admissions = list(pool.map(lambda _: dispatch.admit(
                        GOVERNANCE_CHAOS_VENDOR, GOVERNANCE_CHAOS_MODEL, GOVERNANCE_CHAOS_DEADLINE_S),
                        range(GOVERNANCE_CHAOS_CALLERS)))
            for admission in admissions:
                assert not admission.ok, "dispatcher infrastructure failure admitted ungoverned work"
                assert not admission.held and not admission.shed
                assert "dispatch.admit" in admission.error and GOVERNANCE_CHAOS_REASON in admission.error

        # The real Governor path must turn the broken shared store into a refused admission and release slots.
        governor = dispatch.Governor()
        with patch.object(dispatch, "_GOV", governor), \
                patch.object(dispatch, "_catalog_rate", return_value=(GOVERNANCE_CHAOS_RPM, 0)), \
                patch.object(dispatch, "_learned_conn", return_value=0), \
                patch.object(dispatch._LearnedLimits, "for_vendor", return_value={}), \
                patch.object(xp_rate_window.config, "ledger_op", side_effect=sqlite3.DatabaseError(
                    GOVERNANCE_CHAOS_REASON)):
            with concurrent.futures.ThreadPoolExecutor(max_workers=GOVERNANCE_CHAOS_WORKERS) as pool:
                admissions = list(pool.map(admit_and_finish_governance_caller,
                                           range(GOVERNANCE_CHAOS_CALLERS)))
        for admission in admissions:
            assert not admission.ok, "rate-window SQLite failure admitted ungoverned work"
            assert not admission.held and not admission.shed
            assert "xp_rate_window.reserve" in admission.error and GOVERNANCE_CHAOS_REASON in admission.error, \
                f"refusal lost the store-failure reason: {admission.error!r}"
        assert all(bucket.in_flight == 0 for bucket in governor._buckets.values()), "refusal leaked slots"
    print("GREEN governance fault contract: concurrent infrastructure refusal with complete reasons")


def refuse_on_broken_governance_store():
    """Admit every caller through a fresh Governor whose shared store always fails."""
    with patch.object(adapters, "_lane_for", return_value=None), \
            patch.object(dispatch, "_off", return_value=False), \
            patch.object(xp_rate_window, "_xp_rate_off", return_value=False), \
            patch.object(dispatch, "_GOV", dispatch.Governor()), \
            patch.object(dispatch, "_catalog_rate", return_value=(GOVERNANCE_CHAOS_RPM, 0)), \
            patch.object(dispatch, "_learned_conn", return_value=0), \
            patch.object(dispatch._LearnedLimits, "for_vendor", return_value={}), \
            patch.object(xp_rate_window.config, "ledger_op",
                         side_effect=sqlite3.DatabaseError(GOVERNANCE_CHAOS_REASON)):
        with concurrent.futures.ThreadPoolExecutor(max_workers=GOVERNANCE_CHAOS_WORKERS) as pool:
            return list(pool.map(admit_and_finish_governance_caller, range(GOVERNANCE_CHAOS_CALLERS)))


def require_governance_refusals_name(admissions, reason):
    for admission in admissions:
        assert not admission.ok, "unready or broken rate store admitted ungoverned work"
        assert not admission.held and not admission.shed
        assert ("xp_rate_window.reserve" in admission.error and reason in admission.error), \
            f"refusal lost the store-failure reason: {admission.error!r}"
        assert admission.refusal_kind == execution_accessors.GOVERNOR_UNAVAILABLE, admission.refusal_kind


def exercise_governance_writer_cold_start_contract():
    """Order the slow-runner cold start by event: the writer opens only after every worker is waiting on it.

    Each worker's deadline is already running when its reservation reaches the writer, so the
    start-up spans the whole first wave. The refusals must still report the broken store.
    """
    real_open_ledger_connection = xp_rate_window.config.open_ledger_connection
    real_run_ledger_write = ledger_writer.run_ledger_write
    workers_waiting = threading.Semaphore(0)
    cold_starts = []

    def announce_reservation_to_cold_writer(*args, **kwargs):
        workers_waiting.release()
        return real_run_ledger_write(*args, **kwargs)

    def open_after_every_worker_waits(*args, **kwargs):
        if not cold_starts:
            for _ in range(GOVERNANCE_CHAOS_WORKERS):
                assert workers_waiting.acquire(timeout=GOVERNANCE_CHAOS_PROCESS_BUDGET_S)
            cold_starts.append(True)
        return real_open_ledger_connection(*args, **kwargs)

    with governance_chaos_ledger_budgets(GOVERNANCE_CHAOS_PROCESS_BUDGET_S), \
            patch.object(ledger_writer, "run_ledger_write", announce_reservation_to_cold_writer), \
            patch.object(xp_rate_window.config, "open_ledger_connection", open_after_every_worker_waits):
        admissions = refuse_on_broken_governance_store()
    assert cold_starts, "the scenario never held a cold writer"
    require_governance_refusals_name(admissions, GOVERNANCE_CHAOS_REASON)
    print("GREEN governance cold start: a slow writer start cannot hide the store-failure reason")


def exercise_governance_writer_startup_expiry_contract():
    """A writer that runs out of start-up budget is named, while the reservation still has time left."""
    every_caller_refused = threading.Event()
    with governance_chaos_ledger_budgets(GOVERNANCE_CHAOS_EXPIRING_STARTUP_BUDGET_S), \
            patch.object(ledger_writer, "_ledger_writer_startup_test_hook", every_caller_refused.wait):
        try:
            caller_noticed = refuse_on_broken_governance_store()
        finally:
            every_caller_refused.set()
            ledger_writer.close_ledger_writers()
    require_governance_refusals_name(caller_noticed, GOVERNANCE_CHAOS_STARTUP_REASON)

    # The writer thread can also notice first: its own start-up clock ends the open.
    def expire_writer_open(*args, **kwargs):
        raise LedgerQueryDeadline(xp_rate_window.config.LEDGER_STARTUP_BUDGET_S)

    with patch.object(xp_rate_window.config, "open_ledger_connection", expire_writer_open):
        writer_noticed = refuse_on_broken_governance_store()
    require_governance_refusals_name(writer_noticed, GOVERNANCE_CHAOS_STARTUP_REASON)
    print("GREEN governance startup expiry: both sides name the writer start-up, not the reservation")


def run_governance_writer_scenario(scenario):
    with tempfile.TemporaryDirectory() as scenario_home:
        env = dict(os.environ, SPENDGUARD_HOME=scenario_home, SPENDGUARD_TEST_ISOLATED="1",
                   SPENDGUARD_CHAOS_MUTATION=scenario)
        env[GOVERNANCE_CHAOS_CHILD_FLAG] = "1"
        proc = subprocess.run([sys.executable, str(pathlib.Path(__file__).resolve())], env=env,
                              text=True, capture_output=True, timeout=GOVERNANCE_CHAOS_PROCESS_BUDGET_S)
    state = "GREEN" if proc.returncode == 0 else "RED"
    print(f"{scenario:26} {state}", flush=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.chaos
def test_governance_store_reason_survives_writer_cold_start():
    """A ledger-writer cold start that spans the first wave must not hide the store failure."""
    run_governance_writer_scenario(GOVERNANCE_CHAOS_WRITER_COLD_START_SCENARIO)


@pytest.mark.chaos
def test_governance_writer_startup_expiry_is_not_a_reservation_deadline():
    """An exhausted start-up budget refuses with that reason, not as an exhausted reservation."""
    run_governance_writer_scenario(GOVERNANCE_CHAOS_WRITER_STARTUP_EXPIRY_SCENARIO)


@pytest.mark.chaos
def test_governance_fail_closed_mutation_matrix():
    for mutation in GOVERNANCE_CHAOS_MUTATIONS:
        with tempfile.TemporaryDirectory() as scenario_home:
            env = dict(os.environ, SPENDGUARD_HOME=scenario_home, SPENDGUARD_TEST_ISOLATED="1",
                       SPENDGUARD_CHAOS_MUTATION=mutation)
            env[GOVERNANCE_CHAOS_CHILD_FLAG] = "1"
            proc = subprocess.run([sys.executable, str(pathlib.Path(__file__).resolve())], env=env,
                                  text=True, capture_output=True, timeout=GOVERNANCE_CHAOS_PROCESS_BUDGET_S)
        state = "GREEN" if proc.returncode == 0 else "RED"
        print(f"{mutation:26} {state}", flush=True)
        if mutation == "intact":
            assert proc.returncode == 0, proc.stdout + proc.stderr
        else:
            assertion = ("dispatcher infrastructure failure admitted ungoverned work"
                         if mutation == "dispatch_admit_open"
                         else "rate-window SQLite failure admitted ungoverned work")
            assert proc.returncode != 0 and assertion in proc.stderr, proc.stdout + proc.stderr


if __name__ == "__main__":
    if os.environ.get(GOVERNANCE_CHAOS_CHILD_FLAG):
        scenario = os.environ["SPENDGUARD_CHAOS_MUTATION"]
        if scenario == GOVERNANCE_CHAOS_WRITER_COLD_START_SCENARIO:
            exercise_governance_writer_cold_start_contract()
        elif scenario == GOVERNANCE_CHAOS_WRITER_STARTUP_EXPIRY_SCENARIO:
            exercise_governance_writer_startup_expiry_contract()
        else:
            exercise_governance_fault_contract(scenario)
    else:
        test_governance_fail_closed_mutation_matrix()
        test_governance_store_reason_survives_writer_cold_start()
        test_governance_writer_startup_expiry_is_not_a_reservation_deadline()
