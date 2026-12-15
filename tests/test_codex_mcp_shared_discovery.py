"""Regression coverage for the shared Codex MCP configuration boundary."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-mcp-shared-discovery-")
import ast
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.store.configuration.codex_mcp_configuration import CODEX_CONFIG_FILENAME, read_codex_mcp_configuration
from spendguard.generate.execution import codex_exec
from spendguard.manage.token_operations.mcp_orphan_inventory import read_configured_mcp_commands, scan_configured_mcp_orphans

FIXTURE = '''[mcp_servers.spaced]
command = "fixture-command"
args = ["argument with spaces"]
[mcp_servers.remote]
url = "https://example.invalid/service"
[mcp_servers.disabled]
command = "disabled-command"
enabled = false
'''
MALFORMED = '\n[mcp_servers.broken]\ncommand = "broken"\nargs = "not a list"\n'
ROOT = Path(__file__).resolve().parents[1]
READER = ROOT / "src/spendguard/store/configuration/codex_mcp_configuration.py"


def test_codex_shared_mcp_discovery():
    with TemporaryDirectory() as directory, patch.dict(os.environ, {"CODEX_HOME": directory}):
        path = Path(directory) / CODEX_CONFIG_FILENAME
        path.write_text(FIXTURE)
        records, _ = read_codex_mcp_configuration()
        assert records["spaced"].argv == ("fixture-command", "argument with spaces")
        assert records["remote"].transport == "http"
        assert not records["disabled"].enabled
        commands = read_configured_mcp_commands()
        assert commands == {"spaced": ["fixture-command", "argument with spaces"], "disabled": ["disabled-command"]}
        signatures, ports = codex_exec._codex_stdio_reap_policy(os.environ)
        assert any(args == ("argument with spaces",) for _, args in signatures)
        assert len(signatures) == 2 and ports == {443}
        with patch.object(codex_exec.config if hasattr(codex_exec, "config") else __import__("spendguard.config", fromlist=["config"]), "_cfg_get", return_value=[]):
            flags = codex_exec._mcp_disable_flags()
        assert len(flags) == 4 and all("remote" not in flag for flag in flags)
        path.write_text(FIXTURE + MALFORMED)
        for reader in (read_configured_mcp_commands, lambda: codex_exec._codex_stdio_reap_policy(os.environ), codex_exec._mcp_disable_flags):
            try:
                reader()
            except ValueError as exc:
                assert "broken" in str(exc) and "args" in str(exc)
            else:
                raise AssertionError("malformed entry was accepted")
        sections = []
        scan_configured_mcp_orphans(snapshot_reader=lambda: {}, protected_reader=lambda: set(),
                                    peer_probe=lambda *_: (None, ""), sections=sections)
        assert sections[0]["status"] == "unavailable" and "broken" in sections[0]["error"]


def test_codex_mcp_single_reader_guard():
    for path in (ROOT / "src").rglob("*.py"):
        if path == READER:
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if isinstance(node.func.value, ast.Name) and node.func.value.id in {"tomllib", "tomli"} and node.func.attr == "load":
                    function = next((n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.lineno <= node.lineno <= n.end_lineno), tree)
                    assert not any(isinstance(n, ast.Constant) and n.value == "mcp_servers" for n in ast.walk(function)), path
                    assert not any(isinstance(n, ast.Name) and n.id == "CODEX_CONFIG_FILENAME" for n in ast.walk(function)), path
                    assert not any(isinstance(n, ast.Constant) and isinstance(n.value, str)
                                   and ".codex/" in n.value and n.value.endswith(CODEX_CONFIG_FILENAME)
                                   for n in ast.walk(function)), path
            if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "mcp_servers":
                assert not isinstance(node.value, ast.Call) or not (isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "load"), path


if __name__ == "__main__":
    test_codex_shared_mcp_discovery()
    test_codex_mcp_single_reader_guard()
    print("PASS: shared Codex MCP discovery and single-reader guard")
