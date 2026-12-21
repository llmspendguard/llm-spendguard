"""Separate chaos tier, collected by the default CI pytest gate as well as -m chaos."""
import pathlib
import runpy
import subprocess

import pytest


@pytest.mark.chaos
def test_lane_ladder_mutation_contract():
    harness = runpy.run_path(str(pathlib.Path(__file__).with_name("mutation_proof.py")))
    harness["lane_mutation_matrix"]()


@pytest.mark.chaos
def test_work_integrity_mutation_contracts():
    harness = runpy.run_path(str(pathlib.Path(__file__).with_name("mutation_proof.py")))
    harness["work_mutation_matrix"]()


@pytest.mark.chaos
def test_retention_durability_mutation_contract():
    harness = runpy.run_path(str(pathlib.Path(__file__).with_name("mutation_proof.py")))
    harness["retention_durability_mutation_matrix"]()


@pytest.mark.chaos
def test_chaos_mutation_contracts_share_interpreter_safely():
    """Exercise the leaking order explicitly, independent of pytest scheduling."""
    test_lane_ladder_mutation_contract()
    test_work_integrity_mutation_contracts()


def test_chaos_mutation_crashes_are_not_proof():
    harness = runpy.run_path(str(pathlib.Path(__file__).with_name("mutation_proof.py")))
    check = harness["assert_chaos_mutation_proved"]
    for exception in ("TypeError", "AttributeError", "NameError"):
        crashed = subprocess.CompletedProcess([], 1, "", f"{exception}: broken mutant\n")
        with pytest.raises(AssertionError, match="mutation not proved"):
            check(crashed, "rebuy_expired_hold", "never_lose_work_faults")
    caught = subprocess.CompletedProcess([], 1, "", "AssertionError: expired hold re-bought by later drain\n")
    check(caught, "rebuy_expired_hold", "never_lose_work_faults")


def test_disable_retry_accepts_only_expected_failure_signals():
    harness = runpy.run_path(str(pathlib.Path(__file__).with_name("mutation_proof.py")))
    check = harness["assert_chaos_mutation_proved"]
    refusal = "spendguard.manage.token_operations.lane_recovery.LaneRecoveryViolation"
    for exception in ("AssertionError", refusal):
        check(subprocess.CompletedProcess([], 1, "", f"{exception}: retry disabled\n"),
              "disable_retry", "lane")
    for exception in ("TypeError", "RuntimeError", refusal + "Unexpected"):
        with pytest.raises(AssertionError, match="mutation not proved"):
            check(subprocess.CompletedProcess([], 1, "", f"{exception}: unrelated crash\n"),
                  "disable_retry", "lane")


if __name__ == "__main__":
    test_lane_ladder_mutation_contract()
    test_work_integrity_mutation_contracts()
    test_retention_durability_mutation_contract()
    test_chaos_mutation_contracts_share_interpreter_safely()
    test_chaos_mutation_crashes_are_not_proof()
    test_disable_retry_accepts_only_expected_failure_signals()
