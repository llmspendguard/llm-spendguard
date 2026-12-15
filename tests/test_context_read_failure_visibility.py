"""The residency hook and receipt must expose ledger read failures."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-context-read-failure-visibility-")
import contextlib
import io
from unittest.mock import patch

from spendguard import claudecode, compaction, config
from spendguard.analyze.spend_reporting import receipt_emit
from spendguard.manage.admission import residency_gate
from spendguard.store.spend_search.ledger_read_contracts import LedgerReadError


def test_residency_hook_names_ledger_failure_without_blocking():
    with patch.object(config, "disabled", return_value=False), \
            patch.object(residency_gate, "_residency_configured_boolean", return_value=True), \
            patch.object(claudecode, "context_trajectory", side_effect=LedgerReadError("fixture")), \
            patch.dict("os.environ", {"SPENDGUARD_HOOK_HOST": "claude"}):
        result = residency_gate.evaluate_posttooluse({"session_id": "fixture"})
    assert "LedgerReadError" in result["systemMessage"]
    assert "permissionDecision" not in str(result)


def test_receipt_compaction_hint_names_ledger_failure(tmp_path):
    errors = io.StringIO()
    with contextlib.redirect_stderr(errors), patch.object(config, "HOME", tmp_path), \
            patch.object(compaction, "measured_explicit_compaction_ratio", return_value=(None, 0)), \
            patch.object(claudecode, "measured_compaction_ratio", side_effect=LedgerReadError("fixture")):
        hint = receipt_emit._compaction_hint()
    assert hint["k"] is None
    assert "LedgerReadError" in errors.getvalue()
    assert not (tmp_path / "compaction_hint.json").exists()


if __name__ == "__main__":
    from pathlib import Path
    from tempfile import TemporaryDirectory

    test_residency_hook_names_ledger_failure_without_blocking()
    print("PASS test_residency_hook_names_ledger_failure_without_blocking")
    with TemporaryDirectory() as fixture_directory:
        test_receipt_compaction_hint_names_ledger_failure(Path(fixture_directory))
    print("PASS test_receipt_compaction_hint_names_ledger_failure")
