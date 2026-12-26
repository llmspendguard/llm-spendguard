"""Full checks run separately and retain old copies until verification succeeds."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-snapshot-owner-")

import json
import os
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from _private_module_time import private_module_time

import pytest

from spendguard.manage.admission import budget
from spendguard.platform import full_snapshot_retention as retention

SYNTHETIC_TABLE_COUNT = 20
SYNTHETIC_ROWS_PER_TABLE = 100
INITIAL_BUDGET = 32.0
MAXIMUM_BUDGET = 65536.0
BUDGET_GROWTH = 2.0
MAXIMUM_ATTEMPTS = 20
IMMEDIATE_CHECK_ELAPSED = 1.0


def _make_verification_snapshots(directory):
    directory.mkdir()
    older = directory / "spend-20260101T000000Z-old.db"
    newer = directory / "spend-20260102T000000Z-new.db"
    with sqlite3.connect(older) as connection:
        connection.execute("CREATE TABLE spend_events (id INTEGER)")
    with sqlite3.connect(newer) as connection:
        connection.execute("CREATE TABLE spend_events (id INTEGER)")
        for index in range(SYNTHETIC_TABLE_COUNT):
            table = f"verification_table_{index}"
            connection.execute(f"CREATE TABLE {table} (id INTEGER)")
            connection.executemany(f"INSERT INTO {table} VALUES (?)",
                                   ((value,) for value in range(SYNTHETIC_ROWS_PER_TABLE)))
    return older, newer


def _snapshot_test_settings(name, default):
    return {"full_snapshot_verify_initial_seconds": INITIAL_BUDGET,
            "full_snapshot_verify_max_seconds": MAXIMUM_BUDGET,
            "full_snapshot_verify_growth": BUDGET_GROWTH}.get(name, default)


def _run_metered_snapshot_attempt(state_path, _lease):
    """Charge real SQLite progress callbacks against an injected clock; never sleep."""
    clock = [0.0]
    original_connect = sqlite3.connect

    class MeteredSnapshotConnection:
        def __init__(self, *args, **kwargs):
            self.connection = original_connect(*args, **kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.connection.close()

        def set_progress_handler(self, handler, _operations):
            def charge_progress():
                clock[0] += 1
                return handler()
            self.connection.set_progress_handler(charge_progress, 1)

        def execute(self, *args, **kwargs):
            return self.connection.execute(*args, **kwargs)

    with patch.object(sqlite3, "connect", side_effect=MeteredSnapshotConnection), \
            patch.object(retention, "time", private_module_time(retention, monotonic=lambda: clock[0])):
        retention._execute_full_snapshot_attempt(state_path, monotonic=lambda: clock[0])


def _run_immediate_snapshot_attempt(state_path, _lease):
    clock = iter((0.0, IMMEDIATE_CHECK_ELAPSED))
    def monotonic():
        return next(clock, IMMEDIATE_CHECK_ELAPSED)
    with patch.object(retention, "time", private_module_time(retention, monotonic=monotonic)):
        retention._execute_full_snapshot_attempt(state_path, monotonic=monotonic)


def _snapshot_attempts(home):
    with sqlite3.connect(home / retention.FULL_SNAPSHOT_VERIFICATION_STATE) as connection:
        rows = connection.execute("SELECT attempt FROM snapshot_attempt_history ORDER BY sequence").fetchall()
    return [json.loads(row[0]) for row in rows]


def test_snapshot_verification_completes_after_budget_growth():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        older, newer = _make_verification_snapshots(directory)
        retry_clock = [0.0]
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch("spendguard.store.configuration.advisor_float", side_effect=_snapshot_test_settings), \
                patch.object(retention, "time", private_module_time(retention, time=lambda: retry_clock[0])):
            for _ in range(MAXIMUM_ATTEMPTS):
                outcome = budget.retain_verified_full_snapshots(directory, _start_verifier=_run_metered_snapshot_attempt)
                attempts = _snapshot_attempts(home)
                if outcome.get("status") != "deferred":
                    break
                assert older.exists(), "no copy may be pruned before a completed check is consumed"
                retry_clock[0] += retention.FULL_SNAPSHOT_RETRY_MAX_SECONDS
            else:
                raise AssertionError("verification never completed despite increasing budgets")
        assert outcome["removed"] == 1 and not older.exists() and newer.exists()
        assert len(attempts) > 1 and attempts[-1]["outcome"] == "ok"
        assert all(attempt["outcome"] == "interrupted" for attempt in attempts[:-1])
        assert all(a["elapsed_seconds"] > 0 for a in attempts)
        budgets = [attempt["budget_seconds"] for attempt in attempts]
        assert all(later > earlier for earlier, later in zip(budgets, budgets[1:]))
        assert all(value <= MAXIMUM_BUDGET for value in budgets)


def test_snapshot_verification_restarts_after_successor_identity_changes():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        older, newer = _make_verification_snapshots(directory)
        with patch("spendguard.store.configuration.home_dir", return_value=home):
            first = budget.retain_verified_full_snapshots(directory, _start_verifier=_run_immediate_snapshot_attempt)
            assert first["status"] == "deferred" and older.exists()
            previous_identity = _snapshot_attempts(home)[-1]["identity"]
            with sqlite3.connect(newer) as connection:
                connection.execute("INSERT INTO spend_events VALUES (?)", (1,))
            second = budget.retain_verified_full_snapshots(directory, _start_verifier=_run_immediate_snapshot_attempt)
            assert second["status"] == "deferred" and older.exists()
            assert _snapshot_attempts(home)[-1]["identity"] != previous_identity
            result = budget.retain_verified_full_snapshots(directory, _start_verifier=_run_immediate_snapshot_attempt)
            assert result["removed"] == 1, (result, _snapshot_attempts(home), retention._full_snapshot_identity(newer))
            assert not older.exists() and newer.exists()


def test_snapshot_lease_prevents_concurrent_verifications():
    if os.name == "nt":
        return  # Detached descriptor inheritance is a POSIX protocol.
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        older, _ = _make_verification_snapshots(directory)
        original_popen = subprocess.Popen
        children = []
        release_read, release_write = os.pipe()

        def capture_child(*args, **kwargs):
            command = args[0]
            # The test pipe holds the detached process until the competing tick;
            # production's descriptor list still controls lease inheritance.
            bootstrap = ("import os, runpy, sys; "
                         "os.read(int(sys.argv[1]), 1); "
                         "sys.argv = sys.argv[2:]; "
                         "runpy.run_module(sys.argv[0], run_name='__main__', alter_sys=True)")
            kwargs["pass_fds"] = (*kwargs.get("pass_fds", ()), release_read)
            child = original_popen([command[0], "-c", bootstrap, str(release_read), *command[2:]], **kwargs)
            children.append(child)
            return child

        try:
            with patch("spendguard.store.configuration.home_dir", return_value=home), \
                    patch.object(subprocess, "Popen", side_effect=capture_child):
                scheduled = budget.retain_verified_full_snapshots(directory)
                assert scheduled["status"] == "deferred"
                assert scheduled["reason"] == "verification scheduled"
                assert len(children) == 1 and children[0].poll() is None
                competing = budget.retain_verified_full_snapshots(directory)
                assert competing["status"] == "deferred"
                assert competing["reason"] == "verification running"
                assert older.exists() and len(children) == 1
        finally:
            os.close(release_write)
            os.close(release_read)
            for child in children:
                try:
                    child.wait(timeout=MAXIMUM_ATTEMPTS)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
        assert all(child.returncode == 0 for child in children)
        with patch("spendguard.store.configuration.home_dir", return_value=home):
            assert budget.retain_verified_full_snapshots(directory, _start_verifier=_run_immediate_snapshot_attempt)["removed"] == 1


def test_snapshot_initial_budget_uses_completed_throughput():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        _, newer = _make_verification_snapshots(directory)
        identity = retention._full_snapshot_identity(newer)
        elapsed = INITIAL_BUDGET / BUDGET_GROWTH
        completed = [{"identity": identity, "outcome": "ok", "elapsed_seconds": elapsed}]
        new_identity = list(identity)
        new_identity[7] *= BUDGET_GROWTH
        with patch("spendguard.store.configuration.advisor_float", side_effect=_snapshot_test_settings):
            measured = retention._full_snapshot_attempt_budget(completed, new_identity, INITIAL_BUDGET)
        assert measured == elapsed * BUDGET_GROWTH * BUDGET_GROWTH


def test_snapshot_attempt_history_is_indexed_and_transactional():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        _, newer = _make_verification_snapshots(directory)
        state_path = home / retention.FULL_SNAPSHOT_VERIFICATION_STATE
        identity = retention._full_snapshot_identity(newer)
        state = {"attempts": [], "completed_bytes": 0, "completed_seconds": 0.0}
        for number in range(SYNTHETIC_TABLE_COUNT):
            state["attempts"] = [{"identity": identity, "outcome": "running", "started_at": number,
                                  "budget_seconds": INITIAL_BUDGET}]
            retention._write_full_snapshot_verification(state_path, state)
            state["attempts"][-1].update(outcome="interrupted", elapsed_seconds=INITIAL_BUDGET)
            retention._write_full_snapshot_verification(state_path, state)
        assert len(_snapshot_attempts(home)) == SYNTHETIC_TABLE_COUNT
        assert len(retention._read_full_snapshot_verification(state_path)["attempts"]) == 1
        with sqlite3.connect(state_path) as connection:
            plan = connection.execute(
                "EXPLAIN QUERY PLAN SELECT attempt FROM snapshot_attempt_history "
                "WHERE identity = ? ORDER BY sequence DESC LIMIT 1", (json.dumps(identity),),
            ).fetchall()
            assert any("snapshot_attempt_identity" in row[-1] for row in plan)
        state["attempts"] = [{"identity": identity, "outcome": "running", "started_at": SYNTHETIC_TABLE_COUNT,
                              "budget_seconds": INITIAL_BUDGET}]
        retention._write_full_snapshot_verification(state_path, state)
        with sqlite3.connect(state_path) as connection:
            connection.execute("CREATE TRIGGER fail_snapshot_publish BEFORE INSERT ON snapshot_current "
                               "BEGIN SELECT RAISE(ABORT, 'injected publish failure'); END")
        state["attempts"][-1].update(outcome="ok", elapsed_seconds=INITIAL_BUDGET)
        try:
            retention._write_full_snapshot_verification(state_path, state)
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("injected transaction failure did not abort")
        assert len(_snapshot_attempts(home)) == SYNTHETIC_TABLE_COUNT
        assert retention._read_full_snapshot_verification(state_path)["attempts"][-1]["outcome"] == "running"
        with sqlite3.connect(state_path) as connection:
            connection.execute("DROP TRIGGER fail_snapshot_publish")
        state = retention._read_full_snapshot_verification(state_path)
        state["attempts"][-1].update(outcome="ok", elapsed_seconds=INITIAL_BUDGET)
        retention._write_full_snapshot_verification(state_path, state)
        assert len(_snapshot_attempts(home)) == SYNTHETIC_TABLE_COUNT + 1
        assert retention._read_full_snapshot_verification(state_path)["completed_bytes"] == identity[7]


def test_scheduled_snapshot_retention_verified_successor():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        directory.mkdir()
        older = directory / "spend-20260101T000000Z-old.db"
        newer = directory / "spend-20260102T000000Z-new.db"
        with sqlite3.connect(older) as connection:
            connection.execute("CREATE TABLE spend_events (id INTEGER)")
        (directory / "consistent").mkdir()
        with patch("spendguard.store.configuration.home_dir", return_value=home):
            assert budget.retain_verified_full_snapshots(directory)["removed"] == 0
            newer.write_bytes(b"incomplete")
            assert budget.retain_verified_full_snapshots(directory, _start_verifier=_run_immediate_snapshot_attempt)["status"] == "deferred"
            assert _snapshot_attempts(home)[-1]["outcome"] == "integrity_failure"
            assert older.exists() and newer.exists()
            try:
                budget.retain_verified_full_snapshots(directory)
            except RuntimeError as error:
                assert "full snapshot verification failed" in str(error)
            else:
                raise AssertionError("corrupt snapshot was deferred instead of failing")
            from spendguard.manage.token_operations import lane_queue
            original_recorded = lane_queue.run_recorded_background_maintenance

            def run_snapshot_only(name, operation, **kwargs):
                if name == "full_snapshot_retention":
                    return original_recorded(name, operation, **kwargs)
                return {}

            with patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
                    patch.object(lane_queue, "_release_drain_lock"), \
                    patch.object(lane_queue, "maintain_ledger_space_report"), \
                    patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_snapshot_only):
                errors = lane_queue.run_queue_background_maintenance(deadline_at=time.monotonic() + MAXIMUM_BUDGET)
            recorded = lane_queue.read_background_maintenance_status()["latest"]["full_snapshot_retention"]
            assert len(errors) == 1 and errors[0] == recorded["error"]
            assert errors[0]["class"] == "RuntimeError"
            assert "full snapshot verification failed" in errors[0]["message"]
            newer.unlink()
            with sqlite3.connect(newer) as connection:
                connection.execute("CREATE TABLE spend_events (id INTEGER)")
            assert budget.retain_verified_full_snapshots(directory, _start_verifier=_run_immediate_snapshot_attempt)["status"] == "deferred"
            assert older.exists()
            assert budget.retain_verified_full_snapshots(directory, _start_verifier=_run_immediate_snapshot_attempt)["removed"] == 1
            assert not older.exists() and newer.exists() and (directory / "consistent").is_dir()


def test_snapshot_creation_never_prunes_unverified_successor():
    from spendguard.platform import platform_accessors
    from spendguard.manage.admission import disk_guard

    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary) / "snapshots"
        directory.mkdir()
        older = directory / "spend-20260101T000000Z-old.db"
        source = directory.parent / "source.db"
        with sqlite3.connect(older) as connection:
            connection.execute("CREATE TABLE spend_events (id INTEGER)")
        with sqlite3.connect(source) as connection:
            connection.execute("CREATE TABLE unrelated (id INTEGER)")
        with (patch.object(budget.config, "db_path", return_value=source),
              patch.object(platform_accessors, "resolve_mark_distribution_ephemeral_dir", return_value=directory),
              patch.object(disk_guard, "require_disk_space")):
            created = budget.snapshot(force=True, keep=1)
        assert created and Path(created).exists()
        assert older.exists(), "creation deleted the prior snapshot without verifying its successor"


def test_snapshot_corruption_guard_rejects_deferral_mutation():
    original = budget.retain_verified_full_snapshots

    def defer_integrity_failure(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        except RuntimeError as error:
            if "full snapshot verification failed" not in str(error):
                raise
            return {"status": "deferred", "reason": str(error), "removed": 0}

    with patch.object(budget, "retain_verified_full_snapshots", side_effect=defer_integrity_failure):
        with pytest.raises(AssertionError):
            test_scheduled_snapshot_retention_verified_successor()


if __name__ == "__main__":
    test_snapshot_verification_completes_after_budget_growth()
    test_snapshot_verification_restarts_after_successor_identity_changes()
    test_snapshot_lease_prevents_concurrent_verifications()
    test_snapshot_initial_budget_uses_completed_throughput()
    test_snapshot_attempt_history_is_indexed_and_transactional()
    test_scheduled_snapshot_retention_verified_successor()
    test_snapshot_creation_never_prunes_unverified_successor()
    test_snapshot_corruption_guard_rejects_deferral_mutation()
    print("OK scheduled snapshot retention")
