"""Regression guards for incomplete fleet inventory and interpreter identity."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-fleet-inventory-restart-reconciliation-")
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard import fleet

FLEET_TEST_CONSUMER_ID = 12345
FLEET_TEST_SURFACE = "consumer registry"


def test_fleet_inventory_gap_refuses_restart_and_stop():
    with patch.object(fleet, "_fleet_db", side_effect=RuntimeError("fixture enumeration denied")), \
            patch.object(fleet.platform_accessors, "resolve_green_pointer", return_value={}), \
            patch.object(fleet, "kickstart_declared_launchd_consumer") as kickstart:
        for selected in (None, FLEET_TEST_CONSUMER_ID):
            result = fleet.restart_stale(apply=True, consumer_id=selected)
            assert result[fleet.FLEET_RESTART_FAILURE_KEY], result
            assert FLEET_TEST_SURFACE in str(result[fleet.FLEET_RESTART_FAILURE_KEY]), result
            assert not result["restarted"]
        stopped = fleet.stop_supervised_consumer(FLEET_TEST_CONSUMER_ID, apply=True)
        assert not stopped["ok"] and FLEET_TEST_SURFACE in stopped["why"]
        kickstart.assert_not_called()


def test_fleet_summary_names_gap_without_counting_process():
    with patch.object(fleet, "_fleet_db", side_effect=RuntimeError("fixture enumeration denied")), \
            patch.object(fleet.platform_accessors, "resolve_green_pointer", return_value={}), \
            patch.object(fleet, "fleet_retired_identity_count", return_value=0):
        result = fleet.fleet_summary()
    assert result["n"] == 0 and result["unreviewed"] == 1, result
    assert result["consumers"][0]["inventory_surface"] == FLEET_TEST_SURFACE


def test_fleet_reconciliation_remediates_symlinked_venv_interpreter():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        base = root / "base-python"
        base.touch()
        venv = root / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "pyvenv.cfg").touch()
        interpreter = venv / "bin" / "python"
        interpreter.symlink_to(base)
        discovered = [{"python_executable": str(interpreter), "source": "fixture"}]
        with patch.object(fleet, "registered_interpreters", return_value=[]):
            result = fleet.reconcile_registered_host_installations(discovered)
        escape = result["escapes"][0]
        assert escape["python_executable"] == str(interpreter)
        assert escape["remediation"].endswith("--python " + str(interpreter))
        registration = {"python_executable": str(interpreter), "venv_root": str(venv)}
        with patch.object(fleet, "registered_interpreters", return_value=[registration]):
            assert fleet.reconcile_registered_host_installations(discovered)["complete"]


if __name__ == "__main__":
    test_fleet_inventory_gap_refuses_restart_and_stop()
    print("PASS test_fleet_inventory_gap_refuses_restart_and_stop")
    test_fleet_summary_names_gap_without_counting_process()
    print("PASS test_fleet_summary_names_gap_without_counting_process")
    test_fleet_reconciliation_remediates_symlinked_venv_interpreter()
    print("PASS test_fleet_reconciliation_remediates_symlinked_venv_interpreter")
