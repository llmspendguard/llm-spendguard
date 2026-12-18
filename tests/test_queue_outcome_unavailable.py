"""Status surfaces preserve uncertainty when outcome history cannot be read."""
import contextlib
import io
import json
import os
import sqlite3

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-outcome-unavailable-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")

from spendguard import lane_queue  # noqa: E402
from spendguard.interface import cli, mcp_server  # noqa: E402

UNAVAILABLE_OUTCOME_TEST_ROW_ID = 42


def prove_queue_outcome_read_error_on_all_surfaces():
    """A missing outcome table is an unavailable read, not proof of absence."""
    def missing_outcome_connection():
        connection = sqlite3.connect(":memory:")
        connection.execute("CREATE TABLE lane_queue (id INTEGER, state TEXT, terminal_reason TEXT, "
                           "created_ts TEXT, updated_ts TEXT, lease_until TEXT, deadline_ts TEXT)")
        return connection

    original = lane_queue._queue_readonly_preview_connection
    lane_queue._queue_readonly_preview_connection = missing_outcome_connection
    row_id = UNAVAILABLE_OUTCOME_TEST_ROW_ID
    try:
        api = lane_queue.queue_row_status(row_id)
        mcp = mcp_server.capability_dispatch_state_operation({"id": row_id})
        with contextlib.redirect_stdout(io.StringIO()) as output:
            assert cli.cli_core_dispatch(["--id", str(row_id), "--json"], "dispatch", []) == 0
        cli_status = json.loads(output.getvalue())
        for status in (api, mcp, cli_status):
            assert status["disposition"] == "indeterminate", status
            assert status["reason"] == "queue_read_unavailable", status
    finally:
        lane_queue._queue_readonly_preview_connection = original


if __name__ == "__main__":
    prove_queue_outcome_read_error_on_all_surfaces()
    print("OK outcome read errors on API, MCP, and CLI")
