"""Regression guards for transient snapshot entries and complete interpreter reports."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-transient-snapshot-reporting-")
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp(prefix="distribution-report-test-"))
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")

from spendguard import distribution


def test_distribution_snapshot_excludes_vanished_sidecar():
    with tempfile.TemporaryDirectory() as directory:
        home = Path(directory)
        sidecar = home / (distribution.config.CONFIG_JSON.name + "-shm")
        with patch.object(distribution.config, "HOME", home):
            assert sidecar.name in distribution.distribution_snapshot_ignored_entries(home, [sidecar.name])


def test_distribution_reports_all_interpreters_after_probe_failure():
    planned = [(name, {"kind": "venv"}, {}, False, None) for name in ("first", "second")]
    rows = []
    probe = {"confirmed": True, "gate_enforcing": True}
    with patch.object(distribution, "probe_distribution_interpreter", side_effect=[FileNotFoundError("vanished"), probe, probe]), \
         patch.object(distribution, "distribution_install_attestation", return_value=(True, None)):
        distribution.append_distribution_interpreter_rows(planned, True, False, None, {}, {}, {}, None, None, {}, {}, rows)
    assert [row["surface"] for row in rows] == [item[0] for item in planned]
    assert "vanished" in rows[0]["straggler_reason"]
    assert rows[1]["straggler_reason"] is None


if __name__ == "__main__":
    test_distribution_snapshot_excludes_vanished_sidecar()
    test_distribution_reports_all_interpreters_after_probe_failure()
    print("PASS distribution transient snapshot/reporting guards")
