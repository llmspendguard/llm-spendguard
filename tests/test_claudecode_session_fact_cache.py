"""Generated replay and mutation coverage for the session fact cache."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-session-facts-")

import builtins
import contextlib
import io
import json
import os
import pathlib
import select
import signal
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from unittest import mock

from spendguard.generate.spend_capture import claudecode

SESSION_FACT_PROCESS_TIMEOUT_SECONDS = 30
SESSION_FACT_LOCK_WAIT_SECONDS = 0.05
SESSION_FACT_TEMP_ID_COUNT = 50000
SESSION_FACT_WRITER_REQUEST_LIMIT = 20


def test_session_fact_cache_rebuilds_rewritten_prefix_with_append():
    with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
        path = os.path.join(root, "transcript.jsonl")
        def tool_line(name):
            return json.dumps({"message": {"content": [{"type": "tool_use", "name": name, "input": {}}]}}) + "\n"
        original, replacement = tool_line("alpha"), tool_line("bravo")
        assert len(original) == len(replacement)
        with open(path, "w") as stream:
            stream.write(original)
            stream.write(json.dumps({"message": {"content": "x" * (2 * claudecode.OVERAGE_FINGERPRINT_WINDOW_BYTES)}}) + "\n")
        claudecode._read_session_digests()
        with open(path, "r+") as stream:
            stream.write(replacement)
            stream.seek(0, os.SEEK_END)
            stream.write(tool_line("extra"))
        expected = claudecode._digest(path, set())
        expected["sid"] = os.path.basename(path)[:48]
        assert claudecode._read_session_digests() == [expected]


def test_session_fact_cache_recovers_after_process_kill():
    child_code = """
import os, signal, sys
from spendguard.generate.spend_capture import claudecode
claudecode.SESSION_FACT_CHUNK_BYTES = 1
target = int(sys.argv[1])
def interrupt(done, total, count):
    if done == target:
        os.kill(os.getpid(), signal.SIGKILL)
