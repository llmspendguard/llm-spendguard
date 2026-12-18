"""HTTP has no server-to-client stream; advertise and explain its refresh contract."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-mcp-http-tool-refresh-")
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from spendguard.interface import mcp_server


def test_http_refresh_contract_after_schema_change():
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize"}
    response = mcp_server.handle(request)
    http_response = mcp_server.mcp_http_transport_response(request, response)
    assert http_response["result"]["capabilities"]["tools"]["listChanged"] is False
    with patch("spendguard.platform.platform_accessors.resolve_release_status", return_value={}):
        version = mcp_server.capability_version_operation({})
    assert "reconnect" in version["http_tool_list_refresh"].lower()
    assert "schema" in version["http_tool_list_refresh"].lower()


def test_mcp_entrypoint_served_sha_fresh_interpreter():
    source_root = Path(__file__).resolve().parents[1] / "src"
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join((str(source_root), environment.get("PYTHONPATH", "")))
    probe = (
        "import spendguard.interface.mcp_server\n"
        "from spendguard.platform import platform_accessors\n"
        "assert platform_accessors.resolve_served_sha() is None or isinstance(platform_accessors.resolve_served_sha(), dict)\n"
        "try:\n"
        "    platform_accessors.resolve_unregistered_probe()\n"
        "except RuntimeError as error:\n"
        "    assert 'resolver not wired' in str(error)\n"
        "else:\n"
        "    raise AssertionError('unwired accessor did not fail')\n"
    )
    subprocess.run([sys.executable, "-S", "-c", probe], env=environment, check=True)


if __name__ == "__main__":
    test_http_refresh_contract_after_schema_change()
    test_mcp_entrypoint_served_sha_fresh_interpreter()
    print("OK test_mcp_http_tool_refresh")
