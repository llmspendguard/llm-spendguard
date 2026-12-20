"""Daemon health requires observed stability and retains boundary churn evidence."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)
import pathlib
import tempfile
from unittest import mock
from spendguard.platform import fleet


def test_launchd_initial_pid_needs_stability():
    settings = {"churn_window_seconds": 100, "churn_restart_threshold": 3, "churn_stability_seconds": 200}
    plist = {"ProgramArguments": [__file__], "KeepAlive": True}
    with tempfile.TemporaryDirectory() as state, mock.patch.object(fleet.config, "HOME", pathlib.Path(state)), \
            mock.patch.object(fleet.config, "_cfg_get", side_effect=lambda _section, key, _default: settings[key]), \
            mock.patch.object(fleet, "launchd_health_exit_and_pid", return_value=(0, None, 1, 1)):
        assert fleet.launchd_health_inspect_job("fixture", plist, 1, 1000, 1)["status"] == "UNKNOWN"
        assert fleet.launchd_health_inspect_job("fixture", plist, 1, 1001, 1)["status"] == "UNKNOWN"
        assert fleet.launchd_health_inspect_job("fixture", plist, 1, 1200, 1)["status"] == "OK"


def test_launchd_churn_survives_window_boundary():
    settings = {"churn_window_seconds": 100, "churn_restart_threshold": 3, "churn_stability_seconds": 200}
    with tempfile.TemporaryDirectory() as state, mock.patch.object(fleet.config, "HOME", pathlib.Path(state)), \
            mock.patch.object(fleet.config, "_cfg_get", side_effect=lambda _section, key, _default: settings[key]):
        for now, runs in [(1000, 1), (1099, 2), (1101, 3)]:
            fleet.launchd_health_record_run_observation("fixture", 1, now, runs, runs, None)
        result = fleet.launchd_health_record_run_observation("fixture", 1, 1102, 4, 4, None)
        assert result["churn_detected"] or result.get("churn_uncertain"), result


if __name__ == "__main__":
    test_launchd_initial_pid_needs_stability()
    test_launchd_churn_survives_window_boundary()
