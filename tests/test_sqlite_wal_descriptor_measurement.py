"""Measure SQLite WAL descriptor accounting against two OS views."""

import os
import sqlite3
import tempfile
from pathlib import Path

import psutil

from spendguard.interface.mcp_fd_lifecycle import (
    MCP_LEDGER_AUXILIARY_SUFFIXES,
    PER_CONNECTION_LEDGER_FDS,
    SHARED_LEDGER_FDS,
)

SQLITE_MEASUREMENT_CONNECTION_COUNTS = (1, 2, 3)
SQLITE_MEASUREMENT_LEDGER_NAME = "measurement.db"
SQLITE_MEASUREMENT_FD_DIRECTORY = Path("/dev/fd")


def measure_sqlite_wal_descriptor_views(ledger_path):
    ledger_path = ledger_path.resolve()
    paths = (ledger_path, *(Path(str(ledger_path) + suffix).resolve() for suffix in MCP_LEDGER_AUXILIARY_SUFFIXES))
    identities = {(path.stat().st_dev, path.stat().st_ino) for path in paths}
    process_files = psutil.Process().open_files()
    psutil_count = sum(Path(item.path).resolve() in paths for item in process_files)
    fd_count = 0
    for entry in SQLITE_MEASUREMENT_FD_DIRECTORY.iterdir():
        try:
            stat = os.fstat(int(entry.name))
        except (OSError, ValueError):
            continue  # The directory enumeration descriptor may have closed.
        fd_count += (stat.st_dev, stat.st_ino) in identities
    return psutil_count, fd_count


def test_sqlite_wal_descriptor_constants():
    with tempfile.TemporaryDirectory() as directory:
        ledger_path = Path(directory) / SQLITE_MEASUREMENT_LEDGER_NAME
        connections = []
        measurements = []
        try:
            for count in SQLITE_MEASUREMENT_CONNECTION_COUNTS:
                connection = sqlite3.connect(ledger_path)
                connections.append(connection)
                assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
                connection.execute("CREATE TABLE IF NOT EXISTS measurement (value INTEGER)")
                connection.commit()
                expected = PER_CONNECTION_LEDGER_FDS * count + SHARED_LEDGER_FDS
                psutil_count, fd_count = measure_sqlite_wal_descriptor_views(ledger_path)
                measurements.append((count, psutil_count, fd_count, expected))
        finally:
            for connection in connections:
                connection.close()
        for count, psutil_count, fd_count, expected in measurements:
            assert fd_count == expected, (count, fd_count, expected)
            assert psutil_count == expected, (count, psutil_count, expected)


if __name__ == "__main__":
    test_sqlite_wal_descriptor_constants()
    print("SQLite WAL descriptor measurement passed")
