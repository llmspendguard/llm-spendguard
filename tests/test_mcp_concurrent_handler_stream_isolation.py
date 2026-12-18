"""Concurrent MCP handlers must never redirect the host's JSON-RPC stream."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-mcp-concurrent-handler-stream-isolation-")
import atexit
import ast
import concurrent.futures
from contextlib import contextmanager
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

WAIT_SECONDS = 20
CHILD_ARGUMENT = "--mcp-stream-child"
HOST_SENTINEL = "mcp-host-stdout-intact"
FIRST_DIAGNOSTIC = "first-handler-private-output"
SECOND_DIAGNOSTIC = "second-handler-private-output"
ORIGIN_MCP_ENV = "SPENDGUARD_TEST_ORIGIN_MCP"

isolated_home = tempfile.mkdtemp(prefix="spendguard-agent-mcp-stream-")
os.environ["SPENDGUARD_HOME"] = isolated_home
atexit.register(shutil.rmtree, isolated_home)


def exercise_mcp_handler_stream_crossing():
    from spendguard import claudecode
    from spendguard.interface import capability_thread_capture, mcp_server

    origin = os.environ.get(ORIGIN_MCP_ENV)
    if origin:
        tree = ast.parse(open(origin, encoding="utf-8").read(), filename=origin)
        names = {"capability_top_conversations_operation", "capability_compaction_candidates_operation"}
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
        assert len(functions) == len(names)
        exec(compile(ast.Module(body=functions, type_ignores=[]), origin, "exec"), mcp_server.__dict__)

    original = sys.stdout
    first_entered, second_entered = threading.Event(), threading.Event()
    release_first, release_second = threading.Event(), threading.Event()
    counter_lock = threading.Lock()
    count = 0
    sinks = []

    original_capture = capability_thread_capture.route_capability_thread_streams

    @contextmanager
    def observed_mcp_capture(output, errors):
        with original_capture(output, errors):
            yield
        sinks.append(output.getvalue())

    def intercepted_attribution(top):
        nonlocal count
        with counter_lock:
            count += 1
            index = count
        if index == 1:
            first_entered.set()
            assert release_first.wait(WAIT_SECONDS)
            print(FIRST_DIAGNOSTIC)
        else:
            second_entered.set()
            assert release_second.wait(WAIT_SECONDS)
            print(SECOND_DIAGNOSTIC)
        return {}

    with patch.object(claudecode, "attribute_overage", intercepted_attribution), patch.object(mcp_server, "_cc_titles", return_value={}), patch.object(capability_thread_capture, "route_capability_thread_streams", observed_mcp_capture):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(mcp_server.capability_top_conversations_operation, {"by": "overage"})
            assert first_entered.wait(WAIT_SECONDS)
            second = executor.submit(mcp_server.capability_top_conversations_operation, {"by": "overage"})
            assert second_entered.wait(WAIT_SECONDS)
            release_first.set()
            first_result = first.result(timeout=WAIT_SECONDS)
            release_second.set()
            second_result = second.result(timeout=WAIT_SECONDS)
    assert sys.stdout is original, "MCP handler replaced process stdout"
    assert sorted(sinks) == sorted([FIRST_DIAGNOSTIC + "\n", SECOND_DIAGNOSTIC + "\n"])
    assert FIRST_DIAGNOSTIC not in str(first_result) + str(second_result)
    assert SECOND_DIAGNOSTIC not in str(first_result) + str(second_result)
    print(HOST_SENTINEL, flush=True)


if __name__ == "__main__":
    if CHILD_ARGUMENT in sys.argv:
        exercise_mcp_handler_stream_crossing()
    else:
        child = subprocess.run([sys.executable, __file__, CHILD_ARGUMENT], capture_output=True, text=True, check=False)
        assert child.returncode == 0, child.stderr
        assert child.stdout.strip() == HOST_SENTINEL, child.stdout
        assert not child.stderr, child.stderr
        print("MCP concurrent handler stream isolation passed")
