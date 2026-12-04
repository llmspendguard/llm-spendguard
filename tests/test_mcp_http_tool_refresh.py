"""HTTP has no server-to-client stream; advertise and explain its refresh contract."""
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


if __name__ == "__main__":
    test_http_refresh_contract_after_schema_change()
    print("OK test_mcp_http_tool_refresh")
