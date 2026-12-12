"""SaaS must not transmit partial reconciliation figures as complete."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-saas-reconciliation-source-failure-")
import contextlib
import io
import json
from unittest.mock import patch

from spendguard import ledger_sync
from spendguard.egress import saas


def check_saas_reconciliation_source_failure():
    partial = {"complete": False, "period": {"since": ledger_sync.config.month_start_utc(), "until": None},
               "standing_gap": {"status": "not evaluated"}, "errors": {"openai": "fetch failed"},
               "provider_total": 0.0, "coverage": 100.0, "ungoverned": 0.0}
    sent = []
    command_id = object()
    with (patch.object(saas, "ready", return_value=(True, "")),
          patch.object(saas, "pull_commands", return_value={"commands": [{"id": command_id, "kind": "reconcile"}]}),
          patch.object(ledger_sync, "reconcile_into_ledger", return_value=partial),
          patch.object(saas, "complete_command", side_effect=lambda *args: sent.append(args)),
          patch.object(saas, "push_rollup") as push):
        result = saas.run_commands()
    assert sent and sent[0][1]["complete"] is False, result
    assert sent[0][1]["errors"] == partial["errors"]
    assert sent[0][1]["period"] == partial["period"]
    assert sent[0][1]["standing_gap"] == partial["standing_gap"]
    assert "provider_total" not in sent[0][1] and "coverage" not in sent[0][1]
    push.assert_not_called()

    phases = saas.SAAS_SYNC_PHASE
    def simulate_saas_failed_reconciliation(durations, phase, operation, **kwargs):
        if phase in (phases.readiness, phases.contributor):
            return True, ""
        if phase == phases.batch_reconciliation:
            return partial
        if phase == phases.rollup:
            raise AssertionError("partial reconciliation reached push")
        return {}
    with patch.object(saas, "measure_saas_reconciliation_phase", side_effect=simulate_saas_failed_reconciliation):
        result = saas._sync_with_recovery_scope()
    assert result["reconciliation"] == partial, result
    assert "skipped" in result


def check_reconciliation_unknown_survives_cli_and_mcp():
    from spendguard.interface import mcp_server

    partial = {"complete": False, "gate_attributed": None, "provider_total": None,
               "coverage": None, "ungoverned": None, "errors": {"openai": "fetch failed"}}
    output = io.StringIO()
    with (patch.object(ledger_sync, "reconcile_into_ledger", return_value=partial),
          contextlib.redirect_stdout(output)):
        saas.cmd(["reconcile"])
        response = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "capability_saas__5_ledger_sync_reconcile_into_ledger",
                                                 "arguments": {}}})
    assert "'gate_attributed': None" in output.getvalue()
    result = response["result"]
    assert not result["isError"], result
    assert result["structuredContent"] == partial
    assert json.loads(result["content"][0]["text"]) == partial


check_saas_reconciliation_source_failure()
check_reconciliation_unknown_survives_cli_and_mcp()
print("OK SaaS incomplete reconciliation cannot appear clean")