claudecode._read_session_digests(progress=interrupt)
"""
    for target in (0, 1):
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
            paths = [os.path.join(root, str(index) + ".jsonl") for index in range(2)]
            for path in paths:
                with open(path, "w") as stream:
                    for _ in range(3):
                        stream.write(json.dumps({"message": {"id": str(uuid.uuid4()), "content": [
                            {"type": "tool_use", "name": "fixture-tool", "input": {}}]}}) + "\n")
            expected, seen = [], set()
            for path in paths:
                digest = claudecode._digest(path, seen)
                digest["sid"] = os.path.basename(path)[:48]
                expected.append(digest)
            child = subprocess.run([sys.executable, "-c", child_code, str(target)], env=os.environ.copy(), check=False)
            assert child.returncode == -signal.SIGKILL
            assert claudecode._read_session_digests() == expected


def test_session_fact_cache_matches_archived_digest():
    """The historical digest is the parity oracle, including malformed JSONL."""
    archive = pathlib.Path(__file__).parent / "fixtures" / "claudecode_archived_digest.txt"
    with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
        def archived_lines(path, start):
            scan = claudecode._scan_new_lines(path, start)
            records = list(scan)
            return records, scan.total

        namespace = dict(claudecode.__dict__, _scan_new_lines=archived_lines)
        exec(compile(archive.read_text(), str(archive), "exec"), namespace)
        original_digest = namespace["_digest"]
        tool = {"type": "tool_use", "name": "fixture-tool", "input": {"file_path": os.path.join(root, "fixture")}}
        records = [
            {"timestamp": "2026-01-01", "cwd": root, "type": "user", "message": {"content": "Please inspect"}},
            {"timestamp": "2026-01-01", "message": {"id": "replay", "model": "fixture-a", "usage": {"input_tokens": 5}, "content": [tool]}},
            {"timestamp": "2026-01-02", "message": {"model": "fixture-b", "usage": {"input_tokens": 7}, "content": [tool]}},
        ]
        paths = [os.path.join(root, name) for name in ("a.jsonl", "b.jsonl")]
        with open(paths[0], "w") as stream:
            stream.write("\n".join(json.dumps(record) for record in records) + "\n{broken\n")
        with open(paths[1], "w") as stream:
            stream.write(json.dumps(records[1]) + "\n" + json.dumps(records[2]))
        seen, expected = set(), []
        for path in paths:
            digest = original_digest(path, seen)
            if digest["cost"] > 0 or digest["tools"]:
                digest["sid"] = os.path.basename(path)[:48]
                expected.append(digest)
        assert claudecode._read_session_digests() == expected


def test_session_fact_cache_replay_and_mutations():
    with tempfile.TemporaryDirectory() as root:
        with mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
            paths = [os.path.join(root, str(index) + ".jsonl") for index in range(2)]
            identity = str(uuid.uuid4())
            message = {"id": identity, "model": "fixture-model", "usage": {"input_tokens": 10},
                       "content": [{"type": "tool_use", "name": "fixture-tool", "input": {}}]}
            record = {"timestamp": "2026-01-01", "message": message}
            for path in paths:
                with open(path, "w") as stream:
                    stream.write(json.dumps(record))

            def expected():
                seen = set()
                rows = []
                for path in sorted(path for path in paths if os.path.exists(path)):
                    digest = claudecode._digest(path, seen)
                    if digest["cost"] > 0 or digest["tools"]:
                        digest["sid"] = os.path.basename(path)[:48]
                        rows.append(digest)
                return rows

            expected_without_read = expected()
            assert claudecode._read_session_digests() == expected_without_read
            with mock.patch.object(claudecode, "_session_cache_open", side_effect=OSError("fixture cache unavailable")):
                assert claudecode._read_session_digests() == expected_without_read
            real_open = builtins.open
            def no_transcript_open(file, *args, **kwargs):
                assert os.fspath(file) not in paths
                return real_open(file, *args, **kwargs)
            with mock.patch("builtins.open", no_transcript_open):
                assert claudecode._read_session_digests() == expected_without_read
            with open(paths[0], "a") as stream:
                stream.write("\n" + json.dumps({**record, "message": {**message, "id": str(uuid.uuid4())}}) + "\n")
            assert claudecode._read_session_digests() == expected()
            with open(paths[0], "w") as stream:
                stream.write(json.dumps(record) + "\n")
            assert claudecode._read_session_digests() == expected()
            replacement = paths[0] + ".replacement"
            with open(replacement, "w") as stream:
                stream.write(json.dumps({**record, "message": {**message, "id": str(uuid.uuid4())}}) + "\n")
            os.replace(replacement, paths[0])
            assert claudecode._read_session_digests() == expected()
            os.unlink(paths[0])
            assert claudecode._read_session_digests() == expected()
            with open(paths[1], "a") as stream:
                stream.write(json.dumps({**record, "message": {**message, "id": str(uuid.uuid4())}}) + "\n")
            class InterruptedScan(Exception):
                pass
            def interrupt_after_checkpoint(*_progress):
                raise InterruptedScan()
            with mock.patch.object(claudecode, "SESSION_FACT_CHUNK_BYTES", 1):
                try:
                    claudecode._read_session_digests(progress=interrupt_after_checkpoint)
                except InterruptedScan:
                    pass
                else:
                    raise AssertionError("scan did not report a checkpoint")
            assert claudecode._read_session_digests() == expected()
            def fixture_price(_model, usage):
                return float(usage.get("input_tokens", 0)), usage.get("input_tokens", 0), 0, 0
            with mock.patch.object(claudecode, "_row_cost", fixture_price):
                with mock.patch("builtins.open", no_transcript_open):
                    repriced = claudecode._read_session_digests()
                assert repriced == expected()


def test_session_fact_cache_detects_same_size_same_mtime_rewrite():
    with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
        path = os.path.join(root, "rewrite.jsonl")
        def line(name):
            return json.dumps({"message": {"content": [{"type": "tool_use", "name": name, "input": {}}]}}) + "\n"
        original, replacement = line("alpha"), line("bravo")
        assert len(original) == len(replacement)
        with open(path, "w") as stream:
            stream.write(original)
        before = os.stat(path)
        claudecode._read_session_digests()
        with open(path, "w") as stream:
            stream.write(replacement)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert os.stat(path).st_ctime_ns != before.st_ctime_ns
        expected = claudecode._digest(path, set())
        expected["sid"] = os.path.basename(path)[:48]
        assert claudecode._read_session_digests() == [expected]


def test_session_fact_cache_preserves_unreadable_subtree():
    with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
        folder = os.path.join(root, "unreadable")
        os.mkdir(folder)
        path = os.path.join(folder, "session.jsonl")
        with open(path, "w") as stream:
            stream.write(json.dumps({"message": {"content": [{"type": "tool_use", "name": "fixture-tool", "input": {}}]}}) + "\n")
        assert claudecode._read_session_digests()
        original_scandir = os.scandir
        def unreadable_scandir(directory):
            if os.fspath(directory) == folder:
                raise PermissionError(folder)
            return original_scandir(directory)
        with mock.patch.object(os, "scandir", side_effect=unreadable_scandir):
            assert claudecode._read_session_digests() is None
        db = claudecode._session_cache_open()
        try:
            assert db.execute("SELECT complete FROM session_fact_files WHERE path = ?", (path,)).fetchone() == (1,)
        finally:
            db.close()


def test_session_fact_cache_keeps_other_root_rows():
    with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
        paths = [os.path.join(root, "session.jsonl") for root in (first, second)]
        for path in paths:
            with open(path, "w") as stream:
                stream.write(json.dumps({"message": {"content": [{"type": "tool_use", "name": "fixture-tool", "input": {}}]}}) + "\n")
        for root in (first, second):
            with mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
                assert claudecode._read_session_digests()
        db = claudecode._session_cache_open()
        try:
            for path in paths:
                assert db.execute("SELECT complete FROM session_fact_files WHERE path = ?", (path,)).fetchone() == (1,)
        finally:
            db.close()


def test_session_fact_cache_roundtrips_released_schema():
    with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
        database = os.path.join(root, "released.sqlite")
        path = os.path.join(root, "session.jsonl")
        with open(path, "w") as stream:
            stream.write(json.dumps({"message": {"content": [{"type": "tool_use", "name": "fixture-tool", "input": {}}]}}) + "\n")
        connection = sqlite3.connect(database)
        try:
            connection.execute("CREATE TABLE session_fact_files (path TEXT PRIMARY KEY, device INTEGER, inode INTEGER, "
                               "size INTEGER, mtime INTEGER, offset INTEGER, fingerprint TEXT, complete INTEGER, version INTEGER, metadata TEXT)")
            connection.execute("CREATE TABLE session_fact_messages (path TEXT, position INTEGER, message_id TEXT, "
                               "day TEXT, model TEXT, usage TEXT, tools TEXT, files TEXT, PRIMARY KEY(path, position))")
            connection.execute("CREATE TABLE session_fact_partial (path TEXT PRIMARY KEY, metadata TEXT)")
            connection.commit()
        finally:
            connection.close()
        with mock.patch.object(claudecode, "_session_cache_open", side_effect=lambda: sqlite3.connect(database)):
            assert claudecode._read_session_digests()
        connection = sqlite3.connect(database)
        try:
            row = connection.execute("SELECT * FROM session_fact_files WHERE path = ?", (path,)).fetchone()
            assert row is not None and len(row) == 10
            connection.execute("INSERT OR REPLACE INTO session_fact_files VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
            connection.commit()
        finally:
            connection.close()
        with mock.patch.object(claudecode, "_session_cache_open", side_effect=lambda: sqlite3.connect(database)):
            assert claudecode._read_session_digests()


def test_session_fact_cache_waits_for_another_scan():
    holder_code = """
