"""Failures leave durable diagnostic evidence without retrying uncertain writes."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-realtime-capture-gap-")
import builtins
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from spendguard.generate.spend_capture import realtime_log_append, realtime_spend_recorder as recorder
from spendguard.store.money_ledger import ledger_deadletter


def exercise_realtime_capture_failures():
    with tempfile.TemporaryDirectory() as directory:
        log = Path(directory) / "realtime.jsonl"
        spool = Path(directory) / "retry.jsonl"
        original_open = builtins.open
        original_fsync = os.fsync
        original_flock = realtime_log_append.fcntl.flock
        for failure in ("open", "write", "fsync", "lock"):
            log.unlink(missing_ok=True)
            spool.unlink(missing_ok=True)
            def broken_open(path, *args, failure=failure, **kwargs):
                if str(path) == str(log) and failure == "open":
                    raise OSError(failure)
                stream = original_open(path, *args, **kwargs)
                if str(path) == str(log) and failure == "write":
                    proxy = MagicMock(wraps=stream)
                    proxy.__enter__.return_value = proxy
                    proxy.__exit__.side_effect = lambda *args: stream.close()
                    proxy.write.side_effect = OSError(failure)
                    return proxy
                return stream
            def broken_fsync(fd, failure=failure):
                if failure == "fsync" and os.path.exists(log) and os.fstat(fd).st_ino == log.stat().st_ino:
                    raise OSError(failure)
                return original_fsync(fd)
            def broken_flock(fd, operation, failure=failure):
                if failure == "lock" and os.path.exists(log) and os.fstat(fd).st_ino == log.stat().st_ino:
                    raise OSError(failure)
                return original_flock(fd, operation)
            with patch.object(recorder, "RT_LOG", str(log)), patch.object(recorder, "_rt_agg", {}), \
                 patch.object(recorder, "_budget_record"), patch.object(recorder, "_emit"), \
                 patch.object(recorder._admission_accessors, "resolve_spend_event_retry_paths", return_value=[spool]), \
                 patch("builtins.open", side_effect=broken_open), patch("os.fsync", side_effect=broken_fsync), \
                 patch.object(realtime_log_append.fcntl, "flock", side_effect=broken_flock):
                recorder._rt_record("provider", "model", 1.0)
                assert not recorder._rt_agg
                assert json.loads(spool.read_text())["realtime_log_gap"]
                recorder._rt_flush()
            assert len(spool.read_text().splitlines()) == 1
        log.write_text('{"day":"date","model":"model","cost":9}')
        with patch.object(recorder, "RT_LOG", str(log)), patch.object(recorder, "_rt_agg", {}), \
             patch.object(recorder, "_budget_record"), patch.object(recorder, "_emit"), \
             patch.object(recorder._admission_accessors, "resolve_spend_event_retry_paths", return_value=[spool]):
            assert recorder.realtime_by_day() == ({}, {})
            recorder._rt_record("provider", "model", 1.0)
            assert recorder.realtime_by_day()[0] == {recorder._now_day(): 1.0}
        assert ledger_deadletter is not None


def exercise_realtime_append_import_cache():
    original_import = builtins.__import__
    imported = []

    def count_realtime_append_import(name, *args, **kwargs):
        if name == "realtime_log_append":
            imported.append(name)
        return original_import(name, *args, **kwargs)

    with patch.object(recorder, "_realtime_append_function", None), \
         patch.object(recorder, "_rt_agg", {("day", "provider", "model"): [1, 0, 0, 0, 0]}), \
         patch.object(realtime_log_append, "append_realtime_records") as append, \
         patch("builtins.__import__", side_effect=count_realtime_append_import):
        recorder._rt_flush()
        recorder._rt_agg[("day", "provider", "model")] = [1, 0, 0, 0, 0]
        recorder._rt_flush()
        assert len(imported) == 1
        assert append.call_count == 2


if __name__ == "__main__":
    exercise_realtime_append_import_cache()
    exercise_realtime_capture_failures()
    print("Realtime capture failures and torn lines: PASS")
