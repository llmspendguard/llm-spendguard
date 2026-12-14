"""Deadline tests must ignore a pre-isolated process's unrelated ledger home."""
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-deadline-owned-home-isolation-")

from spendguard import config

DEADLINE_ISOLATION_TEST_FILES = (
    "test_gap_snapshot_writer_deadline.py",
    "test_leak_refresh_read_deadline.py",
)
DEADLINE_ISOLATION_BOOTSTRAP = (
    "import runpy, sys; path = sys.argv.pop(1); "
    "sys.argv[0] = path; runpy.run_path(path, run_name='__main__')"
)
DEADLINE_ISOLATION_SEED = "decoy ledger must remain unchanged"


def deadline_decoy_file_bytes(directory):
    return {path.relative_to(directory): path.read_bytes()
            for path in directory.rglob("*") if path.is_file()}


def assert_deadline_paths_preserve_decoy_ledgers(paths):
    assert os.environ.get("SPENDGUARD_TEST_ISOLATED")
    with tempfile.TemporaryDirectory(prefix="deadline-decoy-") as directory:
        root = Path(directory)
        seed = root / "seed"
        seed.mkdir()
        ledger = seed / Path(config.db_path()).name
        with sqlite3.connect(ledger) as connection:
            connection.execute("CREATE TABLE decoy (value TEXT)")
            connection.execute("INSERT INTO decoy VALUES (?)", (DEADLINE_ISOLATION_SEED,))
        for index, path in enumerate(paths):
            decoy = root / f"test-{index}"
            control = root / f"control-{index}"
            shutil.copytree(seed, decoy)
            shutil.copytree(seed, control)
            before = deadline_decoy_file_bytes(decoy)
            environment = os.environ.copy()
            environment["HOME"] = str(control)
            environment["SPENDGUARD_HOME"] = str(control)
            control_result = subprocess.run(
                [sys.executable, "-c", ""], env=environment,
                capture_output=True, text=True, check=False,
            )
            assert control_result.returncode == 0, (path, control_result.stderr)
            control_after = deadline_decoy_file_bytes(control)
            environment["HOME"] = str(decoy)
            environment["SPENDGUARD_HOME"] = str(decoy)
            result = subprocess.run(
                [sys.executable, "-c", DEADLINE_ISOLATION_BOOTSTRAP, str(path)],
                env=environment, capture_output=True, text=True, check=False,
            )
            after = deadline_decoy_file_bytes(decoy)
            ledger_paths = {p for p in before.keys() | after.keys()
                            if p.name.startswith(ledger.name)}
            ledger_differences = {p for p in ledger_paths if before.get(p) != after.get(p)}
            assert not ledger_differences, (path.name, "ledger differences", sorted(map(str, ledger_differences)))
            changed = {p for p, value in after.items() if before.get(p) != value}
            control_changed = {p for p, value in control_after.items() if before.get(p) != value}
            assert changed <= control_changed, (path.name, "unexpected changes", changed - control_changed)
            assert result.returncode == 0, (path.name, result.stdout, result.stderr)


def test_deadline_files_preserve_preisolated_decoy_ledger():
    assert_deadline_paths_preserve_decoy_ledgers(
        [Path(__file__).resolve().parent / name for name in DEADLINE_ISOLATION_TEST_FILES]
    )


if __name__ == "__main__":
    test_deadline_files_preserve_preisolated_decoy_ledger()
    print("PASS deadline owned-home isolation")
