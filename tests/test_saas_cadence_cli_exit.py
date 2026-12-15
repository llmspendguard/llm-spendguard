"""Scheduled sync distinguishes a cadence wait from a failed skip."""
import os
from contextlib import nullcontext
from unittest.mock import patch

if not os.environ.get("SPENDGUARD_SAAS_CADENCE_ISOLATED"):
    os.environ["SPENDGUARD_SAAS_CADENCE_ISOLATED"] = "1"
    os.environ.pop("SPENDGUARD_HOME", None)

from _pytest_fixture_bridge import align_test_startup_home

fixture_home = align_test_startup_home(prefix="sg-test-saas-cadence-cli-exit-")
os.environ["HOME"] = fixture_home

with nullcontext(fixture_home):
    from spendguard.egress import saas

    def test_saas_cadence_cli_exit():
        def phase(_durations, phase_name, operation, **kwargs):
            if phase_name == saas.SAAS_SYNC_PHASE.readiness:
                return True, ""
            if phase_name == saas.SAAS_SYNC_PHASE.due:
                return operation(**kwargs)
            return {}

        with (patch.object(saas, "measure_saas_reconciliation_phase", side_effect=phase),
              patch.object(saas, "saas_connection", return_value={"sync_interval": "daily"}),
              patch.object(saas, "_state", return_value={"last_sync": saas.time.time()})):
            assert saas.cmd(["sync", "--if-due"]) == 0, "cadence wait must exit successfully"
        with (patch.object(saas, "measure_saas_reconciliation_phase", side_effect=phase),
              patch.object(saas, "saas_connection", return_value={"sync_interval": "off"})):
            assert saas.cmd(["sync", "--if-due"]) != 0, "disabled sync must fail"
        with (patch.object(saas, "measure_saas_reconciliation_phase", return_value={}),
              patch.object(saas, "ready", return_value=(False, "fixture"))):
            # Execute readiness rather than the other phases, which remain isolated.
            def failure_phase(_durations, phase_name, operation, **kwargs):
                return operation(**kwargs) if phase_name == saas.SAAS_SYNC_PHASE.readiness else {}
            with patch.object(saas, "measure_saas_reconciliation_phase", side_effect=failure_phase):
                assert saas.cmd(["sync", "--if-due"]) != 0, "not connected must fail"

    if __name__ == "__main__":
        test_saas_cadence_cli_exit()
        print("OK scheduled sync cadence exit")
