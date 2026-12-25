"""Registered consumers converge against their own explicit version pin."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-fleet-expected-pin-")
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from spendguard.platform import fleet, setup, distribution
from spendguard import pricing

PIN = "1.2.3"
OTHER = "2.3.4"


def test_registered_pin_deploy_and_consumer_drift():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        python = root / "bin" / "python"
        setup.write_venv_version_pin(root, PIN)
        state = {"state": "noneditable_pinned", "code_version": PIN,
                 "metadata_version": PIN, "catalog_verified": pricing.PRICING_VERIFIED}
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [(str(root), str(python))]
        with (patch.object(fleet, "registered_interpreters", return_value=[{"python_executable": str(python)}]),
              patch.object(fleet, "_fleet_db", return_value=db),
              patch.object(fleet, "_consumer_install_state", side_effect=lambda *args: dict(state)),
              patch.object(fleet, "_refresh_editable_install") as refresh):
            result = fleet.verify_and_refresh_registered_interpreters(apply=True)
            assert result["complete"] and result["N_verified_fresh"] == 1, result
            assert result["pinned"] == [{"python_executable": str(python), "pinned_version": PIN}], result
            assert fleet.consumer_install_drift() == []
            state["catalog_verified"] = "older-pinned-catalog"
            assert fleet.verify_and_refresh_registered_interpreters()["complete"]
            assert fleet.consumer_install_drift() == []
            refresh.assert_not_called()
            state.update(code_version=OTHER, metadata_version=OTHER)
            result = fleet.verify_and_refresh_registered_interpreters(apply=True)
            assert not result["complete"] and PIN in str(result["failed"]) and OTHER in str(result["failed"]), result
            drift = fleet.consumer_install_drift()
            assert PIN in str(drift) and OTHER in str(drift) and "--upgrade" not in str(drift), drift
            refresh.assert_not_called()
            (root / setup.VENV_VERSION_PIN_MARKER).write_text("invalid\nversion")
            assert "pin" in str(fleet.verify_and_refresh_registered_interpreters()["failed"]).lower()
            assert "pin" in str(fleet.consumer_install_drift()).lower()


def test_running_pin_is_converged_and_mismatch_named():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        setup.write_venv_version_pin(root, PIN)
        python = str(root / "bin" / "python")
        row = (123, PIN, None, None, 0, "api", None, "registered", 1.0, "psutil", "daemon", None, None, python, 1)
        db = MagicMock()
        db.execute.side_effect = lambda sql: MagicMock(fetchall=lambda: [(0, "pid_psutil_version"), (0, fleet.CONSUMER_GATE_ENFORCING_COLUMN)] if sql.startswith("PRAGMA") else [row])
        with (patch.object(fleet, "_fleet_db", return_value=db),
              patch.object(fleet.platform_accessors, "resolve_green_pointer", return_value={"sha": "release"}),
              patch.object(fleet, "_classify_fleet_pid_identity", return_value=fleet._FLEET_PID_VERIFIED_LIVE),
              patch.object(fleet, "fleet_retired_identity_count", return_value=0),
              patch.object(fleet, "pinned_consumer_installed_version", return_value=PIN) as installed):
            summary = fleet.fleet_summary()
            assert summary["converged"] == 1 and summary["consumers"][0]["pinned_version"] == PIN, summary
            installed.return_value = OTHER
            summary = fleet.fleet_summary()
            assert summary["real_stragglers"] == 1 and OTHER in str(summary["consumers"]), summary
            installed.return_value = PIN
            row = tuple(OTHER if index == 1 else value for index, value in enumerate(row))
            summary = fleet.fleet_summary()
            assert summary["real_stragglers"] == 1 and PIN in str(summary["consumers"]) and OTHER in str(summary["consumers"]), summary
            (root / setup.VENV_VERSION_PIN_MARKER).unlink()
            row = tuple("release" if index == 2 else value for index, value in enumerate(row))
            summary = fleet.fleet_summary()
            assert summary["real_stragglers"] == 1, summary


def test_distribution_api_uses_pin():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        setup.write_venv_version_pin(root, PIN)
        python = str(root / "bin" / "python")
        consumer = {"pid": 123, "pid_create_time": 1.0, "served_sha": None, "version": PIN,
                    "dirty": False, "gate_enforcing": True, "identity_verified": True,
                    "liveness": fleet._FLEET_PID_VERIFIED_LIVE, "python_executable": python}
        probe = {"confirmed": True, "version": PIN, "metadata_version": PIN, "sha": None, "gate_enforcing": True}
        with (patch.object(fleet, "running_consumers", return_value=[consumer]),
              patch.object(fleet, "_classify_fleet_pid_identity", return_value=fleet._FLEET_PID_VERIFIED_LIVE),
              patch.object(distribution, "probe_distribution_interpreter", return_value=probe),
              patch.object(distribution, "inspect_distribution_install", return_value={}),
              patch.object(fleet, "restart_stale", return_value={fleet.FLEET_RESTART_REQUESTED_KEY: [{"pid": 123}]}) as restart):
            target = {"version": OTHER, "sha": "release"}
            row = distribution.attest_distribution_api_consumers(target, check=True, settings={})[0]
            assert row["on_version"] and row["healthy"] and row["pinned_version"] == PIN, row
            row = distribution.attest_distribution_api_consumers(target, settings={})[0]
            restart.assert_not_called()
            assert row["action_taken"] != "restart-requested", row
            row = distribution.attest_distribution_api_consumers(target, dry_run=True, settings={})[0]
            assert row["action_taken"] != "would-restart", row
            consumer["version"] = OTHER
            probe.update(version=OTHER, metadata_version=OTHER)
            row = distribution.attest_distribution_api_consumers(target, check=True, settings={})[0]
            assert not row["on_version"] and PIN in str(row["straggler_reason"]) and OTHER in str(row["straggler_reason"]), row
            (root / setup.VENV_VERSION_PIN_MARKER).write_text("invalid\nversion")
            row = distribution.attest_distribution_api_consumers(target, check=True, settings={})[0]
            assert "pin" in str(row["straggler_reason"]).lower(), row
            row = distribution.attest_distribution_api_consumers(target, settings={})[0]
            restart.assert_not_called()
            assert "pin" in str(row["straggler_reason"]).lower() and str(consumer["pid"]) in row["surface"], row
            row = distribution.attest_distribution_api_consumers(target, dry_run=True, settings={})[0]
            assert row["action_taken"] != "would-restart", row
            (root / setup.VENV_VERSION_PIN_MARKER).unlink()
            distribution.attest_distribution_api_consumers(target, settings={})
            restart.assert_called_once_with(apply=True, consumer_id=[str(consumer["pid"])],
                                            all_supervised=True, confirm=True, target_version=OTHER)


def test_fleet_pin_mismatch_is_visible_failure():
    import contextlib
    import io
    from spendguard.interface import cli
    with TemporaryDirectory() as directory:
        root = Path(directory)
        setup.write_venv_version_pin(root, PIN)
        python = str(root / "bin" / "python")
        consumer = {"pid": 123, "python_executable": python, "pinned_version": PIN,
                    "pin_error": f"pinned version {PIN}, running version {OTHER}",
                    "stale": True, "classification": "unsupervised", "version": OTHER}
        summary = {"green": "release", "n": 1, "stale": 1, "stale_rows_awaiting_prune": 0,
                   "unreviewed": 0, "consumers": [consumer]}
        output = io.StringIO()
        with (patch.object(fleet, "fleet_summary", return_value=summary),
              patch.object(fleet, "pinned_consumer_installed_version", return_value=OTHER),
              contextlib.redirect_stdout(output)):
            exit_code = cli.cli_core_fleet([], "fleet", [])
        assert exit_code == 1 and PIN in output.getvalue() and OTHER in output.getvalue() and "FAILED" in output.getvalue(), output.getvalue()
        with patch.object(fleet, "fleet_summary", return_value=summary), contextlib.redirect_stdout(io.StringIO()):
            assert cli.cli_core_fleet(["--json"], "fleet", []) == 1


def test_doctor_reports_pins_and_names_mismatches():
    import contextlib
    import io
    from spendguard.manage.admission import gate
    with TemporaryDirectory() as directory:
        root = Path(directory)
        setup.write_venv_version_pin(root, PIN)
        python = root / "bin" / "python"
        state = {"state": "noneditable_pinned", "code_version": PIN,
                 "metadata_version": PIN, "catalog_verified": pricing.PRICING_VERIFIED}
        db = MagicMock()
        db.execute.return_value.fetchall.return_value = [(str(root), str(python))]
        with (patch.object(fleet, "_fleet_db", return_value=db),
              patch.object(fleet, "_consumer_install_state", side_effect=lambda *args: dict(state)),
              patch.object(fleet.platform_accessors, "resolve_consumer_install_drift", side_effect=fleet.consumer_install_drift),
              patch.object(fleet.platform_accessors, "resolve_reconcile_registered_host_installations", return_value={"escapes": [], "complete": False})):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                failed = gate._report_doctor_consumer_registry_audit(OTHER)
            assert not failed and PIN in output.getvalue() and "pinned" in output.getvalue().lower(), output.getvalue()
            state.update(code_version=OTHER, metadata_version=OTHER)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                failed = gate._report_doctor_consumer_registry_audit(OTHER)
            assert failed and PIN in output.getvalue() and OTHER in output.getvalue() and "fix: `None`" not in output.getvalue(), output.getvalue()


if __name__ == "__main__":
    import traceback
    failures = []
    for check in (test_registered_pin_deploy_and_consumer_drift, test_running_pin_is_converged_and_mismatch_named, test_distribution_api_uses_pin, test_fleet_pin_mismatch_is_visible_failure, test_doctor_reports_pins_and_names_mismatches):
        try:
            check()
        except AssertionError:
            traceback.print_exc()
            failures.append(check.__name__)
    assert not failures, failures
