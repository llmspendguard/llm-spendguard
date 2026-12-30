"""Use-log regression through public request doors, with the suite runner's isolated home."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-use-log-doors-")

import io
import contextlib
import os
import subprocess
import sys
import threading
import json
import sqlite3
import stat
import signal
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

LOCKED_WRITER_TIMEOUT_SECONDS = 30
HOST_CHILD_TIMEOUT_SECONDS = 180  # Only an upper bound; a busy host starts a child slowly.
HOST_CHILD_RETRY_WAIT_SECONDS = 0.05
HOST_CHILD_HTTP_HOST = "127.0.0.1"
HOST_CHILD_HTTP_SCHEME = "http"
HOST_CHILD_EPHEMERAL_PORT = 0
HOST_CHILD_MCP_ROUTE = "/mcp"
HOST_CHILD_WEB_HEALTH_ROUTE = "/health"
HOST_CHILD_MISSING_ROUTE = "/missing"
HOST_CHILD_JSON_RPC_VERSION = "2.0"
USE_LOG_HISTORY_CASES = 130

ROTATION_PROCESS_COUNT = 20
ROTATION_SIZE_BYTES = 1024
ROTATION_OPERATION = "rotation-contract"
UNWANTED_USE_LOG_IMPORTS = ("spendguard.gate", "spendguard.ledger", "openai", "anthropic")
from contextlib import redirect_stderr, redirect_stdout

# A background shell starts its children with SIGINT ignored; the host commands below must not inherit that.
signal.signal(signal.SIGINT, signal.default_int_handler)


def _host_child_events(pid):
    from spendguard.store.configuration import use_log_path

    path = use_log_path()
    events = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    use_ids = {event["use_id"] for event in events if event["event"] == "start" and event["pid"] == pid}
    return [event for event in events if event["use_id"] in use_ids]


def _host_child_port():
    with socket.socket() as listener:
        listener.bind((HOST_CHILD_HTTP_HOST, HOST_CHILD_EPHEMERAL_PORT))
        return listener.getsockname()[1]


def _host_child_http_request(process, port, path, *, data=None):
    request = Request(f"{HOST_CHILD_HTTP_SCHEME}://{HOST_CHILD_HTTP_HOST}:{port}{path}", data=data)
    deadline = time.monotonic() + HOST_CHILD_TIMEOUT_SECONDS
    while True:
        try:
            with urlopen(request, timeout=HOST_CHILD_TIMEOUT_SECONDS) as response:
                return response.status, response.read()
        except HTTPError as response:
            return response.code, response.read()
        except OSError:
            if process.poll() is not None or time.monotonic() >= deadline:
                raise AssertionError(f"host child unavailable: exit={process.poll()}")
            try:
                process.wait(timeout=HOST_CHILD_RETRY_WAIT_SECONDS)
            except subprocess.TimeoutExpired:
                pass


def _wait_for_host_child_request_ends(process, expected_count):
    """Wait until every served request has its end record, so the interrupt never races a request."""
    deadline = time.monotonic() + HOST_CHILD_TIMEOUT_SECONDS
    while sum(event["event"] == "end" for event in _host_child_events(process.pid)) < expected_count:
        assert process.poll() is None, f"host child exited early: {process.returncode}"
        assert time.monotonic() < deadline, _host_child_events(process.pid)
        time.sleep(HOST_CHILD_RETRY_WAIT_SECONDS)


def _interrupt_host_child(process):
    """Interrupt the host command; when it does not stop, fail with the stack of each of its threads."""
    process.send_signal(signal.SIGINT)
    try:
        return process.communicate(timeout=HOST_CHILD_TIMEOUT_SECONDS)[1]
    except subprocess.TimeoutExpired:
        exit_code = process.poll()
        process.send_signal(signal.SIGABRT)
        try:
            errors = process.communicate(timeout=HOST_CHILD_TIMEOUT_SECONDS)[1]
        except subprocess.TimeoutExpired as still_open:
            process.kill()
            errors = still_open.stderr or b""
        raise AssertionError("host child did not stop after SIGINT; exit code before the dump: "
                             f"{exit_code}\n{errors.decode(errors='replace')}") from None


def _assert_host_child_events(events, operation, expected_requests):
    starts = [event for event in events if event["event"] == "start"]
    ends = [event for event in events if event["event"] == "end"]
    assert [(event["surface"], event["operation"]) for event in starts] == [
        ("cli", operation), *((surface, request) for surface, request, _ in expected_requests)], starts
    assert len(ends) == len(starts), events
    assert {event["use_id"] for event in starts} == {event["use_id"] for event in ends}
    assert [event["outcome"] for event in ends[:-1]] == [outcome for _, _, outcome in expected_requests], ends
    assert ends[-1]["use_id"] == starts[0]["use_id"], events
    assert all(event["ledger_call_ids"] == [] for event in ends), ends


def test_real_stdio_mcp_command_records_host_and_requests():
    from spendguard.store.configuration import use_log_path

    requests = [{"jsonrpc": HOST_CHILD_JSON_RPC_VERSION, "id": index, "method": method}
                for index, method in enumerate(("initialize", "tools/list"), start=1)]
    env = {**os.environ, "SPENDGUARD_MCP_AUTO_RESPAWN": "0"}
    process = subprocess.Popen([sys.executable, "-m", "spendguard", "mcp"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=env)
    output, errors = process.communicate(
        "".join(json.dumps(request) + "\n" for request in requests).encode(),
        timeout=HOST_CHILD_TIMEOUT_SECONDS)
    assert process.returncode == 0, errors.decode(errors="replace")
    messages = [json.loads(line) for line in output.splitlines()]
    responses = [message for message in messages if "id" in message]
    assert [response["id"] for response in responses] == [1, 2], output
    events = _host_child_events(process.pid)
    assert use_log_path().exists()
    _assert_host_child_events(events, "mcp", [
        ("mcp-stdio", "initialize", "ok"), ("mcp-stdio", "tools/list", "ok")])


def test_real_http_mcp_command_records_host_and_requests():
    port = _host_child_port()
    env = {**os.environ, "SPENDGUARD_CODEX_DAEMON": "0", "SPENDGUARD_MCP_AUTO_RESPAWN": "0",
           "PYTHONFAULTHANDLER": "1"}
    process = subprocess.Popen([sys.executable, "-m", "spendguard", "mcp", "--http", "--port", str(port)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
    try:
        status, body = _host_child_http_request(process, port, HOST_CHILD_MCP_ROUTE, data=json.dumps({
            "jsonrpc": HOST_CHILD_JSON_RPC_VERSION, "id": 1, "method": "tools/list"}).encode())
        assert status == HTTPStatus.OK and json.loads(body)["id"] == 1
        missing_status, _ = _host_child_http_request(process, port, HOST_CHILD_MISSING_ROUTE, data=b"{}")
        assert missing_status == HTTPStatus.NOT_FOUND
        _wait_for_host_child_request_ends(process, 2)
        events = _host_child_events(process.pid)
        assert [(event["surface"], event["operation"]) for event in events if event["event"] == "start"] == [
            ("cli", "mcp"), ("mcp-http", "tools/list"), ("mcp-http", "POST")], events
        assert not any(event["event"] == "end" and event["use_id"] == events[0]["use_id"]
                       for event in events), events
    finally:
        errors = _interrupt_host_child(process)
    assert process.returncode == 130, errors.decode(errors="replace")
    _assert_host_child_events(_host_child_events(process.pid), "mcp", [
        ("mcp-http", "tools/list", "ok"), ("mcp-http", "POST", "not found")])


def test_real_web_command_records_host_and_requests():
    port = _host_child_port()
    process = subprocess.Popen([sys.executable, "-m", "spendguard", "serve", "--port", str(port)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               env={**os.environ, "PYTHONFAULTHANDLER": "1"})
    try:
        status, body = _host_child_http_request(process, port, HOST_CHILD_WEB_HEALTH_ROUTE)
        assert status == HTTPStatus.OK and json.loads(body)["ok"] is True
        missing_status, _ = _host_child_http_request(process, port, HOST_CHILD_MISSING_ROUTE)
        assert missing_status == HTTPStatus.NOT_FOUND
        _wait_for_host_child_request_ends(process, 2)
        events = _host_child_events(process.pid)
        assert [(event["surface"], event["operation"]) for event in events if event["event"] == "start"] == [
            ("cli", "serve"), ("web", HOST_CHILD_WEB_HEALTH_ROUTE), ("web", "(unknown)")], events
        assert not any(event["event"] == "end" and event["use_id"] == events[0]["use_id"]
                       for event in events), events
    finally:
        errors = _interrupt_host_child(process)
    assert process.returncode == 0, errors.decode(errors="replace")
    _assert_host_child_events(_host_child_events(process.pid), "serve", [
        ("web", HOST_CHILD_WEB_HEALTH_ROUTE, "ok"), ("web", "(unknown)", "not found")])


def test_request_ledger_call_belongs_to_request_and_host_resumes():
    from spendguard.interface import mcp_server
    from spendguard.store.call_corpus.calls import record_call
    from spendguard.store.configuration import begin_use, finish_use, read_use_log

    call_ids = []

    def record_standin_call(_arguments):
        call_ids.append(record_call("standin", "standin-model", "chat", 0, outcome="ok"))
        return {"ok": True}

    handler = mcp_server._capture_mcp_request_handler({"standin-tool": ("", {}, record_standin_call)})
    before = read_use_log()["matched"]
    host = begin_use("cli", "mcp")
    try:
        response = handler({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": "standin-tool", "arguments": {}}})
        assert response["result"]["isError"] is False
        assert handler({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"] == {}
        active_rows = read_use_log()["records"][before:]
        assert [(row["surface"], row["operation"], row["outcome"]) for row in active_rows] == [
            ("cli", "mcp", "unfinished"), ("mcp-stdio", "standin-tool", "ok"),
            ("mcp-stdio", "ping", "ok")]
    finally:
        finish_use(host, "ok", exit_code=0)
    rows = read_use_log()["records"][before:]
    assert [row["ledger_call_ids"] for row in rows] == [[], call_ids, []]
    assert [row["outcome"] for row in rows] == ["ok", "ok", "ok"]


def test_cli_records_success_failure_and_unknown_command():
    from spendguard.interface import cli
    from spendguard.store.configuration import read_use_log

    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        assert cli.main(["--help"]) == 0
        assert cli.main(["command-that-does-not-exist"]) == 2
        try:
            cli.main(["use-log", "--limit", "not-a-number"])
        except SystemExit as exc:
            assert exc.code != 0
        else:
            raise AssertionError("expected argument failure")
    rows = read_use_log()["records"]
    assert [row["outcome"] for row in rows[-3:]] == ["ok", "not found", "failed"]
    assert all(row["surface"] == "cli" for row in rows[-3:])
    assert len({row["use_id"] for row in rows[-3:]}) == 3


def test_mcp_tool_records_error_result_once():
    from spendguard.interface import mcp_server
    from spendguard.platform import platform_accessors
    from spendguard.store.configuration import read_use_log

    def working(_arguments):
        return {"answer": True}

    def failing(_arguments):
        raise ValueError("tool failed")

    handle = mcp_server._capture_mcp_request_handler({
        "working": ("", {}, working), "failing": ("", {}, failing),
    })
    before = len(read_use_log()["records"])
    requests = [{"jsonrpc": "2.0", "id": name, "method": "tools/call",
                 "params": {"name": name, "arguments": {"prompt": "private text"}}}
                for name in ("working", "failing")]
    with patch.object(mcp_server, "_arm_and_verify_mcp_daemon_gate"), patch.object(
            platform_accessors, "resolve_register_consumer"), patch.object(
            mcp_server, "handle", handle), patch.object(mcp_server, "_auto_respawn_enabled", return_value=False):
        input_stream = io.StringIO("".join(json.dumps(request) + "\n" for request in requests))
        output_stream = io.StringIO()
        mcp_server.serve_stdio(input_stream, output_stream)
        responses = [json.loads(line) for line in output_stream.getvalue().splitlines()
                     if '"result"' in line]
        assert [response["result"]["isError"] for response in responses] == [False, True]
        server = ThreadingHTTPServer(("127.0.0.1", 0), mcp_server.build_mcp_http_handler())
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            for request in requests:
                with urlopen(Request(f"http://127.0.0.1:{server.server_port}/mcp",
                                     data=json.dumps(request).encode(), method="POST")) as response:
                    assert json.load(response)["result"]["isError"] == (request["params"]["name"] == "failing")
            try:
                urlopen(Request(f"http://127.0.0.1:{server.server_port}/missing", data=b"{}", method="POST"))
            except HTTPError as exc:
                assert exc.code == 404
            else:
                raise AssertionError("expected missing MCP route")
            with urlopen(Request(f"http://127.0.0.1:{server.server_port}/mcp", data=b"{bad-body", method="POST")) as response:
                assert json.load(response)["error"]["code"] == -32700
            try:
                urlopen(Request(f"http://127.0.0.1:{server.server_port}/missing", method="HEAD"))
            except HTTPError as exc:
                assert exc.code == 404
            else:
                raise AssertionError("expected missing MCP route")
        finally:
            server.shutdown()
            server.server_close()
            worker.join()
    rows = read_use_log()["records"][before:]
    assert len(rows) == 7
    assert [row["outcome"] for row in rows] == ["ok", "failed", "ok", "failed", "not found", "failed", "not found"]
    assert [row["surface"] for row in rows] == ["mcp-stdio", "mcp-stdio", "mcp-http", "mcp-http", "mcp-http", "mcp-http", "mcp-http"]
    assert [row["http_status"] for row in rows[2:4]] == [200, 200]
    from spendguard.store.configuration import use_log_path
    assert b"private text" not in use_log_path().read_bytes()


def test_web_records_health_unauthorized_and_bad_body():
    from spendguard.interface import serve
    from spendguard.store.configuration import read_use_log, use_log_path

    server = serve.make_server(port=0, token="private-header-value")
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    before = len(read_use_log()["records"])
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with urlopen(Request(base + "/health", headers={"Authorization": "Bearer private-header-value"})) as response:
            assert response.status == 200
        try:
            urlopen(base + "/health")
        except HTTPError as exc:
            assert exc.code == 401
        else:
            raise AssertionError("expected unauthorized")
        try:
            urlopen(Request(base + "/missing", headers={"Authorization": "Bearer private-header-value"}))
        except HTTPError as exc:
            assert exc.code == 404
        else:
            raise AssertionError("expected missing web route")
        try:
            urlopen(Request(base + "/ask", data=b"{private-prompt", method="POST",
                            headers={"Authorization": "Bearer private-header-value"}))
        except HTTPError as exc:
            assert exc.code == 400
        else:
            raise AssertionError("expected bad JSON")
        try:
            urlopen(Request(base + "/ask", data=json.dumps({"prompt": "", "n": 2}).encode(), method="POST",
                            headers={"Authorization": "Bearer private-header-value"}))
        except HTTPError as exc:
            assert exc.code == 400
        else:
            raise AssertionError("expected missing prompt")
        with patch.object(serve, "_MAX_BODY", 0):
            try:
                urlopen(Request(base + "/ask", data=b"{}", method="POST",
                                headers={"Authorization": "Bearer private-header-value"}))
            except HTTPError as exc:
                assert exc.code == 413
            else:
                raise AssertionError("expected body refusal")
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
    rows = read_use_log()["records"][before:]
    assert [row["outcome"] for row in rows] == ["ok", "unauthorized", "not found", "failed", "failed", "refused"]
    assert rows[4]["arguments"] == {"prompt": {"length": 0}, "n": {"value": 2}}
    assert all(row["surface"] == "web" for row in rows)
    contents = use_log_path().read_bytes()
    assert b"private-header-value" not in contents
    assert b"private-prompt" not in contents


def test_killed_use_and_parallel_rotation_preserve_every_record():
    from spendguard.store.configuration import read_use_log, use_log_path

    program = ("import os,signal; from spendguard.store.configuration import begin_use,finish_use; "
               "state=begin_use('cli',os.environ['USE_LOG_TEST_OPERATION']); "
               "os.kill(os.getpid(),signal.SIGKILL) if os.environ.get('USE_LOG_TEST_KILL') "
               "else finish_use(state,'ok',exit_code=0)")
    env = os.environ.copy()
    env["SPENDGUARD_USE_LOG_MAX_BYTES"] = str(ROTATION_SIZE_BYTES)
    env["USE_LOG_TEST_OPERATION"] = ROTATION_OPERATION
    workers = [subprocess.Popen([sys.executable, "-c", program], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
               for _ in range(ROTATION_PROCESS_COUNT)]
    assert all(worker.wait() == 0 for worker in workers)
    env["USE_LOG_TEST_KILL"] = "1"
    killed = subprocess.run([sys.executable, "-c", program], env=env, capture_output=True)
    assert killed.returncode != 0
    rows = read_use_log(operation=ROTATION_OPERATION)["records"]
    assert len(rows) == ROTATION_PROCESS_COUNT + 1
    assert sum(row["outcome"] == "unfinished" for row in rows) == 1
    assert len({row["use_id"] for row in rows}) == len(rows)
    assert list(use_log_path().parent.glob(use_log_path().name + ".*.gz"))
    assert stat.S_IMODE(use_log_path().stat().st_mode) == 0o600
    assert read_use_log(operation=ROTATION_OPERATION, limit=3)["records"] == rows[-3:]
    assert read_use_log(operation=ROTATION_OPERATION, limit=3)["matched"] == len(rows)


def test_append_retries_when_rotation_removes_open_file():
    from spendguard.store.configuration import begin_use, finish_use, read_use_log, use_log_path
    from spendguard.store.configuration import use_log as log_module

    operation = "append-during-rotation"
    state = begin_use("cli", operation)
    path = use_log_path()
    number = max((number for number, _, _ in log_module._use_segments(path)), default=0) + 1
    pending = path.with_name(f"{path.name}.{number}.pending")
    packed = path.with_name(f"{path.name}.{number}.gz")
    real_write = os.write
    rotated = False

    def rotate_before_write(fd, line):
        nonlocal rotated
        if not rotated:
            rotated = True
            os.replace(path, pending)
            log_module._pack_use_segment(pending, packed)
        return real_write(fd, line)

    with patch.object(log_module, "USE_LOG_LOCK_WAIT_SECONDS", 0), \
            patch.object(log_module.fcntl, "flock", side_effect=BlockingIOError), \
            patch.object(log_module.os, "write", side_effect=rotate_before_write):
        finish_use(state, "ok")
    assert rotated
    rows = read_use_log(operation=operation)["records"]
    assert len(rows) == 1 and rows[0]["outcome"] == "ok", rows


def test_reader_relists_segment_packed_before_open():
    from spendguard.store.configuration import read_use_log, use_log_path
    from spendguard.store.configuration import use_log as log_module

    path = use_log_path()
    number = max((number for number, _, _ in log_module._use_segments(path)), default=0) + 1
    pending = path.with_name(f"{path.name}.{number}.pending")
    packed = path.with_name(f"{path.name}.{number}.gz")
    operation = "packed-before-open"
    timestamp = datetime.now(timezone.utc).isoformat()
    events = [
        {"event": "start", "use_id": operation, "time": timestamp,
         "surface": "cli", "operation": operation},
        {"event": "end", "use_id": operation, "time": timestamp, "outcome": "ok"},
    ]
    pending.write_text("".join(json.dumps(event) + "\n" for event in events))
    real_scan = log_module._scan_use_log_source
    rotated = False

    def pack_before_open(source, starts, retain, filters):
        nonlocal rotated
        if source == pending and not rotated:
            rotated = True
            log_module._pack_use_segment(pending, packed)
        return real_scan(source, starts, retain, filters)

    with patch.object(log_module, "_scan_use_log_source", side_effect=pack_before_open):
        rows = read_use_log(operation=operation)["records"]
    assert rotated
    assert len(rows) == 1 and rows[0]["outcome"] == "ok", rows


def test_reader_relists_live_file_renamed_before_open():
    from spendguard.store.configuration import read_use_log, use_log_path
    from spendguard.store.configuration import use_log as log_module

    path = use_log_path()
    number = max((number for number, _, _ in log_module._use_segments(path)), default=0) + 1
    pending = path.with_name(f"{path.name}.{number}.pending")
    packed = path.with_name(f"{path.name}.{number}.gz")
    operation = "live-renamed-before-open"
    timestamp = datetime.now(timezone.utc).isoformat()
    events = [
        {"event": "start", "use_id": operation, "time": timestamp,
         "surface": "cli", "operation": operation},
        {"event": "end", "use_id": operation, "time": timestamp, "outcome": "ok"},
    ]
    with path.open("a") as stream:
        stream.write("".join(json.dumps(event) + "\n" for event in events))
    real_scan = log_module._scan_use_log_source
    rotated = False

    def rename_before_open(source, starts, retain, filters):
        nonlocal rotated
        if source == path and not rotated:
            rotated = True
            os.replace(path, pending)
            log_module._pack_use_segment(pending, packed)
        return real_scan(source, starts, retain, filters)

    with patch.object(log_module, "_scan_use_log_source", side_effect=rename_before_open):
        rows = read_use_log(operation=operation)["records"]
    assert rotated
    assert len(rows) == 1 and rows[0]["outcome"] == "ok", rows


def test_reader_deduplicates_retried_events_across_segments():
    from spendguard.store.configuration import read_use_log, use_log_path
    from spendguard.store.configuration import use_log as log_module

    path = use_log_path()
    number = max((number for number, _, _ in log_module._use_segments(path)), default=0) + 1
    operation = "repeated-events-across-segments"
    start = {"event": "start", "use_id": operation, "time": datetime.now(timezone.utc).isoformat(),
             "surface": "cli", "operation": operation}
    end = {"event": "end", "use_id": operation, "time": datetime.now(timezone.utc).isoformat(),
           "outcome": "failed"}
    log_module._append_use_record(start)
    pending = path.with_name(f"{path.name}.{number}.pending")
    os.replace(path, pending)
    log_module._pack_use_segment(pending, path.with_name(f"{path.name}.{number}.gz"))
    log_module._append_use_record(start)
    log_module._append_use_record(end)
    next_number = number + 1
    pending = path.with_name(f"{path.name}.{next_number}.pending")
    os.replace(path, pending)
    log_module._pack_use_segment(pending, path.with_name(f"{path.name}.{next_number}.gz"))
    log_module._append_use_record(end)
    rows = read_use_log(operation=operation)["records"]
    assert len(rows) == 1 and rows[0]["outcome"] == "failed", rows


def test_reader_recovers_pending_segment_after_rename_without_pack():
    from spendguard.store.configuration import read_use_log, use_log_path
    from spendguard.store.configuration import use_log as log_module

    path = use_log_path()
    number = max((number for number, _, _ in log_module._use_segments(path)), default=0) + 1
    operation = "pending-after-rename"
    start = {"event": "start", "use_id": operation, "time": datetime.now(timezone.utc).isoformat(),
             "surface": "cli", "operation": operation}
    end = {"event": "end", "use_id": operation, "time": datetime.now(timezone.utc).isoformat(),
           "outcome": "ok"}
    log_module._append_use_record(start)
    log_module._append_use_record(end)
    pending = path.with_name(f"{path.name}.{number}.pending")
    os.replace(path, pending)
    rows = read_use_log(operation=operation)["records"]
    assert len(rows) == 1 and rows[0]["outcome"] == "ok", rows


def test_standin_ledger_calls_link_to_one_use_per_door():
    from spendguard.interface import cli, mcp_server
    from spendguard.store.call_corpus.calls import record_call
    from spendguard.store.configuration import db_path, read_use_log, use_log_path

    call_ids = []

    def standin_command(_arguments):
        call_ids.append(record_call("standin", "standin-model", "chat", 0,
                                    prompt="private-prompt", outcome="ok"))
        return 0

    def standin_tool(_arguments):
        standin_command([])
        return {"ok": True}

    before = len(read_use_log()["records"])
    with patch.object(cli, "_dispatch", standin_command):
        assert cli.main(["standin-command", "--token=private-token"]) == 0
    handler = mcp_server._capture_mcp_request_handler({"standin-tool": ("", {}, standin_tool)})
    result = handler({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": "standin-tool", "arguments": {"header": "private-header"}}})
    assert result["result"]["isError"] is False
    rows = read_use_log()["records"][before:]
    assert len(rows) == 2
    assert [row["ledger_call_ids"] for row in rows] == [[call_ids[0]], [call_ids[1]]]
    with sqlite3.connect(db_path()) as connection:
        assert {row[0] for row in connection.execute("SELECT id FROM calls WHERE id IN (?, ?)", call_ids)} == set(call_ids)
    contents = use_log_path().read_bytes()
    for secret in (b"private-prompt", b"private-token", b"private-header"):
        assert secret not in contents
    for segment in use_log_path().parent.glob(use_log_path().name + ".*.gz"):
        import gzip
        with gzip.open(segment, "rb") as stream:
            contents = stream.read()
        for secret in (b"private-prompt", b"private-token", b"private-header"):
            assert secret not in contents


def test_unwritable_home_warns_once_without_changing_exit_code():
    from spendguard.interface import cli

    original_home = os.environ["SPENDGUARD_HOME"]
    unusable_home = Path(original_home) / "unusable-home-file"
    unusable_home.write_text("occupied")
    output = io.StringIO()
    try:
        os.environ["SPENDGUARD_HOME"] = str(unusable_home)
        with redirect_stdout(io.StringIO()), redirect_stderr(output):
            assert cli.main(["--help"]) == 0
            assert cli.main(["--help"]) == 0
    finally:
        os.environ["SPENDGUARD_HOME"] = original_home
    assert output.getvalue().count("use log write failed") == 1


def test_registered_use_log_reads_match_on_all_three_surfaces():
    from spendguard.interface import cli, mcp_server
    from spendguard.store.configuration import read_use_log

    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        assert cli.main(["--help"]) == 0
    direct = read_use_log(surface="cli", operation="--help", limit=1)
    assert direct["matched"] >= 1 and len(direct["records"]) == 1
    utc_bound = direct["records"][0]["time"].replace("+00:00", "Z")
    assert read_use_log(since=utc_bound, until=utc_bound, operation="--help")["matched"] >= 1
    output = io.StringIO()
    with redirect_stdout(output):
        assert cli.main(["use-log", "--surface", "cli", "--limit", "1"]) == 0
    assert '"matched"' in output.getvalue(), repr(output.getvalue())
    response = mcp_server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "capability_use_log_store_configuration_use_log_read_use_log",
                   "arguments": {"surface": "cli", "operation": "--help", "limit": 1}},
    })
    assert response["result"]["structuredContent"]["matched"] >= 1


def test_recent_record_is_found_when_the_file_time_lags_behind_it():
    """A file system may stamp a file slightly earlier than the time inside the record just written to it."""
    from spendguard.interface import cli
    from spendguard.store.configuration import read_use_log, use_log_path

    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        assert cli.main(["--help"]) == 0
    recorded = read_use_log(surface="cli", operation="--help", limit=1)["records"][0]["time"]
    recorded_ns = round(datetime.fromisoformat(recorded).timestamp() * 1_000_000_000)
    for lag_ns in (4_000_000, 1_000_000_000):
        os.utime(use_log_path(), ns=(recorded_ns - lag_ns, recorded_ns - lag_ns))
        assert read_use_log(since=recorded, until=recorded, operation="--help")["matched"] >= 1, lag_ns


def test_reclaim_protects_live_and_compressed_use_records():
    from spendguard.platform.home_reclaim import RECLAIM_DEFAULT_PROTECTION
    from spendguard.platform.home_reclaim_path_safety import HomeReclaimRefusal, _assert_reclaim_path_safe
    from spendguard.store.configuration import use_log_path

    path = use_log_path()
    assert path.exists()
    segment = path.with_name(path.name + ".1.gz")
    segment.write_text("packed")
    for candidate in (path, segment):
        try:
            _assert_reclaim_path_safe(candidate, path.parent, RECLAIM_DEFAULT_PROTECTION)
        except HomeReclaimRefusal:
            pass
        else:
            raise AssertionError(f"reclaim accepted retained record: {candidate.name}")


def test_cli_use_adds_two_atomic_record_writes():
    from spendguard.interface import cli
    from spendguard.store.configuration import use_log_path

    original_write = os.write
    writes = []

    def observe_write(fd, data):
        writes.append(data)
        return original_write(fd, data)

    with patch("spendguard.store.configuration.use_log.os.write", side_effect=observe_write), redirect_stdout(io.StringIO()):
        assert cli.main(["--help"]) == 0
    assert len(writes) == 2
    assert [json.loads(line)["event"] for line in writes] == ["start", "end"]
    assert use_log_path().exists()


def test_use_log_import_does_not_load_gate_ledger_or_sdk():
    program = ("import sys; import spendguard.store.configuration; before=set(sys.modules); "
               "import spendguard.store.configuration.use_log; "
               "loaded=set(sys.modules)-before; assert not set(sys.argv[1:]).intersection(loaded), "
               "set(sys.argv[1:]).intersection(loaded)")
    result = subprocess.run([sys.executable, "-c", program, *UNWANTED_USE_LOG_IMPORTS], capture_output=True)
    assert result.returncode == 0, result.stderr.decode()


def test_cli_scrubs_option_shaped_text_and_unknown_operation():
    from spendguard.interface import cli
    from spendguard.store.configuration import read_use_log, use_log_path

    private_option = "- summarise private notes"
    unknown_command = "private command with spaces"
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        assert cli.main(["--help", private_option, "--valid_name=private value"]) == 0
        assert cli.main([unknown_command]) == 2
    rows = read_use_log(surface="cli")["records"][-2:]
    assert rows[0]["arguments"]["argument_0"] == {"length": len(private_option)}
    assert rows[0]["arguments"]["--valid_name"] == {"length": len("private value")}
    assert rows[1]["operation"] == "(unknown)"
    assert rows[1]["arguments"]["operation"] == {"length": len(unknown_command)}
    assert private_option.encode() not in use_log_path().read_bytes()
    assert unknown_command.encode() not in use_log_path().read_bytes()


def test_locked_writer_keeps_record_without_waiting_for_lock_release():
    from spendguard.store.configuration import read_use_log, use_log_path

    lock_path = use_log_path().with_name(use_log_path().name + ".lock")
    holder = subprocess.Popen([sys.executable, "-c", (
        "import fcntl,os,sys; fd=os.open(sys.argv[1],os.O_CREAT|os.O_RDWR,0o600); "
        "fcntl.flock(fd,fcntl.LOCK_EX); print('ready',flush=True); sys.stdin.read(1)"
    ), str(lock_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert holder.stdout.readline() == b"ready\n"
        result = subprocess.run([sys.executable, "-c", (
            "from spendguard.store.configuration import begin_use,finish_use; "
            "state=begin_use('cli','locked-writer'); finish_use(state,'ok',exit_code=0)"
        )], capture_output=True, timeout=LOCKED_WRITER_TIMEOUT_SECONDS)
        assert result.returncode == 0, result.stderr.decode()
    finally:
        holder.stdin.write(b"x")
        holder.stdin.close()
        assert holder.wait() == 0
    assert read_use_log(operation="locked-writer")["matched"] == 1


def test_mcp_records_all_methods_and_connection_client():
    from spendguard.interface import mcp_server
    from spendguard.platform import platform_accessors
    from spendguard.store.configuration import read_use_log, use_log_path

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "test", "clientInfo": {"name": "test-client"}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "missing private tool", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "missing private method"},
    ]
    handler = mcp_server._capture_mcp_request_handler({})
    before = read_use_log()["matched"]
    with patch.object(mcp_server, "_arm_and_verify_mcp_daemon_gate"), patch.object(
            platform_accessors, "resolve_register_consumer"), patch.object(
            mcp_server, "handle", handler), patch.object(mcp_server, "_auto_respawn_enabled", return_value=False):
        output = io.StringIO()
        mcp_server.serve_stdio(io.StringIO("".join(json.dumps(req) + "\n" for req in requests)), output)
        server = ThreadingHTTPServer(("127.0.0.1", 0), mcp_server.build_mcp_http_handler())
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            for request in requests:
                with urlopen(Request(f"http://127.0.0.1:{server.server_port}/mcp",
                                     data=json.dumps(request).encode(), method="POST")) as response:
                    assert response.status == 200
        finally:
            server.shutdown()
            server.server_close()
            worker.join()
    rows = read_use_log()["records"][before:]
    assert len(rows) == len(requests) * 2
    assert [row["operation"] for row in rows] == [
        "initialize", "tools/list", "(unknown)", "(unknown)"] * 2
    assert [row.get("client_name") for row in rows[:4]] == ["test-client"] * 4
    assert rows[2]["arguments"]["operation"] == {"length": len("missing private tool")}
    assert rows[3]["arguments"]["operation"] == {"length": len("missing private method")}
    assert b"missing private" not in use_log_path().read_bytes()


def test_cli_none_and_boolean_dispatch_results_follow_exit_semantics():
    from spendguard.interface import cli
    from spendguard.store.configuration import read_use_log

    before = read_use_log()["matched"]
    with patch.object(cli, "_dispatch", side_effect=[None, True, False]):
        assert cli.main(["--help"]) is None
        assert cli.main(["--help"]) is True
        assert cli.main(["--help"]) is False
    rows = read_use_log()["records"][before:]
    assert [row["outcome"] for row in rows] == ["ok", "failed", "ok"]
    assert [row["exit_code"] for row in rows] == [0, 1, 0]


def test_mcp_nonmapping_tool_arguments_preserve_response_and_continue():
    from spendguard.interface import mcp_server
    from spendguard.platform import platform_accessors
    from spendguard.store.configuration import read_use_log

    def reflect_argument_type(arguments):
        return {"type": type(arguments).__name__}

    handler = mcp_server._capture_mcp_request_handler({"reflect-arguments": ("", {}, reflect_argument_type)})
    requests = [{"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {
        "name": "reflect-arguments", "arguments": arguments}}
        for index, arguments in enumerate(([1], "text"), start=1)]
    requests.append({"jsonrpc": "2.0", "id": 3, "method": "ping"})
    before = read_use_log()["matched"]
    with patch.object(mcp_server, "_arm_and_verify_mcp_daemon_gate"), patch.object(
            platform_accessors, "resolve_register_consumer"), patch.object(
            mcp_server, "handle", handler), patch.object(mcp_server, "_auto_respawn_enabled", return_value=False):
        output = io.StringIO()
        mcp_server.serve_stdio(io.StringIO("".join(json.dumps(req) + "\n" for req in requests)), output)
    responses = [json.loads(line) for line in output.getvalue().splitlines() if '"id"' in line]
    assert [response["id"] for response in responses] == [1, 2, 3]
    assert [response["result"]["structuredContent"] for response in responses[:2]] == [
        {"type": "list"}, {"type": "str"}]
    assert responses[2]["result"] == {}
    rows = read_use_log()["records"][before:]
    assert [row["operation"] for row in rows] == ["reflect-arguments", "reflect-arguments", "ping"]


def test_mcp_initialize_nonmapping_params_records_error_and_continues():
    from spendguard.interface import mcp_server
    from spendguard.platform import platform_accessors
    from spendguard.store.configuration import read_use_log

    handler = mcp_server._capture_mcp_request_handler({})
    requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": [1]},
                {"jsonrpc": "2.0", "id": 2, "method": "ping"}]
    before = read_use_log()["matched"]
    with patch.object(mcp_server, "_arm_and_verify_mcp_daemon_gate"), patch.object(
            platform_accessors, "resolve_register_consumer"), patch.object(
            mcp_server, "handle", handler), patch.object(mcp_server, "_auto_respawn_enabled", return_value=False):
        output = io.StringIO()
        mcp_server.serve_stdio(io.StringIO("".join(json.dumps(req) + "\n" for req in requests)), output)
    responses = [json.loads(line) for line in output.getvalue().splitlines() if '"id"' in line]
    assert responses[0]["error"]["code"] == -32602
    assert responses[1]["result"] == {}
    rows = read_use_log()["records"][before:]
    assert [row["operation"] for row in rows] == ["initialize", "ping"]
    assert [row["outcome"] for row in rows] == ["not found", "ok"]


def test_cli_system_exit_none_records_successful_exit():
    from spendguard.interface import cli
    from spendguard.store.configuration import read_use_log

    before = read_use_log()["matched"]
    with patch.object(cli, "_dispatch", side_effect=SystemExit(None)):
        try:
            cli.main(["--help"])
        except SystemExit as exc:
            assert exc.code is None
        else:
            raise AssertionError("expected SystemExit")
    row = read_use_log()["records"][before:][0]
    assert row["outcome"] == "ok"
    assert row["exit_code"] == 0


def test_web_unknown_route_records_only_length():
    from spendguard.interface import serve
    from spendguard.store.configuration import read_use_log, use_log_path

    server = serve.make_server(port=0)
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    route = "/private route"
    try:
        try:
            urlopen(f"http://127.0.0.1:{server.server_port}{route.replace(' ', '%20')}")
        except HTTPError as exc:
            assert exc.code == 404
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
    row = read_use_log(surface="web")["records"][-1]
    assert row["operation"] == "(unknown)"
    assert row["arguments"]["operation"] == {"length": len(route.replace(" ", "%20"))}
    assert b"private" not in use_log_path().read_bytes()


def test_limited_reader_counts_all_and_skips_old_segments():
    from spendguard.interface import mcp_server
    from spendguard.store.configuration import begin_use, finish_use, use_log_path
    from spendguard.store.configuration import use_log as log_module

    original_maximum = os.environ.get("SPENDGUARD_USE_LOG_MAX_BYTES")
    os.environ["SPENDGUARD_USE_LOG_MAX_BYTES"] = str(ROTATION_SIZE_BYTES)
    try:
        for _ in range(USE_LOG_HISTORY_CASES):
            state = begin_use("cli", "history-case")
            finish_use(state, "ok")
    finally:
        if original_maximum is None:
            os.environ.pop("SPENDGUARD_USE_LOG_MAX_BYTES", None)
        else:
            os.environ["SPENDGUARD_USE_LOG_MAX_BYTES"] = original_maximum
    response = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "capability_use_log_store_configuration_use_log_read_use_log", "arguments": {
            "operation": "history-case"}}})
    result = response["result"]["structuredContent"]
    assert result["matched"] == USE_LOG_HISTORY_CASES
    assert len(result["records"]) < result["matched"]
    assert result["bound_applied"] is True
    segments = list(use_log_path().parent.glob(use_log_path().name + ".*.gz"))
    assert segments
    old = segments[0]
    os.utime(old, (0, 0))
    with patch.object(log_module.gzip, "open", wraps=log_module.gzip.open) as opened:
        response = mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "capability_use_log_store_configuration_use_log_read_use_log", "arguments": {
                "since": datetime.now(timezone.utc).isoformat(), "limit": 1}}})
        assert response["result"]["isError"] is False
    assert all(call.args[0] != old for call in opened.call_args_list)


def test_finish_use_reset_failure_cannot_change_cli_result():
    from spendguard.interface import cli
    from spendguard.store.configuration import use_log as log_module

    real_context = log_module._USE_CURRENT
    failing_context = Mock(wraps=real_context)
    failing_context.reset.side_effect = RuntimeError("reset failed")
    try:
        with patch.object(log_module, "_USE_CURRENT", failing_context):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                assert cli.main(["--help"]) == 0
    finally:
        state = real_context.get()
        if state is not None:
            real_context.reset(state["token"])


def test_doctor_reads_latest_event_without_history_scan():
    from spendguard.interface import cli
    from spendguard.store import reference_data
    from spendguard.store.configuration import use_log as log_module

    with patch.object(reference_data, "catalog_read_only_inspection", return_value=contextlib.nullcontext()), \
            patch.object(cli, "cli_core_status", return_value=0), \
            patch("spendguard._wire_every_domain_accessor_resolver"), \
            patch.object(log_module, "read_use_log", side_effect=AssertionError("history scan")), \
            redirect_stdout(io.StringIO()) as output:
        assert cli.main(["doctor"]) == 0
    assert "use log: on" in output.getvalue()


def test_vendor_attempt_worker_links_call_to_active_use():
    from spendguard.interface import cli
    from spendguard.generate.execution import vendor_call, execution_accessors
    from spendguard.store.call_corpus.calls import record_call
    from spendguard.store.configuration import read_use_log

    def standin_adapter(_model, _prompt, **_kwargs):
        record_call("standin", "standin-model", "chat", 0, prompt="private-prompt", outcome="ok")
        return {"text": "done"}

    with patch.object(execution_accessors, "resolve_call", side_effect=standin_adapter):
        def invoke_worker(_arguments):
            assert vendor_call._attempt("standin", "standin-model", "private-prompt", None, 1, 2)["text"] == "done"
            return 0

        with patch.object(cli, "_dispatch", side_effect=invoke_worker):
            assert cli.main(["--help"]) == 0
    rows = read_use_log(operation="--help")["records"][-1:]
    assert len(rows) == 1 and len(rows[0]["ledger_call_ids"]) == 1, rows


if __name__ == "__main__":
    test_real_http_mcp_command_records_host_and_requests()
    test_real_web_command_records_host_and_requests()
    test_real_stdio_mcp_command_records_host_and_requests()
    test_request_ledger_call_belongs_to_request_and_host_resumes()
    test_cli_records_success_failure_and_unknown_command()
    test_mcp_tool_records_error_result_once()
    test_web_records_health_unauthorized_and_bad_body()
    test_killed_use_and_parallel_rotation_preserve_every_record()
    test_reader_relists_segment_packed_before_open()
    test_reader_relists_live_file_renamed_before_open()
    test_reader_deduplicates_retried_events_across_segments()
    test_reader_recovers_pending_segment_after_rename_without_pack()
    test_append_retries_when_rotation_removes_open_file()
    test_standin_ledger_calls_link_to_one_use_per_door()
    test_unwritable_home_warns_once_without_changing_exit_code()
    test_registered_use_log_reads_match_on_all_three_surfaces()
    test_recent_record_is_found_when_the_file_time_lags_behind_it()
    test_reclaim_protects_live_and_compressed_use_records()
    test_cli_use_adds_two_atomic_record_writes()
    test_use_log_import_does_not_load_gate_ledger_or_sdk()
    test_cli_scrubs_option_shaped_text_and_unknown_operation()
    test_locked_writer_keeps_record_without_waiting_for_lock_release()
    test_mcp_records_all_methods_and_connection_client()
    test_cli_none_and_boolean_dispatch_results_follow_exit_semantics()
    test_cli_system_exit_none_records_successful_exit()
    test_mcp_initialize_nonmapping_params_records_error_and_continues()
    test_mcp_nonmapping_tool_arguments_preserve_response_and_continue()
    test_web_unknown_route_records_only_length()
    test_limited_reader_counts_all_and_skips_old_segments()
    test_finish_use_reset_failure_cannot_change_cli_result()
    test_doctor_reads_latest_event_without_history_scan()
    test_vendor_attempt_worker_links_call_to_active_use()
