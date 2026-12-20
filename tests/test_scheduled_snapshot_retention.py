"""The background owner retains a verified full snapshot before pruning."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-snapshot-owner-")

import sqlite3
import tempfile
import time
from unittest.mock import patch
from pathlib import Path
from spendguard.manage.admission import budget
from spendguard.platform import full_snapshot_retention


def test_scheduled_snapshot_retention_verified_successor():
    directory = Path(__import__("os").environ["SPENDGUARD_HOME"]) / "snapshots"
    directory.mkdir(parents=True, exist_ok=True)
    older = directory / "spend-20260101T000000Z-old.db"
    newer = directory / "spend-20260102T000000Z-new.db"
    with sqlite3.connect(older) as connection:
        connection.execute("CREATE TABLE spend_events (id INTEGER)")
    (directory / "consistent").mkdir()
    assert budget.retain_verified_full_snapshots(directory)["removed"] == 0
    newer.write_bytes(b"incomplete")
    try:
        budget.retain_verified_full_snapshots(directory)
    except sqlite3.DatabaseError:
        pass
    assert older.exists() and newer.exists()
    newer.unlink()
    with sqlite3.connect(newer) as connection:
        connection.execute("CREATE TABLE spend_events (id INTEGER)")
    assert budget.retain_verified_full_snapshots(directory)["removed"] == 1
    assert not older.exists() and newer.exists() and (directory / "consistent").is_dir()


def test_snapshot_creation_never_prunes_unverified_successor():
    from unittest.mock import patch
    from spendguard.platform import platform_accessors
    from spendguard.manage.admission import disk_guard

    directory = Path(__import__("os").environ["SPENDGUARD_HOME"]) / "creation-snapshots"
    directory.mkdir(parents=True, exist_ok=True)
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


def test_snapshot_verification_interrupt_defers_and_preserves_copies():
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        older = directory / "spend-20260101T000000Z-old.db"
        newer = directory / "spend-20260102T000000Z-new.db"
        for snapshot in (older, newer):
            with sqlite3.connect(snapshot) as connection:
                connection.execute("CREATE TABLE spend_events (id INTEGER)")
        original_connect = sqlite3.connect
        clock = [0.0]

        class InterruptVerification:
            def __init__(self, *args, **kwargs):
                self.connection = original_connect(*args, **kwargs)

            def __enter__(self):
                def expire_verification():
                    clock[0] = full_snapshot_retention.FULL_SNAPSHOT_VERIFY_SECONDS + 1
                    return 1
                self.connection.set_progress_handler(expire_verification, 1)
                return self

            def __exit__(self, *args):
                self.connection.close()

            def set_progress_handler(self, _handler, _operations):
                pass

            def execute(self, statement):
                return self.connection.execute(statement)

        with patch.object(sqlite3, "connect", side_effect=InterruptVerification), \
                patch.object(time, "monotonic", side_effect=lambda: clock[0]):
            outcome = budget.retain_verified_full_snapshots(directory)
        assert outcome["status"] == "deferred"
        assert older.exists() and newer.exists()
        assert budget.retain_verified_full_snapshots(directory)["removed"] == 1
        assert not older.exists() and newer.exists()


def test_snapshot_default_budget_completes_check_exceeding_old_tick_limit():
    old_budget_seconds = 60.0
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        older = directory / "spend-20260101T000000Z-old.db"
        newer = directory / "spend-20260102T000000Z-new.db"
        for snapshot in (older, newer):
            with sqlite3.connect(snapshot) as connection:
                connection.execute("CREATE TABLE spend_events (id INTEGER)")
        original_connect = sqlite3.connect
        clock = [0.0]

        class SlowVerification:
            def __init__(self, *args, **kwargs):
                self.connection = original_connect(*args, **kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.connection.close()

            def set_progress_handler(self, handler, operations):
                self.connection.set_progress_handler(handler, operations)

            def execute(self, statement):
                result = self.connection.execute(statement)
                if statement == "PRAGMA quick_check":
                    clock[0] = old_budget_seconds + 1
                return result

        with patch.object(sqlite3, "connect", side_effect=SlowVerification), \
                patch.object(time, "monotonic", side_effect=lambda: clock[0]):
            outcome = budget.retain_verified_full_snapshots(directory)
        assert outcome["removed"] == 1
        assert not older.exists() and newer.exists()


if __name__ == "__main__":
    test_scheduled_snapshot_retention_verified_successor()
    test_snapshot_creation_never_prunes_unverified_successor()
    test_snapshot_verification_interrupt_defers_and_preserves_copies()
    test_snapshot_default_budget_completes_check_exceeding_old_tick_limit()
    print("OK scheduled snapshot retention")
