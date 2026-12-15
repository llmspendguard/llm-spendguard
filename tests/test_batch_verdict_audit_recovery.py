"""Regression pins for provider coverage and durable audit verdicts."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-batch-verdict-audit-recovery-')
import contextlib
import io
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.analyze.reconciliation import ledger_sync
from spendguard.analyze.reconciliation import batch_verdict_storage
from spendguard.store.configuration import update_json


def test_audit_only_claims_inventoried_provider():
    with tempfile.TemporaryDirectory() as home, patch.object(ledger_sync.config, "HOME", Path(home)), \
         patch.object(batch_verdict_storage, "active_spendguard_home", return_value=Path(home)):
        audit = ledger_sync.audit_completeness(batches=[])
        assert audit["providers_evaluated"]["openai"]["status"] == "evaluated"
        assert audit["providers_evaluated"]["anthropic"]["status"] == "not evaluated"
        assert "no Anthropic batch audit" in audit["providers_evaluated"]["anthropic"]["reason"]
        rendered = ledger_sync.render_batch_completeness_status(ledger_sync.cached_batch_verdict())
        assert "openai" in rendered and "anthropic" in rendered and "no Anthropic batch audit" in rendered


def test_empty_audit_preserves_owner_verdict():
    with tempfile.TemporaryDirectory() as home, patch.object(ledger_sync.config, "HOME", Path(home)), \
         patch.object(batch_verdict_storage, "active_spendguard_home", return_value=Path(home)):
        ledger_sync.audit_completeness(batches=[])
        before = (Path(home) / "batch_completeness.json").read_bytes()
        with patch("spendguard.egress.saas_accessors.resolve_saas_connection", return_value={}), \
             patch("spendguard.analyze.reconciliation.reconcile.owner_ok", return_value=(False, "not owner")):
            result = ledger_sync.reconcile_into_ledger(since="2026-12-01")
        assert (Path(home) / "batch_completeness.json").read_bytes() == before
        assert "not evaluated" in str(result)


def test_audit_store_recovers_and_reports_failure():
    with tempfile.TemporaryDirectory() as home, patch.object(ledger_sync.config, "HOME", Path(home)), \
         patch.object(batch_verdict_storage, "active_spendguard_home", return_value=Path(home)):
        path = Path(home) / "batch_completeness.json"
        path.write_text("invalid json")
        ledger_sync.audit_completeness(batches=[])
        assert json.loads(path.read_text())["providers_evaluated"]["openai"]["status"] == "evaluated"
        output = io.StringIO()
        with patch.object(batch_verdict_storage, "active_spendguard_home", return_value=path), contextlib.redirect_stderr(output):
            audit = ledger_sync.audit_completeness(batches=[])
        assert audit["complete"] is True
        assert "verdict was not stored" in output.getvalue()
        assert "Error" in output.getvalue()


def test_anthropic_read_failure_persists_and_renders_incomplete():
    from spendguard.analyze.reconciliation import reconcile_anthropic

    with tempfile.TemporaryDirectory() as home, patch.object(ledger_sync.config, "HOME", Path(home)), \
         patch.object(batch_verdict_storage, "active_spendguard_home", return_value=Path(home)), \
         patch.object(reconcile_anthropic, "CACHE_PATH", Path(home)):
        audit = ledger_sync.audit_completeness(batches=[])
        saved = ledger_sync.cached_batch_verdict()
        rendered = ledger_sync.render_batch_completeness_status(saved)
        assert audit["complete"] is False and saved["complete"] is False
        assert audit["anthropic"]["error"] in rendered
        assert "not complete" in rendered
        assert "openai" in rendered and "anthropic" in rendered
        assert "no Anthropic batch audit exists" in rendered


def test_verdict_uses_shared_writer_and_failed_replace_preserves_corrupt_record():
    with tempfile.TemporaryDirectory() as home, patch.object(ledger_sync.config, "HOME", Path(home)), \
         patch.object(batch_verdict_storage, "active_spendguard_home", return_value=Path(home)):
        path = Path(home) / "batch_completeness.json"
        corrupt = "invalid json"
        path.write_text(corrupt)
        output = io.StringIO()
        with patch.object(batch_verdict_storage, "update_json", wraps=update_json, create=True) as writer, \
             patch("os.replace", side_effect=OSError("replacement failed")), contextlib.redirect_stderr(output):
            audit = ledger_sync.audit_completeness(batches=[])
        assert writer.call_count == 1, "verdict storage did not use the configuration writer"
        assert path.read_text() == corrupt
        assert audit["complete"] is True
        assert "verdict was not stored" in output.getvalue()
        assert "replacement failed" in output.getvalue()


if __name__ == "__main__":
    test_audit_only_claims_inventoried_provider()
    test_empty_audit_preserves_owner_verdict()
    test_audit_store_recovers_and_reports_failure()
    test_anthropic_read_failure_persists_and_renders_incomplete()
    test_verdict_uses_shared_writer_and_failed_replace_preserves_corrupt_record()
    print("batch verdict audit recovery: PASS")
