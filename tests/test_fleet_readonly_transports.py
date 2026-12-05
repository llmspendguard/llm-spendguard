"""CLI and MCP fleet reads preserve every registry row except their own startup presence."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

FLEET_READONLY_MCP_TOOL = "capability_fleet__5_fleet_fleet_summary"
FLEET_READONLY_CLI_SCRIPT = '''import runpy, sys
sys.argv = ["spendguard", "fleet"]
runpy.run_module("spendguard", run_name="__main__")
'''
FLEET_READONLY_BARRIER_SCRIPT = 'print("ready", flush=True); input(); exec(%r)'
FLEET_READONLY_CHILD_SCRIPT = '''import json
from spendguard import mcp_server
request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": %r, "arguments": {}}}
result = mcp_server.handle(request)
assert "error" not in result, result
print(json.dumps(result))
''' % FLEET_READONLY_MCP_TOOL


def snapshot_fleet_excluding_invoker_presence(registry, invoker_pid):
    """The gate registers its own PID before dispatch; that one presence row is exempt."""
    with sqlite3.connect(f"file:{registry}?mode=ro", uri=True) as source, sqlite3.connect(":memory:") as copy:
        source.backup(copy)
        copy.execute("DELETE FROM consumers WHERE pid=?", (invoker_pid,))
        return tuple(copy.iterdump())


def test_fleet_cli_and_mcp_preserve_registry():
    with tempfile.TemporaryDirectory() as temporary:
        environment = dict(os.environ, SPENDGUARD_HOME=temporary, SPENDGUARD_TEST_ISOLATED="1")
        init = subprocess.run([sys.executable, "-c", "from spendguard.platform import fleet; fleet._fleet_db().close()"],
                              env=environment, capture_output=True, text=True, check=False)
        assert init.returncode == 0, init.stderr
        dead = subprocess.Popen([sys.executable, "-c", "pass"], env=environment)
        dead.wait()
        registry = Path(temporary) / "fleet.db"
        differences = []
        for child_script in (FLEET_READONLY_CLI_SCRIPT, FLEET_READONLY_CHILD_SCRIPT):
            with sqlite3.connect(registry) as connection:
                connection.execute("INSERT OR REPLACE INTO consumers(pid,pid_create_time) VALUES(?,?)", (dead.pid, "0"))
            command = [sys.executable, "-c", FLEET_READONLY_BARRIER_SCRIPT % child_script]
            process = subprocess.Popen(command, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True)
            assert process.stdout.readline().strip() == "ready"
            # Force the missing-interpreter case: CLI gate hydration used to
            # register it after the barrier, changing a separate registry row.
            with sqlite3.connect(registry) as connection:
                connection.execute("DELETE FROM registered_interpreters")
            before = snapshot_fleet_excluding_invoker_presence(registry, process.pid)
            stdout, stderr = process.communicate("continue\n")
            assert process.returncode == 0, (command, stdout, stderr)
            if child_script == FLEET_READONLY_CHILD_SCRIPT:
                assert "result" in json.loads(stdout)
            after = snapshot_fleet_excluding_invoker_presence(registry, process.pid)
            if after != before:
                differences.append(("MCP" if child_script == FLEET_READONLY_CHILD_SCRIPT else "CLI", before, after))
        assert not differences, f"fleet transports changed registry: {differences}"



if __name__ == "__main__":
    test_fleet_cli_and_mcp_preserve_registry()
    print("PASS fleet CLI and MCP preserve the registry")
