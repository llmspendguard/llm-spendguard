"""Out-of-range stat times must not prevent other transcript cache hits."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-cache-time-")

import json
import os
import sqlite3
import tempfile
from types import SimpleNamespace
from unittest import mock

from spendguard.generate.spend_capture import claudecode

CACHE_TIME_OUTSIDE_SQLITE = 9_999_999_999_000_000_000


def test_cache_time_bounds_rebuild_only_affected_rows():
    for field in ("st_mtime_ns", "st_ctime_ns"):
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
            paths = [os.path.join(root, name + ".jsonl") for name in ("a", "b")]
            for path in paths:
                with open(path, "w") as stream:
                    stream.write(json.dumps({"message": {"content": [{"type": "tool_use", "name": "tool", "input": {}}]}}) + "\n")
            cache = os.path.join(root, "cache.sqlite3")
            real_stat = os.stat
            def stat_with_bad_time(path, *args, _field=field, _real_stat=real_stat, _target=paths[0], **kwargs):
                result = _real_stat(path, *args, **kwargs)
                if os.fspath(path) == _target:
                    result = SimpleNamespace(**{name: (CACHE_TIME_OUTSIDE_SQLITE if name == _field else getattr(result, name))
                                                for name in ("st_dev", "st_ino", "st_size", "st_mode", "st_mtime_ns", "st_ctime_ns")})
                return result
            with mock.patch.object(claudecode, "_overage_events_cache_path", return_value=cache):
                expected = claudecode._read_session_digests()
                with mock.patch.object(claudecode.os, "stat", side_effect=stat_with_bad_time), \
                        mock.patch.object(claudecode, "_scan_session_fact_file", wraps=claudecode._scan_session_fact_file) as scan:
                    assert claudecode._read_session_digests() == expected
                    assert claudecode._read_session_digests() == expected
                    assert [call.args[1] for call in scan.call_args_list] == [paths[0], paths[0]]
                with sqlite3.connect(cache) as db:
                    assert db.execute("SELECT path FROM session_fact_files").fetchall() == [(paths[1],)]
                    assert db.execute("SELECT path FROM session_fact_identity").fetchall() == [(paths[1],)]


def test_cache_time_bounds_entries_overage_and_directories():
    for field in ("st_mtime_ns", "st_ctime_ns"):
        with tempfile.TemporaryDirectory() as root:
            paths = [os.path.join(root, name + ".jsonl") for name in ("a", "b")]
            for path in paths:
                with open(path, "w") as stream:
                    stream.write("{}\n")
            cache = os.path.join(root, "cache.sqlite3")
            real_stat = os.stat
            target = [paths[0]]
            def stat_with_bad_time(path, *args, _field=field, _real_stat=real_stat, _target=target, **kwargs):
                result = _real_stat(path, *args, **kwargs)
                if os.fspath(path) == _target[0]:
                    result = SimpleNamespace(**{name: (CACHE_TIME_OUTSIDE_SQLITE if name == _field else getattr(result, name))
                                                for name in ("st_dev", "st_ino", "st_size", "st_mode", "st_mtime_ns", "st_ctime_ns")})
                return result
            def parser(path, **kwargs):
                return ({}, os.path.getsize(path)) if kwargs.get("resumable") else {"path": path}
            with mock.patch.object(claudecode, "_overage_events_cache_path", return_value=cache):
                for kind in ("transcript", "overage"):
                    expected = claudecode._session_cache_scan(kind, paths, parser)
                    with mock.patch.object(claudecode.os, "stat", side_effect=stat_with_bad_time):
                        assert claudecode._session_cache_scan(kind, paths, parser) == expected
                        assert claudecode._session_cache_scan(kind, paths, parser) == expected
                    with sqlite3.connect(cache) as db:
                        assert db.execute("SELECT path FROM entries WHERE kind = ?", (kind,)).fetchall() == [(paths[1],)]
                        if kind == "overage":
                            assert db.execute("SELECT path FROM overage_offsets").fetchall() == [(paths[1],)]
                target[0] = root
                assert set(claudecode._walk_session_files(root, ".jsonl")) == set(paths)
                with mock.patch.object(claudecode.os, "stat", side_effect=stat_with_bad_time):
                    assert set(claudecode._walk_session_files(root, ".jsonl")) == set(paths)
                    assert set(claudecode._walk_session_files(root, ".jsonl")) == set(paths)
                with sqlite3.connect(cache) as db:
                    assert db.execute("SELECT path FROM directories WHERE root = ?", (root,)).fetchall() == []


if __name__ == "__main__":
    test_cache_time_bounds_rebuild_only_affected_rows()
    test_cache_time_bounds_entries_overage_and_directories()
