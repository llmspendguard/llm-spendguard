"""The manifest metadata probe must not register its target in the caller's fleet."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-manifest-probe-home-isolation-")
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from unittest.mock import patch

from spendguard.platform import manifest

PROBE_SITE_FILENAME = "sitecustomize.py"
FLEET_DATABASE_NAME = "fleet.db"
PROBE_TIMEOUT_SECONDS = 30


def verify_manifest_probe_cannot_write_host_inventory():
    with tempfile.TemporaryDirectory() as root:
        root_path = Path(root)
        host_home = root_path / "host"
        host_home.mkdir()
        host_database = host_home / FLEET_DATABASE_NAME
        with sqlite3.connect(host_database) as connection:
            connection.execute("CREATE TABLE existing_inventory (sentinel TEXT)")
            connection.execute("INSERT INTO existing_inventory VALUES (?)", (str(root_path),))
        site_root = root_path / "site"
        site_root.mkdir()
        startup_marker = root_path / "startup-ran"
        (site_root / PROBE_SITE_FILENAME).write_text(
            "import os\n"
            "from pathlib import Path\n"
            "Path(os.environ['PROBE_STARTUP_MARKER']).touch()\n"
            "from spendguard.platform.fleet import register_enforcing_interpreter\n"
            "assert register_enforcing_interpreter()\n"
        )
        environment = {"SPENDGUARD_HOME": str(host_home), "PYTHONPATH": str(site_root),
                       "PROBE_STARTUP_MARKER": str(startup_marker)}
        with patch.dict(os.environ, environment):
            result = manifest.inspect_interpreter_install_kind(sys.executable, timeout_seconds=PROBE_TIMEOUT_SECONDS)
        assert startup_marker.exists(), "the target interpreter startup hook did not run"
        assert not result.get("verification_error"), result
        with sqlite3.connect(host_database) as connection:
            tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            rows = connection.execute("SELECT sentinel FROM existing_inventory").fetchall()
        assert tables == [("existing_inventory",)] and rows == [(str(root_path),)], (
            "probe startup modified pre-existing host inventory", tables, rows)


if __name__ == "__main__":
    verify_manifest_probe_cannot_write_host_inventory()
    print("[OK] manifest probe confines startup writes to a disposable home")
