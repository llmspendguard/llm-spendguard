"""Exercise the public snapshot and JSON write paths independently."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-write-reduction-proof-")

import datetime
import inspect
import os
import sqlite3
import sys
import time
from pathlib import Path
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

from spendguard import budget, config
from spendguard.store.configuration.config_store import update_json

HOURS_PER_DAY = 24
SECONDS_PER_HOUR = 3600


def test_snapshot_throttles_true_down_hourly():
    config.HOME.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(config.db_path()) as connection:
        connection.execute("CREATE TABLE snapshot_probe (value INTEGER)")
    now = datetime.datetime.now(datetime.timezone.utc)
    start = time.time()
    with patch("datetime.datetime", wraps=datetime.datetime) as clock:
        clock.now.return_value = now
        first = budget.snapshot(reason="forced-proof", force=True, keep=HOURS_PER_DAY + 1)
        assert first
        os.utime(first, (start, start))
        observed = {first}
        for hour in range(1, HOURS_PER_DAY):
            clock.now.return_value = now + datetime.timedelta(hours=hour)
            budget._SNAPPED.discard("clear-true-down")
            with patch.object(budget, "time", private_module_time(
                    budget, time=Mock(return_value=start + hour * SECONDS_PER_HOUR))):
                observed.add(budget.snapshot_once("clear-true-down"))
        assert observed == {first}, observed


def test_update_json_rotates_without_copying():
    path = config.HOME / "atomic-proof.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    options = {"rotate_previous": True} if "rotate_previous" in inspect.signature(update_json).parameters else {}
    update_json(path, lambda _: {"value": 1}, **options)
    previous_inode = path.stat().st_ino
    copied = []
    original_read = Path.read_bytes
    original_write = Path.write_bytes

    def record_read_bytes(source):
        copied.append("read")
        return original_read(source)

    def record_write_bytes(destination, data):
        copied.append("write")
        return original_write(destination, data)

    with patch.object(Path, "read_bytes", record_read_bytes), patch.object(Path, "write_bytes", record_write_bytes):
        update_json(path, lambda _: {"value": 2}, **options)
    assert not copied, f"old bytes were copied: {copied}"
    assert Path(str(path) + "~").stat().st_ino == previous_inode


if __name__ == "__main__":
    checks = (test_snapshot_throttles_true_down_hourly, test_update_json_rotates_without_copying)
    for check in checks:
        if len(sys.argv) == 1 or check.__name__ in sys.argv[1:]:
            check()
            print(f"OK {check.__name__}")
