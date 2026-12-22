"""Generated replay and mutation coverage for the session fact cache."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-session-facts-")

import builtins
import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import uuid
from unittest import mock

from spendguard.generate.spend_capture import claudecode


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


if __name__ == "__main__":
    test_session_fact_cache_rebuilds_rewritten_prefix_with_append()
    test_session_fact_cache_recovers_after_process_kill()
    test_session_fact_cache_matches_archived_digest()
    test_session_fact_cache_replay_and_mutations()
