"""Live consumers must only avoid restart when their process identity is proved current."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-restart-target-")
from unittest.mock import patch
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
from spendguard import distribution, fleet
from spendguard.platform import manifest

RESTART_TARGET_PID = 321
RESTART_TARGET_START = 100.0
RESTART_TARGET_VERSION = "fixture-version"
RESTART_TARGET_SHA = "fixture-sha"
RESTART_TARGET_PYTHON = "/fixture/venv/bin/python"
RESTART_TARGET_NS_PER_SECOND = 1_000_000_000
RESTART_TARGET_TIME_OFFSET = 1


def exercise_distribution_restart_target_api():
    target = {"version": RESTART_TARGET_VERSION, "sha": RESTART_TARGET_SHA}
    consumer = {"pid": RESTART_TARGET_PID, "pid_create_time": RESTART_TARGET_START,
                "served_sha": RESTART_TARGET_SHA, "version": RESTART_TARGET_VERSION,
                "dirty": False, "gate_enforcing": True, "identity_verified": True,
                "liveness": fleet._FLEET_PID_VERIFIED_LIVE, "python_executable": RESTART_TARGET_PYTHON}
    probe = {"confirmed": True, "version": RESTART_TARGET_VERSION, "metadata_version": RESTART_TARGET_VERSION,
             "sha": RESTART_TARGET_SHA, "dirty": False, "gate_enforcing": True}
    with patch.object(fleet, "running_consumers", return_value=[consumer]), \
         patch.object(fleet, "_classify_fleet_pid_identity", return_value=fleet._FLEET_PID_VERIFIED_LIVE), \
         patch.object(distribution, "probe_distribution_interpreter", return_value=probe), \
         patch.object(manifest, "interpreter_distribution_metadata_change_time", create=True, return_value=int((RESTART_TARGET_START - RESTART_TARGET_TIME_OFFSET) * RESTART_TARGET_NS_PER_SECOND)) as modified, \
         patch.object(fleet, "restart_stale", return_value={fleet.FLEET_RESTART_REQUESTED_KEY: [consumer]}) as restart:
        row = distribution.attest_distribution_api_consumers(target, settings={})[0]
        assert row["action_taken"] == "already-on-target"
        restart.assert_not_called()
        modified.return_value = int((RESTART_TARGET_START + RESTART_TARGET_TIME_OFFSET) * RESTART_TARGET_NS_PER_SECOND)
        assert distribution.attest_distribution_api_consumers(target, settings={})[0]["action_taken"] == "restart-requested"
        restart.reset_mock()
        modified.return_value = None
        assert distribution.attest_distribution_api_consumers(target, settings={})[0]["action_taken"] == "restart-requested"
        restart.reset_mock()
        modified.return_value = int((RESTART_TARGET_START - RESTART_TARGET_TIME_OFFSET) * RESTART_TARGET_NS_PER_SECOND)
        consumer["served_sha"] = "old-fixture-sha"
        assert distribution.attest_distribution_api_consumers(target, settings={})[0]["action_taken"] == "restart-requested"
        restart.reset_mock()
        consumer["served_sha"] = None
        with patch.object(distribution, "inspect_distribution_install", return_value={"install_kind": manifest.MANIFEST_WHEEL_KIND}), \
             patch.object(distribution, "distribution_install_attestation", return_value=(True, None)), \
             patch.object(distribution, "compare_distribution_wheel_record", return_value=(True, None)):
            probe["sha"] = None
            assert distribution.attest_distribution_api_consumers(target, settings={})[0]["action_taken"] == "restart-requested"
            restart.assert_called_once()


def exercise_distribution_metadata_change_time_venv_symlink():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        executable = root / "bin" / "python"
        executable.parent.mkdir()
        executable.symlink_to(root / "system-python")
        metadata = root / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages" / "llm_spendguard_fixture.dist-info"
        metadata.mkdir(parents=True)
        record = metadata / "RECORD"
        record.touch()
        assert manifest.interpreter_distribution_metadata_change_time(str(executable)) == max(
            metadata.stat().st_mtime_ns, metadata.stat().st_ctime_ns,
            record.stat().st_mtime_ns, record.stat().st_ctime_ns)


if __name__ == "__main__":
    exercise_distribution_restart_target_api()
    exercise_distribution_metadata_change_time_venv_symlink()
