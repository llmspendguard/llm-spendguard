"""Provider batch audits persist their exact period and evaluation status."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-batch-verdict-persistence-')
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

from spendguard.analyze.reconciliation import batch_verdict_storage, ledger_sync


def test_batch_verdict_persistence():
    with tempfile.TemporaryDirectory() as home, patch.object(ledger_sync.config, "HOME", Path(home)), \
         patch.object(batch_verdict_storage, "active_spendguard_home", return_value=Path(home)):
        with patch("spendguard.analyze.reconciliation.reconcile_anthropic.CACHE_PATH", Path(home) / "absent"):
            audit = ledger_sync.audit_completeness(since="2026-12-01", batches=[])
        saved = json.loads((Path(home) / "batch_completeness.json").read_text())
        assert saved["period"] == audit["period"]
        assert saved["complete"] is True
        assert saved["judged_at"]
        prior = saved
        with patch("spendguard.analyze.reconciliation.reconcile_openai.load_key", side_effect=RuntimeError("offline")):
            failed = ledger_sync.audit_completeness(since="2026-12-02")
        saved = json.loads((Path(home) / "batch_completeness.json").read_text())
        assert not failed["complete"]
        assert "offline" in failed["openai"]["error"]
        assert failed["standing_gap"]["status"] == "not evaluated"
        assert saved == prior


def test_sync_uses_inventory_for_verdict():
    import contextlib
    import io
    from unittest.mock import MagicMock
    from spendguard.manage.admission import admission_accessors as budget
    from spendguard.analyze.reconciliation import reconcile_openai, reconcile_anthropic
    from spendguard.analyze.spend_reporting import spend_reporting_accessors

    batch = {"id": "unknown-batch", "status": "completed", "created_at": 1796601600,
             "request_counts": {"completed": 1}}
    with tempfile.TemporaryDirectory() as home, contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(ledger_sync.config, "HOME", Path(home)))
        stack.enter_context(patch.object(batch_verdict_storage, "active_spendguard_home", return_value=Path(home)))
        stack.enter_context(patch.object(reconcile_anthropic, "CACHE_PATH", Path(home) / "absent"))
        stack.enter_context(patch.object(reconcile_openai, "load_key", return_value="key"))
        fetch = stack.enter_context(patch.object(reconcile_openai, "fetch_batches", return_value=[batch]))
        stack.enter_context(patch.object(spend_reporting_accessors, "resolve_openai_by_day", return_value=({"2026-12-07": 10}, 0)))
        stack.enter_context(patch.object(reconcile_anthropic, "cost_by_day", return_value=({}, {})))
        stack.enter_context(patch.object(budget, "resolve_by_day", return_value={"2026-12-07": 10}))
        stack.enter_context(patch.object(budget, "resolve_ledger_start", return_value="2026-12-01"))
        stack.enter_context(patch.object(ledger_sync, "_print_realtime_check"))
        stack.enter_context(patch("spendguard.analyze.reconciliation.workdone.rollup_workdone", MagicMock(return_value=[])))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            ledger_sync.sync("2026-12-01")
        assert "every provider batch is accounted" not in output.getvalue()
        assert "unknown-batch" in output.getvalue()
        assert fetch.call_count == 1
        with patch.object(reconcile_anthropic, "CACHE_PATH", Path(home)):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                ledger_sync.sync("2026-12-01")
        rendered = output.getvalue()
        assert "incomplete" in rendered
        assert "anthropic source read failed" in rendered.lower()
        assert "openai" in rendered.lower() and "anthropic" in rendered.lower()
        assert "no Anthropic batch audit exists" in rendered


if __name__ == "__main__":
    test_batch_verdict_persistence()
    test_sync_uses_inventory_for_verdict()
    print("batch verdict persistence and inventory reuse: PASS")
