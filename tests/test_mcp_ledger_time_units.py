"""MCP ledger dispatch respects absolute-time and calendar-day units."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-mcp-ledger-time-units-")

from pathlib import Path
from tempfile import TemporaryDirectory

from test_consumer_ledger_read_accessors import TEST_PREFIX, _seed_consumer_ledger
from spendguard.interface.mcp_server import capability_ledger_read_operation
from spendguard.store.money_ledger.ledger import LedgerDateBoundaryError


def check_mcp_ledger_time_units():
    with TemporaryDirectory(prefix="spendguard-agent-mcp-time-") as directory:
        path = str(_seed_consumer_ledger(Path(directory)))
        arguments = {"intent_prefix": TEST_PREFIX, "path": path}
        for operation in ("intent-routing-calls", "intent-day-model-billed-split"):
            result = capability_ledger_read_operation(
                {**arguments, "operation": operation, "since": 0})
            assert result["returned"] > 0, operation
        try:
            capability_ledger_read_operation(
                {**arguments, "operation": "intent-day-token-costs", "since_day": 0})
        except LedgerDateBoundaryError as error:
            assert "must be a YYYY-MM-DD date" in str(error)
        else:
            raise AssertionError("a calendar-day bound accepted epoch seconds")


if __name__ == "__main__":
    check_mcp_ledger_time_units()
    print("MCP ledger time units: pass")
