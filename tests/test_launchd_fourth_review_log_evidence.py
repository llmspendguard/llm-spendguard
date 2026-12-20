"""A fresh attempt log and zero exit cannot establish logical success."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)
import tempfile
from pathlib import Path
from unittest.mock import patch
from spendguard.platform import fleet


def test_launchd_attempt_log_does_not_prove_logical_success():
    with tempfile.TemporaryDirectory() as directory:
        log = Path(directory) / "attempt.log"
        log.write_text("logical failure")
        plist = {"ProgramArguments": [__file__, fleet.LAUNCHD_HEALTH_BOUNDED_LOG_OPTION, str(log)], "StartInterval": 60}
        timing = {"activity_at": log.stat().st_mtime, "activity_uncertain": False, "pid_at": log.stat().st_mtime}
        with patch.object(fleet, "launchd_health_exit_and_pid", return_value=(0, None, None, 2)), \
                patch.object(fleet, "launchd_health_record_run_observation", return_value=timing):
            result = fleet.launchd_health_inspect_job(fleet.QUEUE_MANAGE_LAUNCHD_LABEL, plist, 1, log.stat().st_mtime, 1)
        assert result["status"] == "OBSERVED" and "logical" in result["detail"], result


if __name__ == "__main__":
    test_launchd_attempt_log_does_not_prove_logical_success()
