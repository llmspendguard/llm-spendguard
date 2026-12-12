"""Regression guards for fleet read-only state and volume identity."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-fleet-readonly-regressions-")
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from spendguard.platform import fleet


def exercise_fleet_readonly_regressions():
    failures = []

    def check_fleet_readonly_guard(name, action):
        try:
            action()
        except Exception as exc:
            failures.append(name)
            print(f"[FAIL] {name}: {type(exc).__name__}: {exc}")
        else:
            print(f"[OK] {name}")

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        with patch.object(fleet.config, "HOME", root):
            def check_missing_registry_read():
                assert fleet.enforcing_interpreter_registration_status()["registered"] is False
                assert not (root / "fleet.db").exists()

            def check_registration_failure_evidence():
                with patch.object(fleet, "_registration_failure", "startup stderr and exception"):
                    status = fleet.enforcing_interpreter_registration_status()
                    assert status["registered"] is False
                    assert status["error"] == "startup stderr and exception"

            def check_unreadable_registry_evidence():
                with patch.object(fleet, "_fleet_db", side_effect=PermissionError("registry unreadable")):
                    status = fleet.enforcing_interpreter_registration_status()
                    assert status["registered"] is False
                    assert "registry unreadable" in status["error"]

            def check_fleet_summary_read():
                with fleet._fleet_db() as connection:
                    connection.execute("INSERT INTO consumers(pid) VALUES(?)", (os.getpid(),))
                before = (root / "fleet.db").read_bytes()
                with patch.object(fleet, "_classify_fleet_pid_identity", return_value=fleet._FLEET_PID_GONE):
                    summary = fleet.fleet_summary()
                    assert summary["n"] == 0 and summary["stale_rows_awaiting_prune"] == 1
                    assert (root / "fleet.db").read_bytes() == before

            def check_explicit_fleet_prune():
                with patch.object(fleet, "_classify_fleet_pid_identity", return_value=fleet._FLEET_PID_GONE):
                    fleet.running_consumers(prune=True)
                    assert fleet.fleet_summary()["stale_rows_awaiting_prune"] == 0

            def check_fleet_volume_identity():
                missing = root / "missing"
                entry = {"venv_root": str(missing), "python_executable": str(missing / "python"),
                         "venv_device": root.stat().st_dev, "venv_fsid": "different"}
                assert not fleet._fleet_interpreter_path_is_missing(entry)

            check_fleet_readonly_guard("R2 missing registry remains absent", check_missing_registry_read)
            check_fleet_readonly_guard("registration failure retains startup detail", check_registration_failure_evidence)
            check_fleet_readonly_guard("unreadable registry is unregistered", check_unreadable_registry_evidence)
            check_fleet_readonly_guard("R3 summary does not prune stale rows", check_fleet_summary_read)
            check_fleet_readonly_guard("explicit prune removes stale rows", check_explicit_fleet_prune)
            check_fleet_readonly_guard("R10b different volume is not retired", check_fleet_volume_identity)
    return failures


if __name__ == "__main__":
    raise SystemExit(bool(exercise_fleet_readonly_regressions()))
