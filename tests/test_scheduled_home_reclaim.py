"""Scheduled reclaim moves bounded audits and redundant state generations."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-scheduled-reclaim-")

from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard.generate.execution.submit import SUBMISSION_AUDIT_DIRECTORY, SUBMISSION_AUDIT_SUFFIX
from spendguard.platform import home_reclaim, home_reclaim_allocation_ownership, home_reclaim_scan

RECLAIM_TEST_TICK_DEADLINE_SECONDS = 1.0


def test_scheduled_home_reclaim_batch():
    with TemporaryDirectory() as directory:
        home = Path(directory)
        audit = home / f"submission{SUBMISSION_AUDIT_SUFFIX}"
        audit.write_text("audit")
        (home / "claudecode_state.json~").write_text("backup")
        generation = home / "claudecode_state.20261214T000000Z.claudecode-state.json"
        generation.write_text("state")
        with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()):
            report = home_reclaim.run_scheduled_home_reclaim(home=home)
        assert report["audit_rows_moved"] == 1, report
        assert report["state_generations_removed"] == 1, report
        import base64
        import gzip
        import json
        segment = next((home / SUBMISSION_AUDIT_DIRECTORY).glob("segment-*.jsonl.gz"))
        with gzip.open(segment, "rt") as stream:
            assert base64.b64decode(json.loads(stream.readline())["source_b64"]) == b"audit"
        assert not audit.exists()
        assert not generation.exists()
        assert (home / "claudecode_state.json~").exists()


def test_scheduled_reclaim_batch_limits():
    with TemporaryDirectory() as directory:
        home = Path(directory)
        (home / "claudecode_state.json~").write_text("backup")
        audit_count = home_reclaim_scan.GATE_AUDIT_MIGRATION_BATCH + 1
        state_count = home_reclaim.RECLAIM_SCHEDULED_STATE_BATCH + 1
        for number in range(audit_count):
            (home / f"{number}{SUBMISSION_AUDIT_SUFFIX}").write_text("audit")
        clock = datetime.now(timezone.utc)
        for number in range(state_count):
            stamp = (clock - timedelta(seconds=number)).strftime("%Y%m%dT%H%M%SZ")
            (home / f"claudecode_state.{stamp}.claudecode-state.json").write_text("state")
        with patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()):
            report = home_reclaim.run_scheduled_home_reclaim(home=home)
        assert report["audit_rows_moved"] == audit_count
        assert report["state_generations_removed"] == home_reclaim.RECLAIM_SCHEDULED_STATE_BATCH
        assert len(list(home.glob(f"*{SUBMISSION_AUDIT_SUFFIX}"))) == 0
        assert len(list(home.glob("claudecode_state.*.claudecode-state.json"))) == 1


def test_scheduled_reclaim_defers_after_audit_consumes_tick():
    """A completed audit unit must not start reclaim setup after the shared deadline."""
    from types import SimpleNamespace

    clock = [0.0]
    deadline = RECLAIM_TEST_TICK_DEADLINE_SECONDS

    def consume_tick(*args, **kwargs):
        clock[0] = deadline
        return 1, deadline

    with TemporaryDirectory() as directory, \
            patch.object(home_reclaim, "time", SimpleNamespace(monotonic=lambda: clock[0])), \
            patch.object(home_reclaim, "apply_reclaim_audit_maintenance", side_effect=consume_tick), \
            patch.object(home_reclaim, "_resolved_reclaim_policy") as policy:
        report = home_reclaim.run_scheduled_home_reclaim(home=Path(directory), deadline_at=deadline)
    assert report["status"] == "deferred"
    policy.assert_not_called()


def test_scheduled_audit_migration_stops_at_deadline():
    clock_values = (0.0, 0.0, 0.4, 0.8, 1.2, 1.2)
    clock = iter(clock_values)
    with TemporaryDirectory() as directory, \
            patch.object(home_reclaim, "time", private_module_time(
                    home_reclaim, monotonic=Mock(side_effect=lambda: next(clock, clock_values[-1])))), \
            patch.object(home_reclaim, "RECLAIM_AUDIT_BUDGET_SECONDS", 1.0), \
            patch.object(home_reclaim_scan, "migrate_legacy_submission_audits", return_value=10) as move, \
            patch.object(home_reclaim_allocation_ownership, "capture_reclaim_open_paths", return_value=set()):
        report = home_reclaim.run_scheduled_home_reclaim(home=Path(directory))
    assert move.call_count == 3
    assert report["audit_rows_moved"] == 30


if __name__ == "__main__":
    test_scheduled_home_reclaim_batch()
    test_scheduled_reclaim_batch_limits()
    test_scheduled_reclaim_defers_after_audit_consumes_tick()
    test_scheduled_audit_migration_stops_at_deadline()
    print("OK test_scheduled_home_reclaim")
