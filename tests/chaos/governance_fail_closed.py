"""Offline concurrent governance faults; exact source mutations must turn each guard red."""
import concurrent.futures
import inspect
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

import pytest

# This script also runs as a subprocess child (sys.path[0] is tests/chaos); the
# runner-budget calibration helper lives one level up in tests/.
_GOVERNANCE_CHAOS_TESTS_DIRECTORY = str(pathlib.Path(__file__).resolve().parents[1])
if _GOVERNANCE_CHAOS_TESTS_DIRECTORY not in sys.path:
    sys.path.insert(0, _GOVERNANCE_CHAOS_TESTS_DIRECTORY)

from _runner_budget_calibration import runner_budget_scale_from_environment_or_measurement  # noqa: E402

from spendguard import adapters, dispatch, xp_rate_window  # noqa: E402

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
# The admission deadline is not what this scenario measures: the store fails immediately,
# so a long deadline costs no time. Size it from the child budget and the scenario shape
# (two phases, CALLERS admissions WORKERS-wide per phase) so that even if every caller
# waited its whole deadline, the child still finishes inside its process budget.
GOVERNANCE_CHAOS_PHASES = 2  # dispatcher-infrastructure wave, then the real-Governor broken-store wave
GOVERNANCE_CHAOS_WAVES_PER_PHASE = -(-GOVERNANCE_CHAOS_CALLERS // GOVERNANCE_CHAOS_WORKERS)
GOVERNANCE_CHAOS_SAFETY_FACTOR = 2  # headroom for interpreter startup, thread spawn, lease waits
GOVERNANCE_CHAOS_DEADLINE_S = (GOVERNANCE_CHAOS_PROCESS_BUDGET_S
                               / (GOVERNANCE_CHAOS_PHASES
                                  * GOVERNANCE_CHAOS_WAVES_PER_PHASE
                                  * GOVERNANCE_CHAOS_SAFETY_FACTOR))
# The slow runner's ledger-writer cold start (thread spawn + sqlite connect + lease),
# made deterministic and scaled like the deadline; the new case below proves a cold
# start of this size can no longer exhaust the deadline before the store is reached.
GOVERNANCE_CHAOS_WRITER_COLD_START_DELAY_S = 2 * GOVERNANCE_CHAOS_RUNNER_SCALE
GOVERNANCE_CHAOS_WRITER_COLD_START_SCENARIO = "writer_cold_start"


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


def exercise_governance_fault_contract(mutation):
    install_governance_admit_mutation(mutation)
    # Scope fake lane readiness to this wave: no real CLI discovery, no metered transport, no API keys.
    with patch.object(adapters, "_lane_for", return_value=None), \
            patch.object(dispatch, "_off", return_value=False), \
            patch.object(xp_rate_window, "_xp_rate_off", return_value=False):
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
                admissions = list(pool.map(lambda _: dispatch.admit(
                    GOVERNANCE_CHAOS_VENDOR, GOVERNANCE_CHAOS_MODEL, GOVERNANCE_CHAOS_DEADLINE_S,
                    shed=False), range(GOVERNANCE_CHAOS_CALLERS)))
        for admission in admissions:
            assert not admission.ok, "rate-window SQLite failure admitted ungoverned work"
            assert not admission.held and not admission.shed
            assert "xp_rate_window.reserve" in admission.error and GOVERNANCE_CHAOS_REASON in admission.error, \
                f"refusal lost the store-failure reason: {admission.error!r}"
        assert all(bucket.in_flight == 0 for bucket in governor._buckets.values()), "refusal leaked slots"
    print("GREEN governance fault contract: concurrent infrastructure refusal with complete reasons")


def exercise_governance_store_deadline_contract():
    """Force the slow-runner ordering: the ledger-writer cold start outlasts a 1s-scale deadline.

    Wraps config.open_ledger_connection — used once by the ledger-writer thread at
    startup — with a bounded delay, so the first admissions sit in the writer queue
    while their deadline runs. With the derived GOVERNANCE_CHAOS_DEADLINE_S the delay
    fits inside the deadline and every refusal reaches the broken store; with the old
    1s-scale constant the deadline fires first and the refusal reads "shared rate
    reservation deadline exhausted" with no store reason.
    """
    real_open_ledger_connection = xp_rate_window.config.open_ledger_connection

    def delayed_open_ledger_connection(*args, **kwargs):
        # The slow runner's ledger-writer cold start, made deterministic.
        time.sleep(GOVERNANCE_CHAOS_WRITER_COLD_START_DELAY_S)
        return real_open_ledger_connection(*args, **kwargs)

    governor = dispatch.Governor()
    with patch.object(adapters, "_lane_for", return_value=None), \
            patch.object(dispatch, "_off", return_value=False), \
            patch.object(xp_rate_window, "_xp_rate_off", return_value=False), \
            patch.object(dispatch, "_GOV", governor), \
            patch.object(dispatch, "_catalog_rate", return_value=(GOVERNANCE_CHAOS_RPM, 0)), \
            patch.object(dispatch, "_learned_conn", return_value=0), \
            patch.object(dispatch._LearnedLimits, "for_vendor", return_value={}), \
            patch.object(xp_rate_window.config, "ledger_op",
                         side_effect=sqlite3.DatabaseError(GOVERNANCE_CHAOS_REASON)), \
            patch.object(xp_rate_window.config, "open_ledger_connection",
                         delayed_open_ledger_connection):
        with concurrent.futures.ThreadPoolExecutor(max_workers=GOVERNANCE_CHAOS_WORKERS) as pool:
            admissions = list(pool.map(lambda _: dispatch.admit(
                GOVERNANCE_CHAOS_VENDOR, GOVERNANCE_CHAOS_MODEL, GOVERNANCE_CHAOS_DEADLINE_S, shed=False),
                range(GOVERNANCE_CHAOS_CALLERS)))
    print(f"deadline_s={GOVERNANCE_CHAOS_DEADLINE_S} "
          f"writer-startup delay={GOVERNANCE_CHAOS_WRITER_COLD_START_DELAY_S}s")
    for index, admission in enumerate(admissions):
        print(f"  [{index}] ok={admission.ok} error={admission.error!r}")
    for admission in admissions:
        assert not admission.ok, "rate-window SQLite failure admitted ungoverned work"
        assert ("xp_rate_window.reserve" in admission.error
                and GOVERNANCE_CHAOS_REASON in admission.error), \
            f"refusal lost the store-failure reason: {admission.error!r}"
    print("GREEN governance store deadline: writer cold start cannot hide the store-failure reason")


@pytest.mark.chaos
def test_governance_store_deadline_outlives_writer_cold_start():
    """A ledger-writer cold start inside the admission deadline must not hide the store failure."""
    with tempfile.TemporaryDirectory() as scenario_home:
        env = dict(os.environ, SPENDGUARD_HOME=scenario_home, SPENDGUARD_TEST_ISOLATED="1",
                   SPENDGUARD_CHAOS_MUTATION=GOVERNANCE_CHAOS_WRITER_COLD_START_SCENARIO)
        env[GOVERNANCE_CHAOS_CHILD_FLAG] = "1"
        proc = subprocess.run([sys.executable, str(pathlib.Path(__file__).resolve())], env=env,
                              text=True, capture_output=True, timeout=GOVERNANCE_CHAOS_PROCESS_BUDGET_S)
    state = "GREEN" if proc.returncode == 0 else "RED"
    print(f"{GOVERNANCE_CHAOS_WRITER_COLD_START_SCENARIO:26} {state}", flush=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr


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
            exercise_governance_store_deadline_contract()
        else:
            exercise_governance_fault_contract(scenario)
    else:
        test_governance_fail_closed_mutation_matrix()
        test_governance_store_deadline_outlives_writer_cold_start()
