"""Snapshot verification preserves the last sound copy across concurrent changes."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-snapshot-rereview-")

import builtins
import os
import stat
import sqlite3
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.platform import full_snapshot_retention as retention

FRACTIONAL_SNAPSHOT_INITIAL = 0.5
FRACTIONAL_SNAPSHOT_MAXIMUM = 0.75
FRACTIONAL_SNAPSHOT_GROWTH = 1.5
FRACTIONAL_SNAPSHOT_INTEGER_CALL_BUDGET = 1
FRACTIONAL_SNAPSHOT_PRIOR_BUDGET = 0.25
FRACTIONAL_SNAPSHOT_GROWN_BUDGET = 0.375
FRACTIONAL_SNAPSHOT_CAPPED_PRIOR_BUDGET = 0.6


def test_snapshot_live_wal_never_authorizes_pruning():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        snapshots = home / "snapshots"
        snapshots.mkdir()
        older = snapshots / "spend-20260101T000000Z-old.db"
        newer = snapshots / "spend-20260102T000000Z-new.db"
        for path in (older, newer):
            with sqlite3.connect(path) as connection:
                connection.execute("CREATE TABLE spend_events (id INTEGER)")
        with sqlite3.connect(newer) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
        def finish(state_path, _lease):
            retention._execute_full_snapshot_attempt(state_path)
        with patch("spendguard.store.configuration.home_dir", return_value=home):
            retention.retain_verified_full_snapshots(snapshots, _start_verifier=finish)
            writer = sqlite3.connect(newer)
            try:
                writer.execute("DROP TABLE spend_events")
                writer.commit()
                result = retention.retain_verified_full_snapshots(snapshots, _start_verifier=finish)
                assert result["removed"] == 0 and older.exists()
            finally:
                writer.close()


def test_snapshot_budget_grows_across_successor_identities():
    identity = ["snapshot", 0, 0, 0, 0, 0, 0, 4096, 0, 0]
    previous = {"identity": identity, "outcome": "interrupted", "budget_seconds": 32.0}
    successor = list(identity)
    successor[0] = "successor"
    with patch("spendguard.store.configuration.advisor_float", side_effect=lambda _name, default: default):
        budget = retention._full_snapshot_attempt_budget([previous], successor, 32.0)
    assert budget > previous["budget_seconds"]



def test_snapshot_verification_budget_survives_repeated_successors():
    from test_scheduled_snapshot_retention import (
        _make_verification_snapshots, _run_metered_snapshot_attempt,
        _snapshot_attempts, _snapshot_test_settings, MAXIMUM_ATTEMPTS,
    )

    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        older, newest = _make_verification_snapshots(directory)
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch("spendguard.store.configuration.advisor_float", side_effect=_snapshot_test_settings):
            for number in range(MAXIMUM_ATTEMPTS):
                retention.retain_verified_full_snapshots(directory, _start_verifier=_run_metered_snapshot_attempt)
                attempt = _snapshot_attempts(home)[-1]
                if attempt["outcome"] == "ok":
                    break
                assert attempt["outcome"] == "interrupted" and older.exists()
                successor = directory / f"spend-202701{number + 1:02d}T000000Z-new.db"
                shutil.copyfile(newest, successor)
                newest = successor
            else:
                raise AssertionError("verification budget restarted for every successor")
            assert retention.retain_verified_full_snapshots(directory)["removed"] == 1


def test_snapshot_check_excludes_concurrent_sqlite_writer():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        directory.mkdir()
        for name in ("spend-20260101T000000Z-old.db", "spend-20260102T000000Z-new.db"):
            with sqlite3.connect(directory / name) as connection:
                connection.execute("CREATE TABLE spend_events (id INTEGER)")
        def verify_with_writer(state_path, _lease):
            def check(path, _deadline):
                with sqlite3.connect(path, timeout=0) as writer:
                    try:
                        writer.execute("DROP TABLE spend_events")
                    except sqlite3.OperationalError:
                        return
                    raise AssertionError("concurrent writer changed snapshot during verification")
            retention._execute_full_snapshot_attempt(state_path, checker=check)
        with patch("spendguard.store.configuration.home_dir", return_value=home):
            retention.retain_verified_full_snapshots(directory, _start_verifier=verify_with_writer)
            state = retention._read_full_snapshot_verification(home / retention.FULL_SNAPSHOT_VERIFICATION_STATE)
            assert state["attempts"][-1]["outcome"] == "ok", state


def test_snapshot_budget_retains_latest_host_evidence_with_prior_identity_attempt():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        directory.mkdir()
        for name in ("spend-20260101T000000Z-old.db", "spend-20260102T000000Z-new.db"):
            with sqlite3.connect(directory / name) as connection:
                connection.execute("CREATE TABLE spend_events (id INTEGER)")
        identity = retention._full_snapshot_identity(directory / "spend-20260102T000000Z-new.db")
        old_attempt = {"identity": identity, "outcome": "interrupted", "budget_seconds": 32.0}
        latest_attempt = {"identity": ["different"], "outcome": "interrupted", "budget_seconds": 128.0}
        state = {"attempts": [latest_attempt], "completed_bytes": 0, "completed_seconds": 0.0}
        captured = []
        def capture_attempt(path, _lease):
            captured.append(retention._read_full_snapshot_verification(path)["attempts"][-1])
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch.object(retention, "_read_full_snapshot_verification", return_value=state), \
                patch.object(retention, "_last_full_snapshot_attempt", return_value=old_attempt), \
                patch.object(retention, "_write_full_snapshot_verification"), \
                patch("spendguard.store.configuration.advisor_float", side_effect=lambda _key, default: default):
            retention.retain_verified_full_snapshots(directory, _start_verifier=capture_attempt)
        assert captured[-1]["budget_seconds"] > latest_attempt["budget_seconds"]


def test_snapshot_verification_lease_is_private():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        directory.mkdir()
        for name in ("spend-20260101T000000Z-old.db", "spend-20260102T000000Z-new.db"):
            with sqlite3.connect(directory / name) as connection:
                connection.execute("CREATE TABLE spend_events (id INTEGER)")
        old_umask = os.umask(0)
        try:
            with patch("spendguard.store.configuration.home_dir", return_value=home):
                retention.retain_verified_full_snapshots(directory, _start_verifier=lambda *_args: None)
            assert stat.S_IMODE((home / retention.FULL_SNAPSHOT_VERIFICATION_LEASE).stat().st_mode) == 0o600
        finally:
            os.umask(old_umask)

def test_snapshot_no_directory_does_not_require_fcntl():
    original_import = builtins.__import__
    def without_fcntl(name, *args, **kwargs):
        if name == "fcntl":
            raise ImportError("unavailable")
        return original_import(name, *args, **kwargs)
    with tempfile.TemporaryDirectory() as temporary, patch("builtins.__import__", side_effect=without_fcntl):
        assert retention.retain_verified_full_snapshots(Path(temporary) / "absent") == {"removed": 0}


def test_snapshot_fractional_settings_with_integer_api_budget():
    from test_scheduled_snapshot_retention import _make_verification_snapshots

    settings = {"full_snapshot_verify_initial_seconds": FRACTIONAL_SNAPSHOT_INITIAL,
                "full_snapshot_verify_max_seconds": FRACTIONAL_SNAPSHOT_MAXIMUM,
                "full_snapshot_verify_growth": FRACTIONAL_SNAPSHOT_GROWTH}
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        _make_verification_snapshots(directory)
        with patch("spendguard.store.configuration.home_dir", return_value=home), \
                patch("spendguard.store.configuration.config_store._cfg_get",
                      side_effect=lambda _section, key, default: settings.get(key, default)):
            result = retention.retain_verified_full_snapshots(directory, budget_seconds=FRACTIONAL_SNAPSHOT_INTEGER_CALL_BUDGET,
                                                               _start_verifier=lambda *_args: None)
            state = retention._read_full_snapshot_verification(home / retention.FULL_SNAPSHOT_VERIFICATION_STATE)
            assert result["status"] == "deferred"
            assert state["attempts"][-1]["budget_seconds"] == FRACTIONAL_SNAPSHOT_INITIAL
            identity = state["attempts"][-1]["identity"]
            assert retention._full_snapshot_attempt_budget([], identity, FRACTIONAL_SNAPSHOT_INTEGER_CALL_BUDGET,
                                                           interrupted_budget=FRACTIONAL_SNAPSHOT_PRIOR_BUDGET) == FRACTIONAL_SNAPSHOT_GROWN_BUDGET
            assert retention._full_snapshot_attempt_budget([], identity, FRACTIONAL_SNAPSHOT_INTEGER_CALL_BUDGET,
                                                           interrupted_budget=FRACTIONAL_SNAPSHOT_CAPPED_PRIOR_BUDGET) == FRACTIONAL_SNAPSHOT_MAXIMUM


if __name__ == "__main__":
    test_snapshot_fractional_settings_with_integer_api_budget()
    test_snapshot_live_wal_never_authorizes_pruning()
    test_snapshot_budget_grows_across_successor_identities()
    test_snapshot_verification_budget_survives_repeated_successors()
    test_snapshot_check_excludes_concurrent_sqlite_writer()
    test_snapshot_budget_retains_latest_host_evidence_with_prior_identity_attempt()
    test_snapshot_verification_lease_is_private()
    test_snapshot_no_directory_does_not_require_fcntl()
    print("OK snapshot retention rereview")