import sys
from spendguard.generate.spend_capture import claudecode
def pause(*args):
    print('scan paused', flush=True)
    sys.stdin.read(1)
claudecode._read_session_digests(progress=pause)
"""
    waiter_code = """
from spendguard.generate.spend_capture import claudecode
original = claudecode.config._cfg_get
def configured(section, key, default=None):
    if (section, key) == ('session_facts', 'lock_wait_seconds'):
        return float(__import__('sys').argv[1])
    return original(section, key, default)
claudecode.config._cfg_get = configured
print(claudecode._read_session_digests())
"""
    with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
        path = os.path.join(root, "session.jsonl")
        with open(path, "w") as stream:
            stream.write(json.dumps({"message": {"content": [{"type": "tool_use", "name": "fixture-tool", "input": {}}]}}) + "\n")
        holder = subprocess.Popen([sys.executable, "-c", holder_code], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=os.environ.copy())
        try:
            ready, _, _ = select.select([holder.stdout], [], [], SESSION_FACT_PROCESS_TIMEOUT_SECONDS)
            assert ready and holder.stdout.readline().strip() == "scan paused"
            waiter = subprocess.run([sys.executable, "-c", waiter_code, str(SESSION_FACT_LOCK_WAIT_SECONDS)],
                                    capture_output=True, text=True, env=os.environ.copy(),
                                    timeout=SESSION_FACT_PROCESS_TIMEOUT_SECONDS, check=False)
            assert waiter.returncode == 0, waiter.stderr
            assert "fixture-tool" in waiter.stdout
            assert "session fact cache busy" in waiter.stdout + waiter.stderr
            assert "streaming" in waiter.stdout + waiter.stderr
        finally:
            holder.kill()
            holder.communicate(timeout=SESSION_FACT_PROCESS_TIMEOUT_SECONDS)


def test_session_fact_cache_rechecks_replaced_open_path():
    with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
        path = os.path.join(root, "session.jsonl")
        replacement = os.path.join(root, "replacement")
        for destination, name in ((path, "alpha"), (replacement, "bravo")):
            with open(destination, "w") as stream:
                stream.write(json.dumps({"message": {"content": [{"type": "tool_use", "name": name, "input": {}}]}}) + "\n")
        expected = claudecode._digest(replacement, set())
        expected["sid"] = os.path.basename(path)[:48]
        real_open = builtins.open
        replaced = []
        def replace_after_open(file, mode="r", *args, **kwargs):
            stream = real_open(file, mode, *args, **kwargs)
            if os.fspath(file) == path and mode == "rb" and not replaced:
                os.replace(replacement, path)
                replaced.append(True)
            return stream
        with mock.patch("builtins.open", side_effect=replace_after_open):
            assert claudecode._read_session_digests() == [expected]
        assert replaced


def test_session_fact_cache_reads_a_missing_merge_row():
    with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
        path = os.path.join(root, "session.jsonl")
        with open(path, "w") as stream:
            stream.write(json.dumps({"message": {"content": [{"type": "tool_use", "name": "fixture-tool", "input": {}}]}}) + "\n")
        expected = claudecode._digest(path, set())
        expected["sid"] = os.path.basename(path)[:48]
        removed = []
        scan_connections = []
        real_scan = claudecode._scan_session_fact_file
        def capture_scan_connection(db, *args, **kwargs):
            scan_connections.append(db)
            return real_scan(db, *args, **kwargs)
        def remove_before_merge(done, total, _bytes):
            if done == total and not removed:
                scan_connections[-1].execute("DELETE FROM session_fact_files WHERE path = ?", (path,))
                removed.append(True)
        with mock.patch.object(claudecode, "_scan_session_fact_file", side_effect=capture_scan_connection):
            assert claudecode._read_session_digests(progress=remove_before_merge) == [expected]
        assert removed


def test_session_fact_merge_temporary_files_disappear_after_kill():
    child_code = """
