"""Regression proofs for receipt reconciliation provenance."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-provenance-regressions-")
import os
import runpy
import sys
import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

from spendguard import budget, receipt
from spendguard.store.spend_search.ledger_read import LedgerTimeBoundRequired

PROOF_PROJECT = "receipt-proof-project"
PROOF_PROVIDER = "openai"
PROOF_ESTIMATE = 7.0
PROOF_PROVIDER_AMOUNT = 3.0
PROOF_MARKER = "(realtime-reconstructed)"
PROOF_TEST_FILE = Path(__file__).with_name("test_reconciled_provider_receipt.py")
PROOF_MAIN_TALLY = Path(__file__).parent / "fixtures" / "receipt_tally_e7bfc413.py"
PROOF_MAIN_RENDER = Path(__file__).parent / "fixtures" / "receipt_render_e7bfc413.py"


def test_provider_receipt_excludes_reconstructed_estimate():
    day = receipt._windows()[0]
    gate_before = receipt.tally(project=PROOF_PROJECT)["api"]["month"]
    budget.record_reconciled(day, PROOF_PROVIDER, PROOF_ESTIMATE, project=PROOF_PROJECT,
                             kind="realtime", model=PROOF_MARKER)
    estimate_only = receipt.tally(project=PROOF_PROJECT)
    assert "api_provenance" not in estimate_only
    assert estimate_only["api"]["month"] == gate_before
    budget.record_reconciled(day, PROOF_PROVIDER, PROOF_PROVIDER_AMOUNT, project=PROOF_PROJECT)
    data = receipt.tally(project=PROOF_PROJECT)
    split = data["api_provenance"]["month"]
    assert split["reconciled_provider"] == PROOF_PROVIDER_AMOUNT
    assert split["api_total"] == split["gate_recorded"] + PROOF_PROVIDER_AMOUNT


def test_gate_and_empty_receipt_omit_provenance():
    modules = []
    for name, path in (("spendguard.analyze.spend_reporting.proof_main_tally", PROOF_MAIN_TALLY),
                       ("spendguard.analyze.spend_reporting.proof_main_render", PROOF_MAIN_RENDER)):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        modules.append(module)
    main_tally, main_render = modules
    for project in (None, PROOF_PROJECT):
        data = receipt.tally(project=project)
        reference = main_tally.tally(project=project)
        assert "api_provenance" not in data
        assert data.keys() == reference.keys(), (data, reference)
        assert receipt.render_tally(data) == main_render.render_tally(reference)
        if project is None:
            from _receipt_rollup_fixture import complete_receipt_fixture_rollup
            complete_receipt_fixture_rollup()
    budget.record_charge(PROOF_PROVIDER, "proof-model", "batch", PROOF_PROVIDER_AMOUNT, project=PROOF_PROJECT)
    complete_receipt_fixture_rollup()
    data = receipt.tally(project=PROOF_PROJECT)
    assert "api_provenance" not in data
    reference = main_tally.tally(project=PROOF_PROJECT)
    assert data.keys() == reference.keys()
    assert receipt.render_tally(data) == main_render.render_tally(reference)
    assert json.dumps(data) == json.dumps(reference), (data, reference)
    with patch('spendguard.reliability.launchd_receipt_health', return_value='health'):
        assert receipt.render_line(data) == main_render.render_line(reference)


def test_reconciliation_requires_each_window_bound():
    for windows in ({"missing": None}, {"valid": receipt._windows()[0], "missing": None}):
        try:
            budget._ledger().receipt_reconciliation_totals(windows, dict.fromkeys(windows, 0), budget._RECONCILED)
        except LedgerTimeBoundRequired:
            continue
        raise AssertionError("missing bound did not raise LedgerTimeBoundRequired")


def test_receipt_case_module_import_has_no_side_effects():
    before = dict(os.environ)
    with patch("tempfile.mkdtemp", side_effect=AssertionError("import created a temporary directory")):
        runpy.run_path(str(PROOF_TEST_FILE), run_name="receipt_provenance_import_proof")
    assert dict(os.environ) == before


if __name__ == "__main__":
    cases = (test_gate_and_empty_receipt_omit_provenance, test_provider_receipt_excludes_reconstructed_estimate,
             test_reconciliation_requires_each_window_bound, test_receipt_case_module_import_has_no_side_effects)
    selected = [case for case in cases if len(sys.argv) == 1 or case.__name__ == sys.argv[1]]
    assert selected
    for case in selected:
        case()
        print(f"PASS {case.__name__}")
