"""Guard SQLite's bounded, same-process deferred-close behavior in WAL mode."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-sqlite-deferred-close-parking-")

import errno
import fcntl
import resource
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from _runner_budget_calibration import scaled_test_hang_guard_seconds


PARKING_BURST_CONNECTIONS = 6
PARKING_DATABASE_NAME = "parking.sqlite"
PARKING_TABLE_NAME = "parking_probe"
PARKING_EXTERNAL_READER_FLAG = "--external-reader"
PARKING_READER_READY = "ready"
PARKING_QUERY = f"SELECT COUNT(*) FROM {PARKING_TABLE_NAME}"


def count_sqlite_parking_descriptors():
    soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    count = 0
    for descriptor in range(soft_limit):
        try:
            fcntl.fcntl(descriptor, fcntl.F_GETFD)
            count += 1
        except OSError as error:
            if error.errno != errno.EBADF:
                raise
    return count


def run_sqlite_parking_burst(path):
    connections = [sqlite3.connect(path) for _ in range(PARKING_BURST_CONNECTIONS)]
    try:
        for connection in connections:
            connection.execute(PARKING_QUERY).fetchone()
    finally:
        for connection in connections:
            connection.close()


def prepare_sqlite_parking_database(path):
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(f"CREATE TABLE IF NOT EXISTS {PARKING_TABLE_NAME}(value INTEGER)")
        connection.commit()
    finally:
        connection.close()


def hold_external_sqlite_parking_read(path):
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("BEGIN")
        connection.execute(PARKING_QUERY).fetchone()
        print(PARKING_READER_READY, flush=True)
        sys.stdin.readline()
    finally:
        connection.close()


def check_sqlite_deferred_close_parking():
    with tempfile.TemporaryDirectory() as home:
        path = Path(home) / PARKING_DATABASE_NAME
        prepare_sqlite_parking_database(path)

        baseline = count_sqlite_parking_descriptors()
        run_sqlite_parking_burst(path)
        assert count_sqlite_parking_descriptors() == baseline, "unpinned burst parked descriptors"

        pin = sqlite3.connect(path)
        try:
            pin.execute(PARKING_QUERY).fetchone()
            pinned_baseline = count_sqlite_parking_descriptors()
            run_sqlite_parking_burst(path)
            parked = count_sqlite_parking_descriptors()
            assert parked - pinned_baseline == PARKING_BURST_CONNECTIONS, (parked, pinned_baseline)
            run_sqlite_parking_burst(path)
            assert count_sqlite_parking_descriptors() == parked, "second burst grew parked set"
        finally:
            pin.close()

        reader = subprocess.Popen(
            [sys.executable, __file__, PARKING_EXTERNAL_READER_FLAG, str(path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            assert reader.stdout.readline().strip() == PARKING_READER_READY, "external reader did not start"
            external_baseline = count_sqlite_parking_descriptors()
            run_sqlite_parking_burst(path)
            assert count_sqlite_parking_descriptors() == external_baseline, "external reader parked descriptors"
        finally:
            reader.stdin.close()
            reader.wait(timeout=scaled_test_hang_guard_seconds())
            reader.stdout.close()
        assert reader.returncode == 0, reader.returncode
    print("[OK] SQLite deferred-close parking is same-process and bounded")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == PARKING_EXTERNAL_READER_FLAG:
        hold_external_sqlite_parking_read(Path(sys.argv[2]))
    else:
        check_sqlite_deferred_close_parking()
