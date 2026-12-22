"""Unpinned consumer probe failures retain their actionable remediation."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-unpinned-probe-remediation-")
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from spendguard.platform import fleet


def test_unpinned_consumer_probe_failure_remediation():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        executable = root / "bin" / "python"
        connection = MagicMock()
        connection.execute.return_value.fetchall.return_value = [(str(root), str(executable))]
        with patch.object(fleet, "_fleet_db", return_value=connection), \
             patch.object(fleet, "_consumer_install_state", side_effect=RuntimeError("probe failed")):
            drift = fleet.consumer_install_drift()
        repository = Path(fleet.__file__).resolve().parents[3]
        assert drift == [{"venv": str(root), "error": "probe failed",
                          "remediation": f"{executable} -m pip install -e {repository}"}]


if __name__ == "__main__":
    test_unpinned_consumer_probe_failure_remediation()
