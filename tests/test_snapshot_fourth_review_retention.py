"""Retention advances when a newer unverified snapshot appears every tick."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch
from spendguard.platform import full_snapshot_retention as retention


def test_snapshot_verified_successor_survives_new_arrivals():
    with tempfile.TemporaryDirectory() as temporary:
        home = Path(temporary)
        directory = home / "snapshots"
        directory.mkdir()
        def create(day):
            path = directory / f"spend-202601{day:02d}T000000Z-test.db"
            with sqlite3.connect(path) as connection:
                connection.execute("CREATE TABLE spend_events (id INTEGER)")
            return path
        oldest, verified = create(1), create(2)
        def finish(state_path, _lease):
            retention._execute_full_snapshot_attempt(state_path)
        with patch("spendguard.store.configuration.home_dir", return_value=home):
            assert retention.retain_verified_full_snapshots(directory, _start_verifier=finish)["status"] == "deferred"
            newest = create(3)
            result = retention.retain_verified_full_snapshots(directory, _start_verifier=finish)
            assert result["removed"] == 1 and not oldest.exists() and verified.exists() and newest.exists(), result


if __name__ == "__main__":
    test_snapshot_verified_successor_survives_new_arrivals()
