"""Batch small transcript commits while preserving large-file checkpoints."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-fact-batch-")

import json
import os
import sqlite3
import tempfile
from unittest import mock
from unittest.mock import Mock

from _private_module_time import private_module_time

from spendguard.generate.spend_capture import claudecode


def test_session_fact_commit_batch_respects_bytes_time_and_large_files():
    line = json.dumps({"message": {"content": "fixture"}}) + "\n"
    with tempfile.TemporaryDirectory() as root:
        db = sqlite3.connect(":memory:")
        claudecode._session_fact_tables(db)
        commits = []
        db.set_trace_callback(lambda sql: commits.append(sql) if sql == "COMMIT" else None)
        paths = []
        for index in range(3):
            path = os.path.join(root, str(index))
            with open(path, "w") as stream:
                stream.write(line)
            paths.append(path)
        limits = {"SPENDGUARD_SESSION_FACT_BATCH_BYTES": str(len(line) * 2),
                  "SPENDGUARD_SESSION_FACT_BATCH_SECONDS": str(60)}
        batch = {}
        with mock.patch.dict(os.environ, limits), mock.patch.object(claudecode, "time", private_module_time(
                claudecode, monotonic=Mock(return_value=0))):
            for path in paths[:2]:
                claudecode._scan_session_fact_file(db, path, os.stat(path), None, None, 0, len(paths), [0], batch)
                if path == paths[0]:
                    assert not commits
            assert len(commits) == 1
        with mock.patch.dict(os.environ, limits), mock.patch.object(claudecode, "time", private_module_time(
                claudecode, monotonic=Mock(return_value=61))):
            claudecode._scan_session_fact_file(db, paths[2], os.stat(paths[2]), None, None, 0, len(paths), [0], batch)
        assert len(commits) == 2
        with mock.patch.dict(os.environ, limits), mock.patch.object(claudecode, "SESSION_FACT_CHUNK_BYTES", 1):
            claudecode._scan_session_fact_file(db, paths[0], os.stat(paths[0]), None, None, 0, len(paths), [0], batch)
        assert len(commits) >= 3
        db.close()


def test_session_fact_batch_counts_unterminated_records():
    line = json.dumps({"message": {"content": "fixture"}})
    with tempfile.TemporaryDirectory() as root:
        db = sqlite3.connect(":memory:")
        claudecode._session_fact_tables(db)
        commits = []
        db.set_trace_callback(lambda sql: commits.append(sql) if sql == "COMMIT" else None)
        limits = {"SPENDGUARD_SESSION_FACT_BATCH_BYTES": str(len(line) * 2),
                  "SPENDGUARD_SESSION_FACT_BATCH_SECONDS": str(60)}
        batch = {}
        with mock.patch.dict(os.environ, limits), mock.patch.object(claudecode, "time", private_module_time(
                claudecode, monotonic=Mock(return_value=0))):
            for index in range(2):
                path = os.path.join(root, str(index))
                with open(path, "w") as stream:
                    stream.write(line)
                claudecode._scan_session_fact_file(db, path, os.stat(path), None, None, index, 2, [0], batch)
                assert len(commits) == index
        db.close()


def test_session_fact_batch_checkpoints_elapsed_time_within_file():
    line = json.dumps({"message": {"content": "fixture"}}) + "\n"
    with tempfile.TemporaryDirectory() as root:
        path = os.path.join(root, "transcript")
        with open(path, "w") as stream:
            stream.write(line)
        db = sqlite3.connect(":memory:")
        claudecode._session_fact_tables(db)
        states = []
        def record_checkpoint(*_):
            states.append(db.execute("SELECT complete FROM session_fact_files WHERE path = ?", (path,)).fetchone()[0])
        limits = {"SPENDGUARD_SESSION_FACT_BATCH_BYTES": str(len(line) * 2),
                  "SPENDGUARD_SESSION_FACT_BATCH_SECONDS": str(60)}
        with mock.patch.dict(os.environ, limits), mock.patch.object(claudecode, "time", private_module_time(
                claudecode, monotonic=Mock(return_value=61))):
            claudecode._scan_session_fact_file(db, path, os.stat(path), None, record_checkpoint, 0, 1, [0],
                                              {"started": 0, "bytes": 0})
        assert states == [0, 1]
        db.close()


def test_session_fact_batch_checkpoints_byte_limit_within_file():
    line = json.dumps({"message": {"content": "fixture"}}) + "\n"
    with tempfile.TemporaryDirectory() as root:
        path = os.path.join(root, "transcript")
        with open(path, "w") as stream:
            stream.write(line * 3)
        db = sqlite3.connect(":memory:")
        claudecode._session_fact_tables(db)
        states = []
        def record_byte_checkpoint(*_):
            states.append(db.execute("SELECT complete FROM session_fact_files WHERE path = ?", (path,)).fetchone()[0])
        limits = {"SPENDGUARD_SESSION_FACT_BATCH_BYTES": str(len(line) * 2),
                  "SPENDGUARD_SESSION_FACT_BATCH_SECONDS": str(60)}
        with mock.patch.dict(os.environ, limits), mock.patch.object(claudecode, "time", private_module_time(
                claudecode, monotonic=Mock(return_value=0))):
            claudecode._scan_session_fact_file(db, path, os.stat(path), None, record_byte_checkpoint, 0, 1, [0], {})
        assert states == [0, 1]
        db.close()



def test_session_fact_configuration_declarations_and_bounds():
    from spendguard import config_schema, setup

    expected = {
        "batch_bytes": (claudecode.SESSION_FACT_BATCH_BYTES_DEFAULT, "SPENDGUARD_SESSION_FACT_BATCH_BYTES", "int"),
        "batch_seconds": (claudecode.SESSION_FACT_BATCH_SECONDS_DEFAULT, "SPENDGUARD_SESSION_FACT_BATCH_SECONDS", "float"),
        "lock_wait_seconds": (claudecode.SESSION_FACT_LOCK_WAIT_SECONDS_DEFAULT, None, "float"),
    }
    declarations = {s["key"]: s for s in config_schema.SETTINGS if s["section"] == "session_facts"}
    for key, (default, env, kind) in expected.items():
        setting = declarations[key]
        assert (setting["default"], setting["env"], setting["kind"]) == (default, env, kind)
        assert setup.set_declared_configuration_value("session_facts." + key, "-0.5" if kind == "float" else "0") == 2
    assert expected["batch_bytes"][0] == claudecode.SESSION_FACT_CHUNK_BYTES

if __name__ == "__main__":
    test_session_fact_configuration_declarations_and_bounds()
    test_session_fact_commit_batch_respects_bytes_time_and_large_files()
    test_session_fact_batch_counts_unterminated_records()
    test_session_fact_batch_checkpoints_elapsed_time_within_file()
    test_session_fact_batch_checkpoints_byte_limit_within_file()
