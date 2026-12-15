"""Pin SaaS period routing and the explanation for all-time standing gaps."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-saas-period-verdict-')
import contextlib
import io
from unittest.mock import patch

from spendguard.egress import saas
from spendguard import ledger_sync, config
from spendguard.analyze.reconciliation import reconcile_openai

START = "2026-06-01"


def run_period_command(arguments, audit=None, reconciliation=None):
    output = io.StringIO()
    with (patch.object(ledger_sync, "audit_completeness", side_effect=audit) as audited,
          patch.object(ledger_sync, "reconcile_into_ledger", return_value=reconciliation) as reconciled,
          contextlib.redirect_stdout(output)):
        saas.cmd(arguments)
    return output.getvalue(), audited, reconciled


def pin_saas_period_commands():
    bounded = {"period": {"since": START, "until": None}, "complete": True}
    output, audited, _ = run_period_command(["audit", "--since", START], audit=[bounded])
    audited.assert_called_once_with(since=START)
    assert START in output and '"complete": true' in output
    output, _, reconciled = run_period_command(["reconcile", "--since", START], reconciliation=bounded)
    reconciled.assert_called_once_with(since=START)
    assert START in output and "'complete': True" in output


def pin_saas_all_time_explanation():
    import datetime
    batch = {"id": "old", "status": "completed", "created_at": int(datetime.datetime.fromisoformat("2026-05-01T00:00:00+00:00").timestamp()),
             "usage": {}, "request_counts": {"completed": 1}}
    with (patch.object(config, "month_start_utc", return_value=START),
          patch.object(reconcile_openai, "load_key", return_value="fixture"),
          patch.object(reconcile_openai, "fetch_batches", return_value=[batch]),
          patch("os.path.exists", return_value=False)):
        result = ledger_sync.audit_completeness()
    assert result["period_label"] == "all time"
    assert "standing gap" in result["period_explanation"].lower() and START in result["period_explanation"]


def pin_saas_non_owner_explanation():
    skipped = {"period": {"since": START, "until": None}, "skipped": "not owner",
               "standing_gap": {"status": "not evaluated", "reason": "not the account owner"}}
    output, _, _ = run_period_command(["reconcile", "--since", START], reconciliation=skipped)
    assert "not evaluated" in output and "not the account owner" in output


pin_saas_period_commands()
pin_saas_all_time_explanation()
pin_saas_non_owner_explanation()
print("OK SaaS period verdicts")
