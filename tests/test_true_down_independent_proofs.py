"""Independent behavioural proofs for true-down recovery and failure handling."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-independent-restore-")

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard import budget, config
from spendguard.ledger_writer import run_ledger_write
from spendguard.manage.admission import budget_true_down

PROOF_DAY = "2026-01-01"
PROOF_PROVIDER = "independent-proof-provider"
PROOF_MODEL = "independent-proof-model"
PROOF_PROJECT = "independent-proof-project"
RESTORE_DIRECTORY = "true-down-restore-points"


def seed_independent_true_down():
    budget_true_down.record_true_down(PROOF_DAY, PROOF_PROVIDER, PROOF_MODEL, 1, PROOF_PROJECT)
    return independent_true_down_rows()


def independent_true_down_rows():
    return run_ledger_write(lambda: budget._ledger()._conn.execute(
        "SELECT * FROM spend_events ORDER BY id").fetchall())


def test_clear_true_down_writes_restore_point_without_another_full_copy():
    seed_independent_true_down()
    budget.snapshot(reason="preexisting-independent-proof")
    snapshots = set((config.HOME / "snapshots").glob("*.db"))
    budget_true_down.clear_true_down()
    assert set((config.HOME / "snapshots").glob("*.db")) == snapshots
    assert len(list((config.HOME / RESTORE_DIRECTORY).glob("*.json.gz"))) == 1


def test_true_down_restore_recovers_exact_prior_rows():
    before = seed_independent_true_down()
    budget_true_down.clear_true_down()
    points = list((config.HOME / RESTORE_DIRECTORY).glob("*.json.gz"))
    assert len(points) == 1, "clear must create a row restore point"
    assert not independent_true_down_rows()
    budget_true_down.restore_true_down_point(str(points[0]))
    assert independent_true_down_rows() == before
    assert budget._ledger().verify_audit_chain()[0]


def test_true_down_refuses_unwritable_restore_directory():
    before = seed_independent_true_down()
    original_mkdir = Path.mkdir

    def refuse_restore_directory(path, *args, **kwargs):
        if path.name == RESTORE_DIRECTORY:
            raise OSError("restore storage unavailable")
        return original_mkdir(path, *args, **kwargs)

    with patch.object(Path, "mkdir", refuse_restore_directory):
        try:
            budget_true_down.clear_true_down()
        except OSError:
            pass
        else:
            raise AssertionError("clear accepted an unwritable restore directory")
    assert independent_true_down_rows() == before


def test_true_down_rolls_back_when_point_finalization_crashes():
    before = seed_independent_true_down()
    original_replace = os.replace
    publications = []

    def crash_on_final_publication(source, target):
        if Path(target).parent.name == RESTORE_DIRECTORY:
            publications.append(target)
            if len(publications) == 2:
                raise OSError("simulated crash before point finalization")
        return original_replace(source, target)

    with patch.object(os, "replace", crash_on_final_publication):
        try:
            budget_true_down.clear_true_down()
        except OSError:
            pass
        else:
            raise AssertionError("clear committed after point finalization failure")
    assert len(publications) == 2
    assert independent_true_down_rows() == before
    try:
        budget_true_down.restore_true_down_point(str(publications[0]))
    except ValueError:
        pass
    else:
        raise AssertionError("unfinished point was accepted for restore")
    assert independent_true_down_rows() == before
    assert budget._ledger().verify_audit_chain()[0]


if __name__ == "__main__":
    if len(sys.argv) > 1:
        if sys.argv[1] == test_clear_true_down_writes_restore_point_without_another_full_copy.__name__:
            test_clear_true_down_writes_restore_point_without_another_full_copy()
        elif sys.argv[1] == test_true_down_restore_recovers_exact_prior_rows.__name__:
            test_true_down_restore_recovers_exact_prior_rows()
        elif sys.argv[1] == test_true_down_refuses_unwritable_restore_directory.__name__:
            test_true_down_refuses_unwritable_restore_directory()
        elif sys.argv[1] == test_true_down_rolls_back_when_point_finalization_crashes.__name__:
            test_true_down_rolls_back_when_point_finalization_crashes()
        else:
            raise ValueError(f"unknown proof: {sys.argv[1]}")
        print(f"PASS {sys.argv[1]}")
    else:
        for proof in (test_clear_true_down_writes_restore_point_without_another_full_copy,
                      test_true_down_restore_recovers_exact_prior_rows,
                      test_true_down_refuses_unwritable_restore_directory,
                      test_true_down_rolls_back_when_point_finalization_crashes):
            with tempfile.TemporaryDirectory(prefix="sg-restore-proof-") as scratch:
                environment = dict(os.environ, HOME=scratch, SPENDGUARD_HOME=scratch,
                                   PYTHONUSERBASE=scratch)
                subprocess.run([sys.executable, __file__, proof.__name__], env=environment, check=True)

