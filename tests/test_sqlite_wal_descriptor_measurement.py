"""Measure SQLite WAL descriptor accounting against two OS views."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-sqlite-wal-descriptor-measurement-")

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


def test_sqlite_wal_deferred_close_descriptors():
    """A read lock retains one database fd for each simultaneously closed handle."""
    with tempfile.TemporaryDirectory() as directory:
        ledger_path = Path(directory) / SQLITE_MEASUREMENT_LEDGER_NAME
        reader = sqlite3.connect(ledger_path)
        connections = []
        try:
            reader.execute("PRAGMA journal_mode=WAL")
            reader.execute("CREATE TABLE measurement (value INTEGER)")
            reader.commit()
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM measurement").fetchall()
            for _ in SQLITE_MEASUREMENT_CONNECTION_COUNTS:
                connection = sqlite3.connect(ledger_path)
                connection.execute("SELECT * FROM measurement").fetchall()
                connections.append(connection)
            for connection in connections:
                connection.close()
            psutil_count, fd_count = measure_sqlite_wal_descriptor_views(ledger_path)
            expected = PER_CONNECTION_LEDGER_FDS + SHARED_LEDGER_FDS + len(connections)
            assert fd_count == expected, (fd_count, expected)
            assert psutil_count == expected, (psutil_count, expected)
            print(f"deferred-close descriptors: {fd_count - PER_CONNECTION_LEDGER_FDS - SHARED_LEDGER_FDS}")
        finally:
            for connection in connections:
                connection.close()
            reader.close()


def test_sqlite_deferred_close_lifecycle():
    """Measure idle parking, reuse and release while checking the bound."""
    with tempfile.TemporaryDirectory() as directory:
        ledger_path = Path(directory) / SQLITE_MEASUREMENT_LEDGER_NAME
        reader = sqlite3.connect(ledger_path)
        handles = []
        high_water = 1
        observations = []
        identities = {}

        def file_counts():
            counts = dict.fromkeys(identities.values(), 0)
            for entry in SQLITE_MEASUREMENT_FD_DIRECTORY.iterdir():
                try:
                    stat = os.fstat(int(entry.name))
                except (OSError, ValueError):
                    continue  # The enumeration descriptor may have closed.
                name = identities.get((stat.st_dev, stat.st_ino))
                if name is not None:
                    counts[name] += 1
            return counts

        def snapshot(label):
            live = len(handles) + 1
            _, total = measure_sqlite_wal_descriptor_views(ledger_path)
            bound = PER_CONNECTION_LEDGER_FDS * live + high_water - live + SHARED_LEDGER_FDS
            observations.append((label, live, high_water, total, bound))
            return total

        try:
            reader.execute("PRAGMA journal_mode=WAL")
            reader.execute("CREATE TABLE measurement (value INTEGER)")
            reader.commit()
            paths = (ledger_path, *(Path(str(ledger_path) + suffix) for suffix in MCP_LEDGER_AUXILIARY_SUFFIXES))
            for path in paths:
                stat = path.stat()
                identities[(stat.st_dev, stat.st_ino)] = path.name
            before_files = file_counts()
            idle_before = snapshot("idle baseline")
            idle = sqlite3.connect(ledger_path)
            idle.execute("SELECT * FROM measurement").fetchall()
            handles.append(idle)
            high_water = max(high_water, len(handles) + 1)
            snapshot("idle open")
            handles.pop().close()
            idle_after = snapshot("idle closed")
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM measurement").fetchall()
            for _ in SQLITE_MEASUREMENT_CONNECTION_COUNTS:
                connection = sqlite3.connect(ledger_path)
                connection.execute("SELECT * FROM measurement").fetchall()
                handles.append(connection)
                high_water = max(high_water, len(handles) + 1)
                snapshot("read open")
            while handles:
                handles.pop().close()
                snapshot("read close")
            parked = snapshot("parked")
            parked_files = file_counts()
            reopened = sqlite3.connect(ledger_path)
            handles.append(reopened)
            reused = snapshot("reopened before WAL access")
            reopened.execute("SELECT * FROM measurement").fetchall()
            accessed = snapshot("reopened after WAL access")
            handles.pop().close()
            snapshot("reclosed")
        finally:
            for connection in handles:
                connection.close()
            reader.close()
        remaining = file_counts()
        increments = {name: parked_files[name] - before_files[name] for name in before_files}
        print(f"[OK] parked by file: {increments}")
        assert increments[ledger_path.name] == len(SQLITE_MEASUREMENT_CONNECTION_COUNTS)
        assert all(value == 0 for name, value in increments.items() if name != ledger_path.name)
        print(f"[OK] idle parking: before={idle_before}, after={idle_after}")
        assert idle_after - idle_before == 1
        print(f"[OK] reuse: parked={parked}, reopened={reused}, after WAL access={accessed}")
        assert reused == parked and accessed == parked + 1
        print(f"[OK] release: remaining descriptors={remaining}")
        assert sum(remaining.values()) == 0
        for observation in observations:
            assert observation[3] <= observation[4], observation
        print(f"[OK] high-water bound: {len(observations)} observations")


if __name__ == "__main__":
    test_sqlite_wal_descriptor_constants()
    test_sqlite_wal_deferred_close_descriptors()
    test_sqlite_deferred_close_lifecycle()
    print("SQLite WAL descriptor measurement passed")
