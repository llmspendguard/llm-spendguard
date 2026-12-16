"""The indexed restore-point list is available through each registered surface."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-list-projection-")

from uuid import uuid4
from spendguard import budget  # noqa: F401 - wire admission accessors before importing the implementation
from spendguard.interface import cli, mcp_server
from spendguard.interface.capability_surface_generation import build_capability_api_exports
from spendguard.manage.admission import budget_true_down as td

CAPABILITY_EXPORT = "capability_list_true_down_points_manage_admission_budget_true_down_list_true_down_points"
CLI_COMMAND = "list-true-down-points"
RPC_VERSION = "2.0"
identity = uuid4().hex
point = td.persist_true_down_point({"version": 1, "since": identity, "providers": [identity], "after": []})
exports, _ = build_capability_api_exports()
assert any(row["path"] == str(point) for row in exports[CAPABILITY_EXPORT]()["points"])
assert cli._dispatch([CLI_COMMAND]) == 0
result = mcp_server.handle({"jsonrpc": RPC_VERSION, "id": identity, "method": "tools/call",
                            "params": {"name": CAPABILITY_EXPORT, "arguments": {}}})
assert "error" not in result and not result["result"].get("isError"), result
assert str(point) in str(result["result"])
print("OK true-down list CLI, API, MCP projections")
