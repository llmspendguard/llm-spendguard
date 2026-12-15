"""The provider inventory, rather than matching dollars, decides batch completeness."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-batch-verdict-surface-agreement-')
import contextlib
import datetime
import io
import os
import sys
import tempfile
from unittest.mock import patch

ISOLATED_HOME_ARG = "--batch-verdict-isolated-home"
if len(sys.argv) > 1 and sys.argv[1] == ISOLATED_HOME_ARG:
    os.environ["SPENDGUARD_HOME"] = sys.argv[2]
    del sys.argv[1:3]
else:
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-batch-verdict-")
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.execv(sys.executable, [sys.executable, sys.argv[0], ISOLATED_HOME_ARG,
                              os.environ["SPENDGUARD_HOME"], *sys.argv[1:]])

from spendguard import backfill, conv  # noqa: E402
from spendguard.analyze.reconciliation import ledger_sync, reconcile_estimate_stage, reconcile_gap_ownership, reconcile_openai  # noqa: E402
from spendguard.analyze.spend_reporting import spend_reporting_accessors  # noqa: E402
from spendguard.egress import saas, saas_accessors  # noqa: E402
from spendguard.manage.admission import admission_accessors  # noqa: E402

PERIOD_START = "2026-06-02"
EARLIER_DAY = "2026-06-01"
BATCH_ID = "fixture-missing-usage"
MODEL = "fixture-model"
AMOUNT = 12.0
REQUESTS = 1


def exercise_batch_surface_agreement(batch_day):
    timestamp = int(datetime.datetime.fromisoformat(batch_day).replace(tzinfo=datetime.timezone.utc).timestamp())
    batches = [{"id": BATCH_ID, "status": "completed", "created_at": timestamp,
                "endpoint": "/fixture", "model": MODEL, "usage": {},
                "request_counts": {"completed": REQUESTS}}]
    billed = [("openai", MODEL, AMOUNT, REQUESTS, 0, PERIOD_START, "fixture-priced")]
    down = {"trued_down": 0.0, "by_model": {}, "read_gaps": {}, "unpriced_incomplete": []}
    day_totals = {PERIOD_START: AMOUNT}
    stream = io.StringIO()
    with (patch.object(reconcile_openai, "load_key", return_value="fixture"),
          patch.object(reconcile_openai, "fetch_batches", return_value=batches) as fetch,
          patch.object(ledger_sync, "_provider_batch_by_day", return_value=(day_totals, 0)),
          patch.object(admission_accessors, "resolve_by_day", side_effect=lambda kind, **kw: day_totals if kind == "batch" else {}),
          patch.object(admission_accessors, "resolve_ledger_start", return_value=PERIOD_START),
          patch.object(backfill, "_openai_rows", return_value=billed),
          patch.object(backfill, "_anthropic_rows", return_value=[]),
          patch.object(spend_reporting_accessors, "resolve_openai_by_day", return_value=(day_totals, 0)),
          patch("spendguard.analyze.reconciliation.reconcile_anthropic.cost_by_day", return_value=({}, {})),
          patch.object(reconcile_gap_ownership, "migrate_reconcile_gap_provider_ownership", return_value={"unowned": []}),
          patch.object(saas_accessors, "resolve_saas_connection", return_value={}),
          patch.object(ledger_sync, "true_down", return_value=down),
          patch.object(conv, "batch_project_map", return_value={}),
          patch.object(reconcile_estimate_stage, "iter_reconcile_gate_project_days", return_value=iter([])),
          patch.object(admission_accessors, "resolve_clear_reconciled"),
          patch.object(admission_accessors, "resolve_record_reconciled"),
          contextlib.redirect_stdout(stream)):
        ledger_sync.sync(since=PERIOD_START)
        sync_text = stream.getvalue()
        stream.seek(0); stream.truncate()
        saas.cmd(["audit", "--since", PERIOD_START])
        audit_text = stream.getvalue()
        stream.seek(0); stream.truncate()
        saas.cmd(["reconcile", "--since", PERIOD_START])
        reconcile_text = stream.getvalue()
    assert fetch.call_count == 3
    assert "every provider batch is accounted" not in sync_text
    assert "100% dollar coverage" in sync_text
    if batch_day == PERIOD_START:
        assert BATCH_ID in sync_text and BATCH_ID in audit_text and BATCH_ID in reconcile_text
        assert '"complete": false' in audit_text and "'complete': False" in reconcile_text
    else:
        assert "standing gap" in sync_text.lower() and "standing_gap" in audit_text and "standing_gap" in reconcile_text
        assert "UNKNOWN" in sync_text and "UNKNOWN" in audit_text and "UNKNOWN" in reconcile_text


exercise_batch_surface_agreement(PERIOD_START)
exercise_batch_surface_agreement(EARLIER_DAY)
print("OK batch surface agreement: matching priced dollars, in-period and standing gaps")