import sys
from spendguard.generate.spend_capture import claudecode
original = claudecode._merge_session_fact_file
def pause_after_merge(*args):
    result = original(*args)
    print('merge paused', flush=True)
    sys.stdin.read(1)
    return result
claudecode._merge_session_fact_file = pause_after_merge
claudecode._read_session_digests()
"""
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as temporary:
        path = os.path.join(root, "session.jsonl")
        with open(path, "w") as stream:
            for index in range(SESSION_FACT_TEMP_ID_COUNT):
                stream.write(json.dumps({"message": {"id": str(index), "content": [
                    {"type": "tool_use", "name": "fixture-tool", "input": {}}]}}) + "\n")
        env = {**os.environ, "SPENDGUARD_CC_DIR": root, "TMPDIR": temporary, "SQLITE_TMPDIR": temporary}
        child = subprocess.Popen([sys.executable, "-c", child_code], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        try:
            ready, _, _ = select.select([child.stdout], [], [], SESSION_FACT_PROCESS_TIMEOUT_SECONDS)
            assert ready and child.stdout.readline().strip() == "merge paused"
        finally:
            child.kill()
            child.communicate(timeout=SESSION_FACT_PROCESS_TIMEOUT_SECONDS)
        assert not os.listdir(temporary)


def test_session_fact_cache_unavailable_streams_one_file_at_a_time():
    with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
        paths = [os.path.join(root, name + ".jsonl") for name in ("first", "second")]
        record = {"message": {"id": str(uuid.uuid4()), "content": [
            {"type": "tool_use", "name": "fixture-tool", "input": {}}]}}
        for path in paths:
            with open(path, "w") as stream:
                stream.write(json.dumps(record) + "\n")
        seen, expected = set(), []
        for path in paths:
            digest = claudecode._digest(path, seen)
            if digest["cost"] > 0 or digest["tools"]:
                digest["sid"] = os.path.basename(path)[:48]
                expected.append(digest)
        original = claudecode._scan_session_fact_file
        scans = []
        def observe_streaming_scan(db, path, *args, **kwargs):
            scans.append(db.execute("SELECT count(*) FROM session_fact_messages").fetchone()[0])
            return original(db, path, *args, **kwargs)
        with mock.patch.object(claudecode, "_session_cache_open", side_effect=OSError("fixture cache unavailable")), \
                mock.patch.object(claudecode, "_scan_session_fact_file", side_effect=observe_streaming_scan):
            assert claudecode._read_session_digests() == expected
        assert scans == [0] * len(paths)


def test_session_fact_live_writer_snapshot_and_next_scan():
    writer_code = """
