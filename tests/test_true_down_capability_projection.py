"""The registered restore point reaches the same ledger through every surface."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-restore-capability-")

from datetime import date
from uuid import uuid4

from spendguard import budget, config
from spendguard.interface import cli, mcp_server
from spendguard.interface.capability_surface_generation import build_capability_api_exports
from spendguard.ledger_writer import run_ledger_write
from spendguard.manage.admission import budget_true_down as td

CAPABILITY_EXPORT = "capability_restore_true_down_manage_admission_budget_true_down_restore_true_down_point"
CLI_COMMAND = "restore-true-down"
RPC_VERSION = "2.0"

identity = uuid4().hex
td.record_true_down(date.today().isoformat(), identity, identity, 1, identity)


def read_capability_restore_rows():
    return run_ledger_write(lambda: td.capture_true_down_rows(budget._ledger(), None, None))


before = read_capability_restore_rows()
assert before
exports, _ = build_capability_api_exports()
for surface in ("api", "cli", "mcp"):
    existing = set((config.HOME / "true-down-restore-points").glob("*.json.gz"))
    td.clear_true_down()
    point, = set((config.HOME / "true-down-restore-points").glob("*.json.gz")) - existing
    assert not read_capability_restore_rows()
    if surface == "api":
        assert exports[CAPABILITY_EXPORT](str(point))["restored"] == len(before)
    elif surface == "cli":
        assert cli._dispatch([CLI_COMMAND, "--path", str(point)]) == 0
    else:
        result = mcp_server.handle({"jsonrpc": RPC_VERSION, "id": identity, "method": "tools/call",
                                    "params": {"name": CAPABILITY_EXPORT, "arguments": {"path": str(point)}}})
        assert "error" not in result and not result["result"].get("isError"), result
    assert read_capability_restore_rows() == before
print("OK true-down restore CLI, API, and MCP projections")
