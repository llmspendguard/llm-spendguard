"""Bulk gate evaluations retain each outcome and its sample coverage."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-gate-eval-history-")

from spendguard import bulkgate, ledger_read
from spendguard.interface.cli import ledger_read_cli
from spendguard.interface.mcp_server import handle
import contextlib
import io
import json
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch


def test_gate_eval_history_mcp_contract():
    tools = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
    tool = next(item for item in tools if item["name"] == HISTORY_MCP_TOOL)
    assert {"intent", "signature"} <= set(tool["inputSchema"]["properties"])


HISTORY_MCP_TOOL = "capability_ledger_read_ledger_read_read_gate_eval_history"
HISTORY_CLI_COMMAND = "ledger-read"
HISTORY_CLI_OPERATION = "gate-eval-history"


def test_gate_eval_history_timestamp_projection():
    from spendguard.manage.admission.bulkgate import _initialize_gate_schema

    with sqlite3.connect(":memory:") as connection:
        _initialize_gate_schema(connection)
        connection.execute("INSERT INTO gate_eval_history (status, timestamp) VALUES (?, ?)", ("passed", 1.5))
        columns = {row[1]: row for row in connection.execute("PRAGMA table_xinfo(gate_eval_history)")}
        assert columns["timestamp_utc_ms"][2] == "INTEGER"
        assert columns["timestamp_utc_ms"][6] == 2
        assert connection.execute("SELECT timestamp_utc_ms FROM gate_eval_history").fetchone() == (1500,)


def test_gate_eval_history_cli_declaration():
    from spendguard.interface.capability_cli_help_generation import LEDGER_GATE_EVAL_HISTORY_OPERATION
    assert HISTORY_CLI_OPERATION == LEDGER_GATE_EVAL_HISTORY_OPERATION


def test_gate_eval_history_empty_without_gate_writer():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "ledger.sqlite"
        with sqlite3.connect(path):
            pass
        assert ledger_read.read_gate_eval_history(path=path) == []


def test_gate_eval_workflow_records_excluded_sample():
    signature = "history-empty-workflow"
    intent = "history-empty-intent"
    result = bulkgate.eval_job(signature, "bar", [], model="judge", intent=intent,
                               n_sampled=4, n_judged=0, n_excluded=4)
    assert result["status"] == "could-not-run"
    rows = ledger_read.read_gate_eval_history(intent=intent, signature=signature)
    assert len(rows) == 1
    assert (rows[0]["n_sampled"], rows[0]["n_judged"], rows[0]["n_excluded"]) == (4, 0, 4)


def test_lane_mixed_sample_records_eval_history():
    from spendguard.manage.admission import billed_ceiling_scope, bulkgate as gate_impl, sample_judging
    from spendguard.manage.routing import lane_balance, routing_accessors

    intent = "history-mixed-intent"
    replies = [{"text": "answer"}, {"text": None, "error": "failed", "reason": "dispatch_saturated"}]

    class HistoryWorkflowJob:
        def __init__(self, signature): self.signature = signature
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def note_estimate(self, *args): pass
        def test(self, count, run, verify_fn):
            rows = run(count)
            assert verify_fn(rows)
            return rows
        def eval(self, bar, sample, **kwargs):
            return bulkgate.eval_job(self.signature, bar, sample, **kwargs)

    def judge(*args, **kwargs):
        args[13](args[0], args[1], True, score=0.9, model=args[3])
        return {"pass": True, "score": 0.9}

    with (patch.object(lane_balance, "_preflight_lane_gate_judge"),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gate_eval_model", return_value="judge"),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gated_batch", side_effect=lambda sig, model: HistoryWorkflowJob(sig)),
          patch.object(lane_balance._lane_gate_accessors, "resolve_preview_max", return_value=len(replies)),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
          patch.object(routing_accessors, "resolve_lane_fan_estimate", return_value={"viable": True}),
          patch.object(routing_accessors, "resolve_bulk_delegate", return_value=replies),
          patch.object(billed_ceiling_scope, "gate_eval_model", return_value="judge"),
          patch.object(gate_impl._execution_accessors, "resolve_output_budget", return_value=100),
          patch.object(sample_judging, "_run_whole_sample_eval", side_effect=judge)):
        lane_balance.lane_bulk_gate_workflow(list(range(len(replies))), intent, refuse_billed=True, quality_bar="correct")
    rows = ledger_read.read_gate_eval_history(intent=intent)
    assert len(rows) == 1
    assert (rows[0]["n_sampled"], rows[0]["n_judged"], rows[0]["n_excluded"]) == (2, 1, 1)


def test_gate_eval_history_append_and_filter():
    from spendguard.interface.cli import main
    signature = "history-signature"
    intent = "history-intent"
    bulkgate.record_eval(signature, "bar", True, score=0.9, model="judge",
                         intent=intent, n_sampled=4, n_judged=3, n_excluded=1)
    bulkgate.record_eval(signature, "bar", None, model="judge", failure="judge unavailable",
                         intent=intent, n_sampled=4, n_judged=3, n_excluded=1)
    rows = ledger_read.read_gate_eval_history(intent=intent, signature=signature)
    assert len(rows) == 2
    assert {row["status"] for row in rows} == {"passed", "could-not-run"}
    missing = next(row for row in rows if row["status"] == "could-not-run")
    assert missing["score"] is None
    assert (missing["n_sampled"], missing["n_judged"], missing["n_excluded"]) == (4, 3, 1)
    assert not ledger_read.read_gate_eval_history(intent="another-intent", signature=signature)
    response = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": HISTORY_MCP_TOOL, "arguments": {"intent": intent, "signature": signature}}})
    assert len(response["result"]["structuredContent"]["result"]) == 2
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        assert ledger_read_cli(["gate-eval-history", "--intent", intent, "--signature", signature]) == 0
    assert json.loads(output.getvalue())["returned"] == 2
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        assert main([HISTORY_CLI_COMMAND, HISTORY_CLI_OPERATION,
                     "--intent", intent, "--signature", signature]) == 0
    assert len(json.loads(output.getvalue())["rows"]) == 2


if __name__ == "__main__":
    test_gate_eval_history_mcp_contract()
    test_gate_eval_history_timestamp_projection()
    test_gate_eval_history_cli_declaration()
    test_gate_eval_history_empty_without_gate_writer()
    test_gate_eval_workflow_records_excluded_sample()
    test_lane_mixed_sample_records_eval_history()
    test_gate_eval_history_append_and_filter()
    print("PASS")