import sys
path, line, limit = sys.argv[1], sys.argv[2], int(sys.argv[3])
for index, request in enumerate(sys.stdin):
    if index < limit:
        with open(path, 'a') as stream:
            stream.write(line)
    print('appended', flush=True)
"""
    with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
        path = os.path.join(root, "live.jsonl")
        initial = json.dumps({"message": {"content": [{"type": "tool_use", "name": "initial", "input": {}}]}}) + "\n"
        appended = json.dumps({"message": {"content": [{"type": "tool_use", "name": "appended", "input": {}}]}}) + "\n"
        with open(path, "w") as stream:
            stream.write(initial)
        expected = claudecode._digest(path, set())
        expected["sid"] = os.path.basename(path)[:48]
        snapshot_size = os.stat(path).st_size
        writer = subprocess.Popen([sys.executable, "-c", writer_code, path, appended, str(SESSION_FACT_WRITER_REQUEST_LIMIT)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=os.environ.copy())
        real_open = builtins.open
        reads = []
        class ObservedTranscript:
            def __init__(self, stream):
                self.stream = stream
            def __enter__(self):
                self.stream.__enter__()
                return self
            def __exit__(self, *args):
                return self.stream.__exit__(*args)
            def __getattr__(self, name):
                return getattr(self.stream, name)
            def readline(self, *args):
                writer.stdin.write("append\n")
                writer.stdin.flush()
                assert writer.stdout.readline().strip() == "appended"
                line = self.stream.readline(*args)
                reads.append(len(line))
                return line
        def observe_transcript_open(file, mode="r", *args, **kwargs):
            stream = real_open(file, mode, *args, **kwargs)
            return ObservedTranscript(stream) if os.fspath(file) == path and mode == "rb" else stream
        try:
            with mock.patch("builtins.open", side_effect=observe_transcript_open):
                assert claudecode._read_session_digests() == [expected]
            assert sum(reads) == snapshot_size
        finally:
            writer.stdin.close()
            writer.wait(timeout=SESSION_FACT_PROCESS_TIMEOUT_SECONDS)
            writer.stdout.close()
        updated = claudecode._digest(path, set())
        updated["sid"] = os.path.basename(path)[:48]
        assert updated != expected
        assert claudecode._read_session_digests() == [updated]


def test_session_fact_file_failures_report_incomplete_and_keep_other_results():
    for cached in (True, False):
        for failure in ("before_stat", "during_scan", "before_merge", "unreadable", "truncated", "replaced", "fallback_unreadable"):
            if not cached and failure == "fallback_unreadable":
                continue
            with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
                bad = os.path.join(root, "a.jsonl")
                good = os.path.join(root, "b.jsonl")
                line = json.dumps({"message": {"content": [{"type": "tool_use", "name": "fixture-tool", "input": {}}]}}) + "\n"
                for path in (bad, good):
                    with open(path, "w") as stream:
                        stream.write(line * (claudecode.SESSION_FACT_STABILITY_ATTEMPTS + 1 if path == bad else 1))
                expected = claudecode._digest(good, set())
                expected["sid"] = os.path.basename(good)[:48]
                real_scan, real_stat = claudecode._scan_session_fact_file, os.stat
                scan_attempts, connections = [], []
                def altered_scan(db, path, *args, **kwargs):
                    connections.append(db)
                    if path == bad and (failure == "unreadable" or (failure == "fallback_unreadable" and scan_attempts)):
                        raise PermissionError(path)
                    result = real_scan(db, path, *args, **kwargs)
                    if path == bad:
                        scan_attempts.append(True)
                        if failure == "during_scan":
                            os.unlink(path)
                        elif failure == "truncated":
                            with open(path, "r+b") as stream:
                                stream.truncate(os.fstat(stream.fileno()).st_size - len(line.encode()))
                        elif failure == "replaced":
                            replacement = path + ".replacement"
                            with open(replacement, "w") as stream:
                                stream.write(line)
                            os.replace(replacement, path)
                    return result
                removed = []
                def altered_stat(path, *args, **kwargs):
                    if os.fspath(path) == bad and failure == "before_stat" and not removed:
                        os.unlink(bad)
                        removed.append(True)
                    return real_stat(path, *args, **kwargs)
                def delete_before_merge(done, total, _bytes):
                    if failure == "before_merge" and done == (total if cached else 1) and not removed:
                        os.unlink(bad)
                        removed.append(True)
                    if failure == "fallback_unreadable" and done == total and not removed:
                        connections[-1].execute("DELETE FROM session_fact_files WHERE path = ?", (bad,))
                        removed.append(True)
                capture = io.StringIO()
                errors = io.StringIO()
                cache = contextlib.nullcontext() if cached else mock.patch.object(
                    claudecode, "_session_cache_open", side_effect=OSError("fixture cache unavailable"))
                with cache, mock.patch.object(claudecode, "_scan_session_fact_file", side_effect=altered_scan), \
                        mock.patch.object(claudecode.os, "stat", side_effect=altered_stat), \
                        contextlib.redirect_stdout(capture), contextlib.redirect_stderr(errors):
                    result = claudecode._read_session_digests(progress=delete_before_merge)
                assert result == [expected], (cached, failure, result)
                report = capture.getvalue()
                if failure in ("before_stat", "during_scan", "before_merge"):
                    assert not result.gaps, (cached, failure, result.gaps)
                    assert getattr(result, "deleted", 0) == 1, (cached, failure)
                    assert not errors.getvalue(), (cached, failure, errors.getvalue())
                else:
                    assert list(result.gaps) == [bad], (cached, failure, result.gaps)
                    assert bad in report and "incomplete" in report.lower() and "1" in report, (cached, failure, report)
                    assert f"file={bad!r} transcript_read_failure count=1" in errors.getvalue(), (cached, failure, errors.getvalue())
                if failure in ("truncated", "replaced"):
                    assert len(scan_attempts) == claudecode.SESSION_FACT_STABILITY_ATTEMPTS


def test_session_fact_incomplete_basis_stamps_readable_results():
    from spendguard.analyze.spend_reporting import spend_reporting_accessors
    from spendguard.generate.spend_capture import plan_usage_basis
    class IncompleteSessionFactFixture(list):
        gaps = {"fixture": "unreadable"}
    digest = {"day": "2026-01-01", "cost": 1, "sid": "fixture", "project": "fixture"}
    with tempfile.TemporaryDirectory() as root, \
            mock.patch.object(plan_usage_basis, "validate_plan_basis_saved_state"), \
            mock.patch.object(spend_reporting_accessors, "resolve_stamp_est_value") as stamp:
        plan_usage_basis.capture_claudecode_plan_basis({}, lambda: root, lambda **_: IncompleteSessionFactFixture([digest]))
        stamp.assert_called_once()
        assert stamp.call_args.args[0][0]["spend_micros"] == digest["cost"] * 1_000_000


def test_session_fact_snapshot_cut_complete_prefix_and_unterminated_record():
    with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
        path = os.path.join(root, "snapshot.jsonl")
        line = json.dumps({"message": {"content": [{"type": "tool_use", "name": "fixture-tool", "input": {}}]}})
        with open(path, "w") as stream:
            stream.write(line)
        expected = claudecode._digest(path, set())
        expected["sid"] = os.path.basename(path)[:48]
        assert claudecode._read_session_digests() == [expected]
        real_scan = claudecode._scan_session_fact_file
        def append_after_snapshot(*args, **kwargs):
            with open(path, "a") as stream:
                stream.write(" \n")
            return real_scan(*args, **kwargs)
        # Force a fresh scan of the same valid unterminated JSON while its line grows.
        with mock.patch.object(claudecode, "_session_cache_open", side_effect=OSError("fixture cache unavailable")), \
                mock.patch.object(claudecode, "_scan_session_fact_file", side_effect=append_after_snapshot):
            assert claudecode._read_session_digests() == []
        assert claudecode._read_session_digests() == [expected]


def test_session_fact_batch_configuration_read_once_per_run():
    for cached in (True, False):
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"SPENDGUARD_CC_DIR": root}):
            for index in range(2):
                with open(os.path.join(root, str(index) + ".jsonl"), "w") as stream:
                    stream.write(json.dumps({"message": {"content": [{"type": "tool_use", "name": "fixture-tool", "input": {}}]}}) + "\n")
            cache = contextlib.nullcontext() if cached else mock.patch.object(
                claudecode, "_session_cache_open", side_effect=OSError("fixture cache unavailable"))
            with cache, mock.patch.object(claudecode.config, "_cfg_get", wraps=claudecode.config._cfg_get) as get_config:
                assert len(claudecode._read_session_digests()) == 2
            keys = [call.args[:2] for call in get_config.call_args_list]
            assert keys.count(("session_facts", "batch_bytes")) == 1
            assert keys.count(("session_facts", "batch_seconds")) == 1


if __name__ == "__main__":
    test_session_fact_cache_rebuilds_rewritten_prefix_with_append()
    test_session_fact_cache_recovers_after_process_kill()
    test_session_fact_cache_matches_archived_digest()
    test_session_fact_cache_replay_and_mutations()
    test_session_fact_cache_detects_same_size_same_mtime_rewrite()
    test_session_fact_cache_preserves_unreadable_subtree()
    test_session_fact_cache_keeps_other_root_rows()
    test_session_fact_cache_roundtrips_released_schema()
    test_session_fact_cache_waits_for_another_scan()
    test_session_fact_cache_rechecks_replaced_open_path()
    test_session_fact_cache_reads_a_missing_merge_row()
    test_session_fact_merge_temporary_files_disappear_after_kill()
    test_session_fact_cache_unavailable_streams_one_file_at_a_time()
    test_session_fact_live_writer_snapshot_and_next_scan()
    test_session_fact_file_failures_report_incomplete_and_keep_other_results()
    test_session_fact_incomplete_basis_stamps_readable_results()
    test_session_fact_snapshot_cut_complete_prefix_and_unterminated_record()
    test_session_fact_batch_configuration_read_once_per_run()
