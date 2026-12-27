"""Deadline tests must leave a pre-isolated caller ledger untouched."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-deadline-owned-home-isolation-")

from spendguard.store.configuration import config

DEADLINE_ISOLATION_GAP_TEST_FILE = "test_gap_snapshot_writer_deadline.py"
DEADLINE_ISOLATION_LEAK_TEST_FILE = "test_leak_refresh_read_deadline.py"
DEADLINE_ISOLATION_SEED = "decoy ledger must remain unchanged"
DEADLINE_ISOLATION_BOOTSTRAP = (
    "import os, runpy, sys; "
    "os.environ['HOME'] = sys.argv[1]; os.environ['SPENDGUARD_HOME'] = sys.argv[1]; "
    "path = sys.argv[2]; sys.path.insert(0, os.path.dirname(os.path.abspath(path))); "
    "sys.argv = [path]; runpy.run_path(path, run_name='__main__')"
)


def _assert_deadline_file_preserves_preisolated_decoy_ledger(name):
    with tempfile.TemporaryDirectory(prefix="deadline-decoy-") as directory:
        root = Path(directory)
        decoy = root / name
        decoy.mkdir()
        ledger = decoy / Path(config.db_path()).name
        with sqlite3.connect(ledger) as connection:
            connection.execute("CREATE TABLE decoy (value TEXT)")
            connection.execute("INSERT INTO decoy VALUES (?)", (DEADLINE_ISOLATION_SEED,))
        before = {path.relative_to(decoy): path.read_bytes() for path in decoy.rglob("*") if path.is_file()}
        environment = dict(os.environ, SPENDGUARD_TEST_ISOLATED="1")
        result = subprocess.run([sys.executable, "-c", DEADLINE_ISOLATION_BOOTSTRAP,
                                 str(decoy), str(Path(__file__).parent / name)],
                                env=environment, capture_output=True, text=True, check=False)
        assert result.returncode == 0, (name, result.stdout, result.stderr)
        after = {path.relative_to(decoy): path.read_bytes() for path in decoy.rglob("*") if path.is_file()}
        assert after == before, name


class DeadlineOwnedHomeIsolationChecks(unittest.TestCase):
    def test_gap_deadline_preserves_preisolated_decoy_ledger(self):
        _assert_deadline_file_preserves_preisolated_decoy_ledger(DEADLINE_ISOLATION_GAP_TEST_FILE)

    def test_leak_deadline_preserves_preisolated_decoy_ledger(self):
        _assert_deadline_file_preserves_preisolated_decoy_ledger(DEADLINE_ISOLATION_LEAK_TEST_FILE)


if __name__ == "__main__":
    unittest.main()
