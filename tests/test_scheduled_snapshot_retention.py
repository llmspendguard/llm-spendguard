"""The background owner retains a verified full snapshot before pruning."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-snapshot-owner-")

import sqlite3
from pathlib import Path
from spendguard.manage.admission import budget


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


if __name__ == "__main__":
    test_scheduled_snapshot_retention_verified_successor()
    test_snapshot_creation_never_prunes_unverified_successor()
    print("OK scheduled snapshot retention")
