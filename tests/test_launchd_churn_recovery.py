"""Launchd churn remains visible until sustained stability, with configured limits."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-launchd-churn-recovery-")
import pathlib
import tempfile
from unittest import mock

from spendguard.platform import fleet

CHURN_WINDOW = 100
RESTART_THRESHOLD = 2
STABILITY_PERIOD = 200
RECOVERY_WINDOW = 300
RECOVERY_STABILITY = 600
FIXTURE_UID = 42
FIXTURE_START = 1000


def test_launchd_churn_requires_sustained_stability():
    settings = {"churn_window_seconds": RECOVERY_WINDOW, "churn_restart_threshold": 3,
                "churn_stability_seconds": RECOVERY_STABILITY}
    with tempfile.TemporaryDirectory() as state, mock.patch.object(fleet.config, "HOME", pathlib.Path(state)), \
            mock.patch.object(fleet.config, "_cfg_get", side_effect=lambda section, key, default: settings[key]):
        def observe(when, runs):
            return fleet.launchd_health_record_run_observation("fixture", FIXTURE_UID, when, runs, runs, None)
        observe(FIXTURE_START, 1)
        assert observe(FIXTURE_START + 10, 4)["churn_detected"]
        assert observe(FIXTURE_START + RECOVERY_WINDOW, 4)["churn_detected"]
        assert observe(FIXTURE_START + RECOVERY_WINDOW + 1, 4)["churn_detected"]
        assert observe(FIXTURE_START + RECOVERY_WINDOW + 2, 5)["churn_detected"]
        assert observe(FIXTURE_START + RECOVERY_WINDOW + 2 + RECOVERY_STABILITY - 1, 5)["churn_detected"]
        assert not observe(FIXTURE_START + RECOVERY_WINDOW + 2 + RECOVERY_STABILITY, 5)["churn_detected"]


def test_launchd_churn_uses_configured_window_and_threshold():
    settings = {"churn_window_seconds": CHURN_WINDOW, "churn_restart_threshold": RESTART_THRESHOLD,
                "churn_stability_seconds": STABILITY_PERIOD}
    with tempfile.TemporaryDirectory() as state, mock.patch.object(fleet.config, "HOME", pathlib.Path(state)), \
            mock.patch.object(fleet.config, "_cfg_get", side_effect=lambda section, key, default: settings[key]):
        fleet.launchd_health_record_run_observation("fixture", FIXTURE_UID, FIXTURE_START, 1, 1, None)
        result = fleet.launchd_health_record_run_observation("fixture", FIXTURE_UID, FIXTURE_START + 10, 3, 3, None)
        assert result["churn_detected"], result
        fleet.launchd_health_record_run_observation("sparse", FIXTURE_UID, FIXTURE_START, 1, 1, None)
        result = fleet.launchd_health_record_run_observation("sparse", FIXTURE_UID, FIXTURE_START + 200, 4, 4, None)
        assert not result["churn_detected"], result


def test_launchd_churn_sparse_restarts_are_unknown_until_stable():
    settings = {"churn_window_seconds": CHURN_WINDOW, "churn_restart_threshold": RESTART_THRESHOLD,
                "churn_stability_seconds": STABILITY_PERIOD}
    plist = {"ProgramArguments": [__file__], "KeepAlive": True}
    with tempfile.TemporaryDirectory() as state, mock.patch.object(fleet.config, "HOME", pathlib.Path(state)), \
            mock.patch.object(fleet.config, "_cfg_get", side_effect=lambda section, key, default: settings[key]), \
            mock.patch.object(fleet, "launchd_health_exit_and_pid", return_value=(0, None, 1, 1)) as observation:
        fleet.launchd_health_inspect_job("sparse", plist, FIXTURE_UID, FIXTURE_START, 1)
        observation.return_value = (0, None, 4, 4)
        now = FIXTURE_START + CHURN_WINDOW * 10
        assert fleet.launchd_health_inspect_job("sparse", plist, FIXTURE_UID, now, 1)["status"] == "UNKNOWN"
        observation.return_value = (None, "last exit code absent from launchctl output", 5, 5)
        now += 1
        assert fleet.launchd_health_inspect_job("sparse", plist, FIXTURE_UID, now, 1)["status"] == "UNKNOWN"
        observation.return_value = (0, None, 5, 5)
        assert fleet.launchd_health_inspect_job("sparse", plist, FIXTURE_UID, now + STABILITY_PERIOD - 1, 1)["status"] == "UNKNOWN"
        assert fleet.launchd_health_inspect_job("sparse", plist, FIXTURE_UID, now + STABILITY_PERIOD, 1)["status"] == "OK"


def test_launchd_nonzero_exit_recovers_only_after_stable_restart_history():
    settings = {"churn_window_seconds": CHURN_WINDOW, "churn_restart_threshold": RESTART_THRESHOLD,
                "churn_stability_seconds": STABILITY_PERIOD}
    plist = {"ProgramArguments": [__file__], "KeepAlive": True}
    with tempfile.TemporaryDirectory() as state, mock.patch.object(fleet.config, "HOME", pathlib.Path(state)), \
            mock.patch.object(fleet.config, "_cfg_get", side_effect=lambda section, key, default: settings[key]), \
            mock.patch.object(fleet, "launchd_health_exit_and_pid", return_value=(1, None, 1, 1)) as observation:
        def inspect(when):
            return fleet.launchd_health_inspect_job("recovery", plist, FIXTURE_UID, when, 1)
        assert inspect(FIXTURE_START)["status"] == "RED"
        assert inspect(FIXTURE_START + STABILITY_PERIOD - 1)["status"] == "RED"
        recovered = inspect(FIXTURE_START + STABILITY_PERIOD)
        assert recovered["status"] == "OK", recovered
        assert recovered["last_exit_code"] == 1
        assert str(FIXTURE_START) in recovered["detail"] and "exit 1" in recovered["detail"]
        observation.return_value = (1, None, 3, 3)
        assert inspect(FIXTURE_START + STABILITY_PERIOD + 1)["status"] == "RED"
        observation.return_value = (1, None, None, 3)
        assert inspect(FIXTURE_START + STABILITY_PERIOD * 2 + 1)["status"] == "RED"


def test_launchd_retained_exit_cannot_hide_hung_scheduled_keepalive():
    settings = {"churn_window_seconds": CHURN_WINDOW, "churn_restart_threshold": RESTART_THRESHOLD,
                "churn_stability_seconds": STABILITY_PERIOD}
    plist = {"ProgramArguments": [__file__], "KeepAlive": True, "StartInterval": CHURN_WINDOW}
    with tempfile.TemporaryDirectory() as state, mock.patch.object(fleet.config, "HOME", pathlib.Path(state)), \
            mock.patch.object(fleet.config, "_cfg_get", side_effect=lambda section, key, default: settings[key]), \
            mock.patch.object(fleet, "launchd_health_exit_and_pid", return_value=(1, None, 1, 1)):
        fleet.launchd_health_inspect_job("scheduled-recovery", plist, FIXTURE_UID, FIXTURE_START, 1)
        now = FIXTURE_START + max(STABILITY_PERIOD, (fleet.LAUNCHD_HEALTH_FRESHNESS_MULTIPLIER * CHURN_WINDOW) + 1)
        result = fleet.launchd_health_inspect_job("scheduled-recovery", plist, FIXTURE_UID, now, 1)
        assert result["status"] == "RED", result
        assert result["detail"] == "scheduled run appears hung", result


if __name__ == "__main__":
    test_launchd_churn_requires_sustained_stability()
    test_launchd_churn_uses_configured_window_and_threshold()
    test_launchd_churn_sparse_restarts_are_unknown_until_stable()
    test_launchd_nonzero_exit_recovers_only_after_stable_restart_history()
    test_launchd_retained_exit_cannot_hide_hung_scheduled_keepalive()
    print("launchd churn recovery: PASS")
