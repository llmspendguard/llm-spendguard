"""Regressions for snapshot verifier recovery and measurable pruning backlog."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from spendguard.manage.token_operations import lane_queue
from spendguard.platform import full_snapshot_retention as retention

RETRY_INITIAL_SECONDS = 10.0
RETRY_MAX_SECONDS = 40.0
RETRY_GROWTH = 2.0
REMOVAL_LIMIT = 2
BACKLOG_LIMIT = 4
DEFERRAL_LIMIT = 3
INITIAL_TIME = 1000.0
SNAPSHOT_COUNT = 5


def _rereview_snapshot_files(directory, count, *, valid=True):
    directory.mkdir()
    for index in range(count):
        path = directory / f"spend-202601{index + 1:02d}T000000Z-fixture.db"
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE spend_events (id INTEGER)" if valid else "CREATE TABLE other (id INTEGER)")


def _rereview_snapshot_settings(_section, key, default):
    settings = {"full_snapshot_retry_initial_seconds": RETRY_INITIAL_SECONDS,
                "full_snapshot_retry_max_seconds": RETRY_MAX_SECONDS,
                "full_snapshot_retry_growth": RETRY_GROWTH,
                "full_snapshot_removals_per_tick": REMOVAL_LIMIT,
                "full_snapshot_backlog_limit": BACKLOG_LIMIT,
                "full_snapshot_deferral_count_limit": DEFERRAL_LIMIT}
    return settings.get(key, default)


def test_transient_snapshot_error_retries_after_backoff_and_recovers():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        _rereview_snapshot_files(directory, 2)
        attempts = []
        clock = [INITIAL_TIME]
        def finish(path, _lease):
            attempts.append(clock[0])
            def check(_snapshot, _deadline):
                if len(attempts) < 3:
                    raise OSError("temporary verifier failure")
            retention._execute_full_snapshot_attempt(path, checker=check)
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch("spendguard.store.configuration.config_store._cfg_get", side_effect=_rereview_snapshot_settings), \
                patch("time.time", side_effect=lambda: clock[0]):
            for moment in (INITIAL_TIME, INITIAL_TIME + RETRY_INITIAL_SECONDS / 2,
                           INITIAL_TIME + RETRY_INITIAL_SECONDS,
                           INITIAL_TIME + RETRY_INITIAL_SECONDS + RETRY_INITIAL_SECONDS * RETRY_GROWTH / 2,
                           INITIAL_TIME + RETRY_INITIAL_SECONDS + RETRY_INITIAL_SECONDS * RETRY_GROWTH):
                clock[0] = moment
                result = retention.retain_verified_full_snapshots(directory, _start_verifier=finish)
                assert result["status"] == "deferred"
                lane_queue.record_background_maintenance_outcome("full_snapshot_retention", result, 0)
            assert len(attempts) == 3
            assert retention.snapshot_retention_deferral_health(clock[0])["status"] == "RED"
            result = retention.retain_verified_full_snapshots(directory, _start_verifier=finish)
            assert result["removed"] == 1
            lane_queue.record_background_maintenance_outcome("full_snapshot_retention", result, 0)
            assert retention.snapshot_retention_deferral_health(clock[0]) is None


def test_snapshot_integrity_failure_sticks_to_unchanged_identity():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        _rereview_snapshot_files(directory, 2)
        attempts = []
        def finish(path, _lease):
            attempts.append(path)
            def report_corruption(snapshot, deadline):
                connection = MagicMock()
                connection.execute.side_effect = [MagicMock(fetchone=lambda: (1,)),
                                                  MagicMock(fetchall=lambda: [("corrupt",)])]
                with patch("sqlite3.connect") as connect:
                    connect.return_value.__enter__.return_value = connection
                    retention._check_full_snapshot(snapshot, deadline)
            retention._execute_full_snapshot_attempt(path, checker=report_corruption)
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch("spendguard.store.configuration.config_store._cfg_get", side_effect=_rereview_snapshot_settings):
            retention.retain_verified_full_snapshots(directory, _start_verifier=finish)
            for _ in range(2):
                try:
                    result = retention.retain_verified_full_snapshots(directory, _start_verifier=finish)
                except RuntimeError:
                    continue
                assert result.get("status") == "deferred" and result["removed"] == 0
            assert len(attempts) == 1
            assert len(list(directory.iterdir())) == 2


def test_snapshot_prune_limit_reports_older_backlog():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        _rereview_snapshot_files(directory, SNAPSHOT_COUNT)
        def finish(path, _lease):
            retention._execute_full_snapshot_attempt(path)
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch("spendguard.store.configuration.config_store._cfg_get", side_effect=_rereview_snapshot_settings):
            retention.retain_verified_full_snapshots(directory, _start_verifier=finish)
            result = retention.retain_verified_full_snapshots(directory, _start_verifier=finish)
            assert result["removed"] == REMOVAL_LIMIT
            assert result["prunable_backlog"] == SNAPSHOT_COUNT - REMOVAL_LIMIT - 1


def test_snapshot_backlog_health_tracks_growth_and_limit():
    with tempfile.TemporaryDirectory() as temporary, \
            patch("spendguard.store.configuration.home_dir", return_value=Path(temporary)), \
            patch("spendguard.store.configuration.config_store._cfg_get", side_effect=_rereview_snapshot_settings):
        def record(count):
            lane_queue.record_background_maintenance_outcome(
                "full_snapshot_retention", {"removed": REMOVAL_LIMIT, "prunable_backlog": count}, 0)
        record(1)
        record(2)
        assert retention.snapshot_retention_deferral_health(INITIAL_TIME)["status"] == "RED"
        record(1)
        assert retention.snapshot_retention_deferral_health(INITIAL_TIME) is None
        record(BACKLOG_LIMIT + 1)
        record(BACKLOG_LIMIT + 1)
        assert retention.snapshot_retention_deferral_health(INITIAL_TIME)["status"] == "RED"


if __name__ == "__main__":
    test_transient_snapshot_error_retries_after_backoff_and_recovers()
    test_snapshot_integrity_failure_sticks_to_unchanged_identity()
    test_snapshot_prune_limit_reports_older_backlog()
    test_snapshot_backlog_health_tracks_growth_and_limit()
    print("OK snapshot retry and backlog rereview")
