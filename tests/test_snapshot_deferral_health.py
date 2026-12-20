"""Snapshot retention deferral is visible in launchd and receipt health."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import datetime
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform import fleet, schedule
from spendguard.store import configuration

COUNT_LIMIT = 3
AGE_LIMIT_SECONDS = 100
FIXTURE_NOW = datetime.datetime(2026, 1, 2, tzinfo=datetime.timezone.utc)


def test_deferral_health_count_age_and_receipt():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch.object(lane_queue, "_utcnow", return_value=FIXTURE_NOW), \
            patch.object(configuration, "advisor_num", side_effect=lambda name, default: {
                "full_snapshot_deferral_count_limit": COUNT_LIMIT,
                "full_snapshot_deferral_age_limit_seconds": AGE_LIMIT_SECONDS}.get(name, default)), \
            patch.object(configuration, "advisor_float", return_value=AGE_LIMIT_SECONDS), \
            patch.object(fleet, "periodic_launchd_job_registry", return_value=[]), \
            patch.object(fleet, "launchd_health_owned_labels", return_value=set()):
        def health(now=None):
            return fleet.launchd_host_health(agents_dir=directory, now=FIXTURE_NOW.timestamp() if now is None else now)

        with patch.object(schedule, "LABEL", "fixture.schedule"):
            for _ in range(COUNT_LIMIT):
                lane_queue.record_background_maintenance_outcome("full_snapshot_retention", {"status": "deferred"}, 0, snapshot_locked_started_ns=time.time_ns())
            report = health()
            job = next(job for job in report["jobs"] if job["label"] == "full_snapshot_retention")
            assert job["status"] == "RED" and "3" in job["detail"]
            with patch.object(fleet, "launchd_host_health", return_value=report):
                assert "full_snapshot_retention" in fleet.launchd_receipt_health()
                assert "RED" in fleet.launchd_receipt_health()
            lane_queue.record_background_maintenance_outcome("full_snapshot_retention", {"status": "complete"}, 0, snapshot_locked_started_ns=time.time_ns())
            lane_queue.record_background_maintenance_outcome("full_snapshot_retention", {"status": "deferred"}, 0, snapshot_locked_started_ns=time.time_ns())
            job = next(job for job in health(FIXTURE_NOW.timestamp() + AGE_LIMIT_SECONDS)["jobs"]
                       if job["label"] == "full_snapshot_retention")
            assert job["status"] == "RED" and str(AGE_LIMIT_SECONDS) in job["detail"]


def test_snapshot_maintenance_error_is_red_until_success():
    with tempfile.TemporaryDirectory() as directory, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(directory)), \
            patch.object(fleet, "periodic_launchd_job_registry", return_value=[]), \
            patch.object(fleet, "launchd_health_owned_labels", return_value=set()), \
            patch.object(schedule, "LABEL", "fixture.schedule"):
        error = RuntimeError("snapshot retention writer lock unavailable")
        lane_queue.record_background_maintenance_outcome("full_snapshot_retention", None, 0, error)
        report = fleet.launchd_host_health(agents_dir=directory, now=FIXTURE_NOW.timestamp())
        job = next(job for job in report["jobs"] if job["label"] == "full_snapshot_retention")
        assert job["status"] == "RED" and str(error) in job["detail"]
        replace = lane_queue.os.replace
        status_path = Path(directory) / lane_queue.MAINTENANCE_STATUS_FILENAME

        def fail_shared_status_replace(source, destination):
            if Path(destination) == status_path:
                raise OSError("interrupted shared status publication")
            replace(source, destination)

        with patch.object(lane_queue.os, "replace", side_effect=fail_shared_status_replace):
            try:
                lane_queue.record_background_maintenance_outcome("full_snapshot_retention", {"status": "complete"}, 0, snapshot_locked_started_ns=time.time_ns())
            except OSError:
                pass
            else:
                raise AssertionError("shared status publication should fail")
        report = fleet.launchd_host_health(agents_dir=directory, now=FIXTURE_NOW.timestamp())
        assert all(job["label"] != "full_snapshot_retention" for job in report["jobs"])
        lane_queue.record_background_maintenance_outcome("full_snapshot_retention", {"status": "complete"}, 0, snapshot_locked_started_ns=time.time_ns())
        report = fleet.launchd_host_health(agents_dir=directory, now=FIXTURE_NOW.timestamp())
        assert all(job["label"] != "full_snapshot_retention" for job in report["jobs"])
        lane_queue.record_background_maintenance_outcome("full_snapshot_retention", None, 0, error)
        lane_queue.record_background_maintenance_outcome("full_snapshot_retention", {"status": "deferred"}, 0, snapshot_locked_started_ns=time.time_ns())
        outcome = lane_queue.read_background_maintenance_status()["latest"]["full_snapshot_retention"]
        assert outcome["error"]["message"] == str(error)


if __name__ == "__main__":
    test_deferral_health_count_age_and_receipt()
    test_snapshot_maintenance_error_is_red_until_success()
