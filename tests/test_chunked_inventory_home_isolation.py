"""A real chunked-suite child cannot alter an already existing host inventory."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-chunked-inventory-home-isolation-")
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from unittest.mock import patch

CHUNKED_INVENTORY_REPO = Path(__file__).resolve().parents[1]
CHUNKED_INVENTORY_CHILD = CHUNKED_INVENTORY_REPO / "tests" / "test_manifest_probe_home_isolation.py"
CHUNKED_INVENTORY_DB = "fleet.db"
CHUNKED_INVENTORY_SCALE = 1
sys.path.insert(0, str(CHUNKED_INVENTORY_REPO))
from scripts.test import chunked_suite  # noqa: E402


def verify_chunked_child_preserves_host_inventory():
    with tempfile.TemporaryDirectory() as root:
        host_home = Path(root)
        host_database = host_home / CHUNKED_INVENTORY_DB
        with sqlite3.connect(host_database) as connection:
            connection.execute("CREATE TABLE existing_inventory (sentinel TEXT)")
            connection.execute("INSERT INTO existing_inventory VALUES (?)", (str(host_home),))
        with (patch.dict(os.environ, {"HOME": str(host_home), "SPENDGUARD_HOME": str(host_home)}),
              patch.object(chunked_suite, "load_chunked_tiktoken_encodings")):
            returncode, stdout, stderr = chunked_suite._run_one(
                str(CHUNKED_INVENTORY_CHILD), CHUNKED_INVENTORY_SCALE)
        assert returncode == 0, (returncode, stdout, stderr)
        with sqlite3.connect(host_database) as connection:
            tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            rows = connection.execute("SELECT sentinel FROM existing_inventory").fetchall()
        assert tables == [("existing_inventory",)] and rows == [(str(host_home),)], (tables, rows)


if __name__ == "__main__":
    verify_chunked_child_preserves_host_inventory()
    print("[OK] chunked suite child preserved the pre-existing host inventory")
