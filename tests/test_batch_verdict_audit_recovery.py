"""Regression pins for provider coverage and durable audit verdicts."""
import contextlib
import io
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.analyze.reconciliation import ledger_sync


def test_audit_only_claims_inventoried_provider():
    with tempfile.TemporaryDirectory() as home, patch.object(ledger_sync.config, "HOME", Path(home)):
        audit = ledger_sync.audit_completeness(batches=[])
        assert audit["providers_evaluated"]["openai"]["status"] == "evaluated"
        assert audit["providers_evaluated"]["anthropic"]["status"] == "not evaluated"
        assert "no Anthropic batch audit" in audit["providers_evaluated"]["anthropic"]["reason"]
        rendered = ledger_sync.render_batch_completeness_status(ledger_sync.cached_batch_verdict())
        assert "openai" in rendered and "anthropic" in rendered and "no Anthropic batch audit" in rendered


def test_empty_audit_preserves_owner_verdict():
    with tempfile.TemporaryDirectory() as home, patch.object(ledger_sync.config, "HOME", Path(home)):
        ledger_sync.audit_completeness(batches=[])
        before = (Path(home) / "batch_completeness.json").read_bytes()
        with patch("spendguard.egress.saas_accessors.resolve_saas_connection", return_value={}), \
             patch("spendguard.analyze.reconciliation.reconcile.owner_ok", return_value=(False, "not owner")):
            result = ledger_sync.reconcile_into_ledger(since="2026-12-01")
        assert (Path(home) / "batch_completeness.json").read_bytes() == before
        assert "not evaluated" in str(result)


def test_audit_store_recovers_and_reports_failure():
    with tempfile.TemporaryDirectory() as home, patch.object(ledger_sync.config, "HOME", Path(home)):
        path = Path(home) / "batch_completeness.json"
        path.write_text("invalid json")
        ledger_sync.audit_completeness(batches=[])
        assert json.loads(path.read_text())["providers_evaluated"]["openai"]["status"] == "evaluated"
        output = io.StringIO()
        with patch.object(ledger_sync.config, "HOME", path), contextlib.redirect_stderr(output):
            audit = ledger_sync.audit_completeness(batches=[])
        assert audit["complete"] is True
        assert "verdict was not stored" in output.getvalue()
        assert "Error" in output.getvalue()


def test_anthropic_read_failure_persists_and_renders_incomplete():
    from spendguard.analyze.reconciliation import reconcile_anthropic

    with tempfile.TemporaryDirectory() as home, patch.object(ledger_sync.config, "HOME", Path(home)), \
         patch.object(reconcile_anthropic, "CACHE_PATH", Path(home)):
        audit = ledger_sync.audit_completeness(batches=[])
        saved = ledger_sync.cached_batch_verdict()
        rendered = ledger_sync.render_batch_completeness_status(saved)
        assert audit["complete"] is False and saved["complete"] is False
        assert audit["anthropic"]["error"] in rendered
        assert "not complete" in rendered
        assert "openai" in rendered and "anthropic" in rendered
        assert "no Anthropic batch audit exists" in rendered


if __name__ == "__main__":
    test_audit_only_claims_inventoried_provider()
    test_empty_audit_preserves_owner_verdict()
    test_audit_store_recovers_and_reports_failure()
    test_anthropic_read_failure_persists_and_renders_incomplete()
    print("batch verdict audit recovery: PASS")
