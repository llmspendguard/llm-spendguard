"""Offline pins for the stored batch verdict on fast health surfaces."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-batch-verdict-fast-readers-')
import datetime
import json
import os
import sys
import tempfile
from pathlib import Path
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
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")

from spendguard import config, ledger_sync, mcp_server, reliability  # noqa: E402
from spendguard.analyze.reconciliation import reconcile_openai  # noqa: E402
from spendguard.store.money_ledger import ledger  # noqa: E402
from spendguard.store.spend_search import ledger_read  # noqa: E402

PERIOD_A_START = "2026-06-02"
PERIOD_A_END = "2026-06-04"
PERIOD_B_START = "2026-07-01"
BATCH_ID = "fixture-unaccounted-batch"
PROVIDER_ERROR = "fixture unavailable"
NOT_EVALUATED = "batch completeness: not evaluated — run `spendguard saas reconcile`"


def exercise_fast_batch_verdict_surfaces():
    cache = Path(config.HOME) / "batch_completeness.json"
    cache.unlink(missing_ok=True)
    with (patch.object(reliability, "sweep", return_value={"lanes": {}, "metered": {}}),
          patch.object(reconcile_openai, "fetch_batches", side_effect=AssertionError("provider called")) as provider,
          patch.object(ledger.SpendLedger, "query", side_effect=AssertionError("whole ledger read")) as query,
          patch.object(ledger_read, "read_ledger_rows", side_effect=AssertionError("whole ledger read")) as rows):
        missing = mcp_server._tool_health({"run": False})["batch_completeness"]
        assert NOT_EVALUATED in str(missing)
        assert "evaluated providers []" in str(missing)
        assert "not evaluated providers: openai, anthropic" in str(missing)
        assert NOT_EVALUATED in ledger_sync.render_batch_completeness_status(ledger_sync.cached_batch_verdict())
        verdict = {"period": {"since": PERIOD_A_START, "until": PERIOD_A_END},
                   "period_label": PERIOD_A_START, "complete": False,
                   "openai": {"total": 1, "by_status": {}, "counted": 0, "counted_usd": 0.0,
                              "zero_cost": 0, "unaccounted": [BATCH_ID]},
                   "unaccounted_reasons": {BATCH_ID: "no usable usage"},
                   "providers_evaluated": {"openai": {"status": "evaluated"},
                                           "anthropic": {"status": "not evaluated", "reason": PROVIDER_ERROR}},
                   "anthropic": {"error": PROVIDER_ERROR},
                   "standing_gap": {"status": "not evaluated", "reason": PROVIDER_ERROR},
                   "judged_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
        cache.write_text(json.dumps(verdict))
        line = ledger_sync.render_batch_completeness_status(ledger_sync.cached_batch_verdict())
        health = mcp_server._tool_health({"run": False})["batch_completeness"]
        for rendered in (line, str(health)):
            assert PERIOD_A_START in rendered and PERIOD_A_END in rendered
            assert PERIOD_B_START not in rendered
            assert "age" in rendered.lower() or "ago" in rendered.lower()
            assert BATCH_ID in rendered
            assert PROVIDER_ERROR in rendered
        provider.assert_not_called()
        query.assert_not_called()
        rows.assert_not_called()
    print("OK fast batch verdict: missing, period, age and no provider call")


exercise_fast_batch_verdict_surfaces()
