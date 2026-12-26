"""Regressions for snapshot verifier recovery and measurable pruning backlog."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from _private_module_time import private_module_time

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
VERIFIER_IO_ERROR = "snapshot verifier SQLite I/O failure"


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


def test_snapshot_verifier_error_published_through_retry_and_recovery(first_observation_delay=0):
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        _rereview_snapshot_files(directory, 2)
        clock = [INITIAL_TIME]
        attempts = []
        def finish(path, _lease):
            attempts.append(clock[0])
            def check(_snapshot, _deadline):
                if len(attempts) == 1:
                    raise sqlite3.OperationalError(VERIFIER_IO_ERROR)
            retention._execute_full_snapshot_attempt(path, checker=check)
        def tick():
            result = retention.retain_verified_full_snapshots(directory, _start_verifier=finish)
            lane_queue.record_background_maintenance_outcome("full_snapshot_retention", result, 0)
            return retention.snapshot_retention_deferral_health(clock[0])
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch("spendguard.store.configuration.config_store._cfg_get", side_effect=_rereview_snapshot_settings), \
                patch.object(retention, "time", private_module_time(retention, time=lambda: clock[0])):
            assert tick()["status"] == "OBSERVED"
            clock[0] += first_observation_delay
            health = tick()
            assert health["status"] == "RED" and VERIFIER_IO_ERROR in health["detail"]
            if not first_observation_delay:
                clock[0] = INITIAL_TIME + RETRY_INITIAL_SECONDS
                health = tick()
                assert health["status"] == "RED" and VERIFIER_IO_ERROR in health["detail"]
            assert len(attempts) == 2
            assert tick() is None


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
                patch.object(retention, "time", private_module_time(retention, time=lambda: clock[0])):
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


def test_snapshot_backlog_counts_successors_newer_than_verified_copy():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        _rereview_snapshot_files(directory, SNAPSHOT_COUNT)
        def finish(path, _lease):
            retention._execute_full_snapshot_attempt(path)
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch("spendguard.store.configuration.config_store._cfg_get", side_effect=_rereview_snapshot_settings):
            retention.retain_verified_full_snapshots(directory, _start_verifier=finish)
            successor = directory / "spend-20260201T000000Z-successor.db"
            with sqlite3.connect(successor) as connection:
                connection.execute("CREATE TABLE spend_events (id INTEGER)")
            result = retention.retain_verified_full_snapshots(directory, _start_verifier=finish)
            assert successor.exists()
            assert (directory / f"spend-202601{SNAPSHOT_COUNT:02d}T000000Z-fixture.db").exists()
            assert not (directory / f"spend-202601{SNAPSHOT_COUNT - 1:02d}T000000Z-fixture.db").exists()
            assert result["prunable_backlog"] == SNAPSHOT_COUNT + 1 - REMOVAL_LIMIT - 1


def test_snapshot_nonpositive_removal_config_is_rejected():
    from spendguard.platform.setup import set_declared_configuration_value

    with tempfile.TemporaryDirectory() as temporary, \
            patch("spendguard.config.CONFIG_JSON", Path(temporary) / "config.json"):
        for invalid in ("0", "-1"):
            assert set_declared_configuration_value("advisor.full_snapshot_removals_per_tick", invalid) == 2


def test_snapshot_nonpositive_existing_removal_config_defers():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        _rereview_snapshot_files(directory, SNAPSHOT_COUNT)
        def finish(path, _lease):
            retention._execute_full_snapshot_attempt(path)
        def invalid_settings(section, key, default):
            return 0 if key == "full_snapshot_removals_per_tick" else _rereview_snapshot_settings(section, key, default)
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch("spendguard.store.configuration.config_store._cfg_get", side_effect=invalid_settings):
            retention.retain_verified_full_snapshots(directory, _start_verifier=finish)
            for _ in range(DEFERRAL_LIMIT):
                result = retention.retain_verified_full_snapshots(directory, _start_verifier=finish)
                assert result["status"] == "deferred" and result["removed"] == 0
                lane_queue.record_background_maintenance_outcome("full_snapshot_retention", result, 0)
            assert retention.snapshot_retention_deferral_health(INITIAL_TIME)["status"] == "RED"


def test_snapshot_pruning_defers_when_identity_check_exhausts_deadline():
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary) / "snapshots"
        _rereview_snapshot_files(directory, 2)
        candidates = sorted(directory.iterdir(), reverse=True)
        clock = [0.0]
        def identity_after_deadline(path):
            clock[0] = 2.0
            return str(path)
        with patch.object(retention, "time", private_module_time(retention, monotonic=lambda: clock[0])), \
                patch.object(retention, "_full_snapshot_identity", side_effect=identity_after_deadline):
            result = retention._prune_verified_full_snapshot_candidates(candidates, candidates[0], str(candidates[0]), 1.0)
        assert result["status"] == "deferred" and result["removed"] == 0
        assert candidates[1].exists()


def test_snapshot_scan_checks_deadline_during_sort_key_collection():
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary) / "snapshots"
        _rereview_snapshot_files(directory, 2)
        readings = iter([0.0, 0.0, 2.0, 2.0, 2.0])
        with patch.object(retention, "time", private_module_time(retention, monotonic=lambda: next(readings, 2.0))):
            try:
                retention.collect_full_snapshot_candidates(directory, 1.0)
            except TimeoutError:
                return
        raise AssertionError("sort keys were gathered after the deadline")


def test_snapshot_zero_progress_with_outstanding_backlog_defers():
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary) / "snapshots"
        _rereview_snapshot_files(directory, 2)
        candidates = sorted(directory.iterdir(), reverse=True)
        result = retention._prune_verified_full_snapshot_candidates(candidates, candidates[-1], [], float("inf"))
        assert result["status"] == "deferred" and result["prunable_backlog"] == 1


def test_snapshot_verifier_not_started_after_scheduling_deadline():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        _rereview_snapshot_files(directory, 2)
        clock = [0.0]
        started = []
        def consume_budget(*_args, **_kwargs):
            clock[0] = 2.0
            return 1.0
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch.object(retention, "time", private_module_time(retention, monotonic=lambda: clock[0])), \
                patch.object(retention, "_full_snapshot_attempt_budget", side_effect=consume_budget):
            result = retention.retain_verified_full_snapshots(
                directory, deadline_at=1.0, _start_verifier=lambda *_args: started.append(True))
        assert result["status"] == "deferred" and not started


def test_snapshot_deferred_verification_reports_current_backlog():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        _rereview_snapshot_files(directory, SNAPSHOT_COUNT)
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch.object(retention, "acquire_background_owner_file_lock", return_value=None):
            result = retention.retain_verified_full_snapshots(directory)
        assert result["status"] == "deferred"
        assert result["prunable_backlog"] == SNAPSHOT_COUNT - 1


if __name__ == "__main__":
    test_snapshot_verifier_error_published_through_retry_and_recovery()
    test_snapshot_verifier_error_published_through_retry_and_recovery(RETRY_INITIAL_SECONDS)
    test_snapshot_deferred_verification_reports_current_backlog()
    test_snapshot_verifier_not_started_after_scheduling_deadline()
    test_snapshot_pruning_defers_when_identity_check_exhausts_deadline()
    test_snapshot_scan_checks_deadline_during_sort_key_collection()
    test_snapshot_zero_progress_with_outstanding_backlog_defers()
    test_snapshot_backlog_counts_successors_newer_than_verified_copy()
    test_snapshot_nonpositive_removal_config_is_rejected()
    test_snapshot_nonpositive_existing_removal_config_defers()
    test_transient_snapshot_error_retries_after_backoff_and_recovers()
    test_snapshot_integrity_failure_sticks_to_unchanged_identity()
    test_snapshot_prune_limit_reports_older_backlog()
    test_snapshot_backlog_health_tracks_growth_and_limit()
    print("OK snapshot retry and backlog rereview")
