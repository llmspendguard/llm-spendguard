"""Launcher grammars must match package identities without fuzzy substring matching."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-mcp-launcher-identity-")
import shlex
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import mcp_launcher_identity
from spendguard.manage.token_operations.mcp_launcher_identity import MCP_LAUNCHER_EQUIVALENCES, configured_mcp_argv_matches

MCP_FIXTURE_PACKAGE = "fixture-server@latest"
MCP_FIXTURE_ARGUMENTS = ("--workspace=fixture",)
MCP_FIXTURE_REFERENCE = ("npx", "-y", MCP_FIXTURE_PACKAGE, *MCP_FIXTURE_ARGUMENTS)
MCP_FIXTURE_PYTHON_REFERENCE = ("uvx", MCP_FIXTURE_PACKAGE, *MCP_FIXTURE_ARGUMENTS)
MCP_CCOFFLOAD_CAPTURE = Path(__file__).parent / "fixtures" / "mcp_ccoffload_ps_capture.txt"


def check_declared_mcp_launcher_equivalence(launcher, prefix, flags):
    reference = MCP_FIXTURE_REFERENCE if launcher in ("npx", "npm") else MCP_FIXTURE_PYTHON_REFERENCE
    observed = (launcher, *prefix, *flags[:1], MCP_FIXTURE_PACKAGE, *MCP_FIXTURE_ARGUMENTS)
    assert configured_mcp_argv_matches(reference, observed)
    assert not configured_mcp_argv_matches(reference, (*observed[:-2], "other-server", *MCP_FIXTURE_ARGUMENTS))


def test_node_entrypoint_and_argument_identity():
    assert configured_mcp_argv_matches(MCP_FIXTURE_REFERENCE, ("node", "/tmp/bin/fixture-server", *MCP_FIXTURE_ARGUMENTS))
    assert not configured_mcp_argv_matches(MCP_FIXTURE_REFERENCE, ("node", "/tmp/bin/not-fixture-server", *MCP_FIXTURE_ARGUMENTS))
    assert not configured_mcp_argv_matches(MCP_FIXTURE_REFERENCE, ("node", "/tmp/bin/fixture-server", "--other"))


def test_captured_venv_framework_python_identity():
    observed = shlex.split(MCP_CCOFFLOAD_CAPTURE.read_text().split(None, 4)[4])
    version = Path(observed[0]).parents[len(mcp_launcher_identity.MCP_PYTHON_FRAMEWORK_EXECUTABLE) - 1]
    with tempfile.TemporaryDirectory() as temporary:
        venv = Path(temporary)
        (venv / "bin").mkdir()
        (venv / mcp_launcher_identity.MCP_PYTHON_VENV_CONFIGURATION).write_text(f"home = {version / 'bin'}\n")
        configured = [str(venv / "bin" / "python"), *observed[1:]]
        assert configured_mcp_argv_matches(configured, observed)
        assert not configured_mcp_argv_matches(configured, [*observed[:-1], "different.module"])


def test_system_developer_framework_python_identity():
    observed = shlex.split(MCP_CCOFFLOAD_CAPTURE.read_text().split(None, 4)[4])
    version = Path(observed[0]).parents[len(mcp_launcher_identity.MCP_PYTHON_FRAMEWORK_EXECUTABLE) - 1]
    with patch.object(mcp_launcher_identity, "MCP_PYTHON_DEVELOPER_FRAMEWORK_ROOTS", (str(version.parent.parent.parent),)):
        configured = [mcp_launcher_identity.MCP_PYTHON_SYSTEM_LAUNCHERS[0], *observed[1:]]
        assert configured_mcp_argv_matches(configured, observed)
        assert not configured_mcp_argv_matches(configured, [*observed[:-1], "different.module"])


def test_captured_home_framework_python_identity():
    observed = shlex.split(MCP_CCOFFLOAD_CAPTURE.read_text().split(None, 4)[4])
    version = Path(observed[0]).parents[len(mcp_launcher_identity.MCP_PYTHON_FRAMEWORK_EXECUTABLE) - 1]
    configured = [str(version / "bin" / "python3"), *observed[1:]]
    assert configured_mcp_argv_matches(configured, observed)
    assert not configured_mcp_argv_matches(configured, [*observed[:-1], "different.module"])



for launcher_row in MCP_LAUNCHER_EQUIVALENCES:
    check_declared_mcp_launcher_equivalence(*launcher_row)
test_node_entrypoint_and_argument_identity()
test_captured_venv_framework_python_identity()
test_system_developer_framework_python_identity()
test_captured_home_framework_python_identity()
print("OK test_mcp_launcher_identity")
