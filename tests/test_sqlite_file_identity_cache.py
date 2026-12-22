"""Regression coverage for filesystem identities crossing SQLite's signed boundary."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-file-identity-")

import json
import os
import sqlite3
import tempfile
from unittest import mock

from spendguard.generate.spend_capture import claudecode

IDENTITY_SIGN_BIT = 1 << 63
IDENTITY_MAX = (1 << 64) - 1


class LargeIdentityStat:
    def __init__(self, original):
        self.original = original
        self.st_dev, self.st_ino = -IDENTITY_SIGN_BIT, IDENTITY_MAX

    def __getattr__(self, name):
        return getattr(self.original, name)


def test_sqlite_identity_unsigned_boundaries():
    from spendguard.platform.platform_accessors import sqlite_file_identity
    values = (0, IDENTITY_SIGN_BIT - 1, IDENTITY_SIGN_BIT, IDENTITY_MAX)
    mapped = [sqlite_file_identity(value) for value in values]
    assert mapped == [0, IDENTITY_SIGN_BIT - 1, -IDENTITY_SIGN_BIT, -1]
    assert len(set(mapped)) == len(values)
    assert sqlite_file_identity(-1) == sqlite_file_identity(IDENTITY_MAX)
    assert sqlite_file_identity(-IDENTITY_SIGN_BIT) == sqlite_file_identity(IDENTITY_SIGN_BIT)
    for value in (-IDENTITY_SIGN_BIT - 1, IDENTITY_MAX + 1):
        try:
            sqlite_file_identity(value)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid identity accepted")


def test_large_identity_session_and_overage_caches():
    with tempfile.TemporaryDirectory() as root:
        path = os.path.join(root, "session.jsonl")
        database = os.path.join(root, "cache.sqlite")
        with open(path, "w") as stream:
            stream.write(json.dumps({"message": {"content": [{"type": "tool_use", "name": "fixture", "input": {}}]}}) + "\n")
        real_stat, real_fstat = os.stat, os.fstat
        target_info = real_stat(path)
        def large_fstat(fd):
            info = real_fstat(fd)
            return LargeIdentityStat(info) if (info.st_dev, info.st_ino) == (target_info.st_dev, target_info.st_ino) else info
        def large_stat(target, *args, **kwargs):
            info = real_stat(target, *args, **kwargs)
            if os.fspath(target) == path:
                return LargeIdentityStat(info)
            return info
        def cache_open():
            db = sqlite3.connect(database)
            db.execute("CREATE TABLE IF NOT EXISTS entries (kind TEXT, path TEXT, size INTEGER, mtime INTEGER, payload TEXT, PRIMARY KEY(kind, path))")
            db.execute("CREATE TABLE IF NOT EXISTS overage_offsets (path TEXT PRIMARY KEY, device INTEGER, inode INTEGER, offset INTEGER, fingerprint TEXT)")
            return db
        with mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}), \
                mock.patch.object(claudecode, "_session_cache_open", side_effect=cache_open), \
                mock.patch.object(os, "stat", side_effect=large_stat), \
                mock.patch.object(os, "fstat", side_effect=large_fstat):
            first = claudecode._read_session_digests()
            assert first
            with mock.patch.object(claudecode, "_scan_session_fact_file", side_effect=AssertionError("cache miss")):
                assert claudecode._read_session_digests() == first
            parser = mock.Mock(return_value=({"value": 1}, 0))
            assert claudecode._session_cache_scan("overage", [path], parser) == [{"value": 1}]
            assert claudecode._session_cache_scan("overage", [path], parser) == [{"value": 1}]
            assert parser.call_count == 1
        with sqlite3.connect(database) as db:
            assert db.execute("SELECT device, inode FROM session_fact_files").fetchone() == (-IDENTITY_SIGN_BIT, -1)
            assert db.execute("SELECT device, inode FROM overage_offsets").fetchone() == (-IDENTITY_SIGN_BIT, -1)


def test_large_identity_directory_cache_hit():
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as cache_root:
        database = os.path.join(cache_root, "cache.sqlite")
        path = os.path.join(root, "session.jsonl")
        open(path, "w").close()
        real_stat = os.stat
        def large_directory_stat(target, *args, **kwargs):
            info = real_stat(target, *args, **kwargs)
            if os.fspath(target) == root:
                return LargeIdentityStat(info)
            return info
        def cache_open():
            db = sqlite3.connect(database)
            db.execute("CREATE TABLE IF NOT EXISTS directories (root TEXT, path TEXT, device INTEGER, inode INTEGER, mtime INTEGER, scanned INTEGER, listing TEXT, PRIMARY KEY(root, path))")
            return db
        with mock.patch.object(claudecode, "_session_cache_open", side_effect=cache_open), \
                mock.patch.object(claudecode, "DIRECTORY_CACHE_RACY_WINDOW_NS", 0), \
                mock.patch.object(os, "stat", side_effect=large_directory_stat):
            assert list(claudecode._walk_session_files(root, ".jsonl")) == [path]
            with mock.patch.object(os, "scandir", side_effect=AssertionError("directory cache miss")):
                assert list(claudecode._walk_session_files(root, ".jsonl")) == [path]


def test_unrepresentable_identity_is_counted_without_cache_hits():
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as cache_root:
        path = os.path.join(root, "session.jsonl")
        database = os.path.join(cache_root, "cache.sqlite")
        with open(path, "w") as stream:
            stream.write(json.dumps({"message": {"content": [{"type": "tool_use", "name": "fixture", "input": {}}]}}) + "\n")
        real_stat, real_fstat = os.stat, os.fstat
        target_info = real_stat(path)

        def invalid_info(info):
            result = LargeIdentityStat(info)
            result.st_dev = IDENTITY_MAX + 1
            return result

        def invalid_stat(target, *args, **kwargs):
            info = real_stat(target, *args, **kwargs)
            return invalid_info(info) if os.fspath(target) in (path, root) else info

        def invalid_fstat(fd):
            info = real_fstat(fd)
            return invalid_info(info) if (info.st_dev, info.st_ino) == (target_info.st_dev, target_info.st_ino) else info

        def cache_open():
            db = sqlite3.connect(database)
            db.execute("CREATE TABLE IF NOT EXISTS entries (kind TEXT, path TEXT, size INTEGER, mtime INTEGER, payload TEXT, PRIMARY KEY(kind, path))")
            db.execute("CREATE TABLE IF NOT EXISTS overage_offsets (path TEXT PRIMARY KEY, device INTEGER, inode INTEGER, offset INTEGER, fingerprint TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS directories (root TEXT, path TEXT, device INTEGER, inode INTEGER, mtime INTEGER, scanned INTEGER, listing TEXT, PRIMARY KEY(root, path))")
            return db

        with mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}), \
                mock.patch.object(claudecode, "_session_cache_open", side_effect=cache_open), \
                mock.patch.object(os, "stat", side_effect=invalid_stat), \
                mock.patch.object(os, "fstat", side_effect=invalid_fstat):
            first = claudecode._read_session_digests()
            assert first
            with mock.patch.object(claudecode, "_scan_session_fact_file", wraps=claudecode._scan_session_fact_file) as scan:
                assert claudecode._read_session_digests() == first
                assert scan.call_count
            parser = mock.Mock(return_value=({"value": 1}, 0))
            assert claudecode._session_cache_scan("overage", [path], parser) == [{"value": 1}]
            assert claudecode._session_cache_scan("overage", [path], parser) == [{"value": 1}]
            assert parser.call_count == 2
            assert list(claudecode._walk_session_files(root, ".jsonl")) == [path]
            with mock.patch.object(os, "scandir", wraps=os.scandir) as scan_directory:
                assert list(claudecode._walk_session_files(root, ".jsonl")) == [path]
                assert scan_directory.call_count
        with sqlite3.connect(database) as db:
            assert not db.execute("SELECT * FROM overage_offsets").fetchall()
            assert not db.execute("SELECT * FROM directories").fetchall()
            for table in ("session_fact_files", "session_fact_messages", "session_fact_partial",
                          "session_fact_identity", "session_fact_paths"):
                assert not db.execute(f"SELECT * FROM {table}").fetchall(), table


if __name__ == "__main__":
    test_sqlite_identity_unsigned_boundaries()
    test_large_identity_session_and_overage_caches()
    test_large_identity_directory_cache_hit()
    test_unrepresentable_identity_is_counted_without_cache_hits()
