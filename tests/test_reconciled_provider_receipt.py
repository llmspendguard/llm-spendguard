"""Signed provider reconciliation is separate from the existing receipt API axis."""
import os
import sys
import tempfile

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-provenance-receipt-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard import budget, receipt  # noqa: E402
from spendguard.analyze.spend_reporting import receipt_render  # noqa: E402

PROVENANCE_PROJECT = "provenance-fixture-project"
PROVENANCE_OTHER_PROJECT = "provenance-fixture-other"
PROVENANCE_CONVERSATION = "provenance-fixture-conversation"
PROVENANCE_GATE = 4.0
PROVENANCE_ADDITION = 6.0
PROVENANCE_SUBTRACTION = 2.0
PROVENANCE_UNATTRIBUTED = 3.0
PROVENANCE_OTHER = 5.0
PROVENANCE_WINDOWS = ("today", "week", "month")


def check_receipt_provenance_identity(receipt_data):
    for window in PROVENANCE_WINDOWS:
        split = receipt_data["api_provenance"][window]
        assert split["gate_recorded"] == receipt_data["api"][window]
        assert split["gate_recorded"] + split["reconciled_provider"] - split["over_attribution"] == split["api_total"]


def gate_only_receipt_unchanged():
    data = receipt.tally(project=PROVENANCE_PROJECT)
    check_receipt_provenance_identity(data)
    without_provenance = {key: value for key, value in data.items() if key != "api_provenance"}
    assert receipt.render_tally(data) == receipt.render_tally(without_provenance)
    assert receipt.render_line(data) == receipt.render_line(without_provenance)
    assert receipt_render._two_axis_table(data) == receipt_render._two_axis_table(without_provenance)


def positive_provider_reconciliation():
    data = receipt.tally(project=PROVENANCE_PROJECT)
    check_receipt_provenance_identity(data)
    split = data["api_provenance"]["month"]
    assert split["gate_recorded"] == PROVENANCE_GATE
    assert split["reconciled_provider"] == PROVENANCE_ADDITION
    assert split["over_attribution"] == 0
    rendered = receipt.render_tally(data)
    assert "gate-recorded $4.00 + reconciled from provider $6.00 - over-attribution $0.00 = $10.00" in rendered
    assert "reconciled from provider" in receipt.render_tree(project=PROVENANCE_PROJECT)
    assert "reconciled from provider" in receipt.render_line(data)


def negative_provider_reconciliation():
    data = receipt.tally(project=PROVENANCE_PROJECT)
    check_receipt_provenance_identity(data)
    split = data["api_provenance"]["month"]
    assert split["reconciled_provider"] == PROVENANCE_ADDITION
    assert split["over_attribution"] == PROVENANCE_SUBTRACTION
    assert "- over-attribution $2.00 = $8.00" in receipt.render_tally(data)


def scoped_provider_reconciliation():
    scoped = receipt.tally(project=PROVENANCE_PROJECT)
    conversation = receipt.tally(conv=PROVENANCE_CONVERSATION)
    all_repos = receipt.tally()
    for data in (scoped, conversation, all_repos):
        check_receipt_provenance_identity(data)
    assert scoped["api"]["month"] == PROVENANCE_GATE
    assert conversation["api"]["month"] == PROVENANCE_GATE
    assert all_repos["api"]["month"] == scoped["api"]["month"]
    assert all_repos["api_provenance"]["month"]["api_total"] == (
        PROVENANCE_GATE + PROVENANCE_ADDITION - PROVENANCE_SUBTRACTION
        + PROVENANCE_UNATTRIBUTED + PROVENANCE_OTHER
    )
    assert all_repos["api_provenance"]["month"]["unattributed_reconciled"] == PROVENANCE_UNATTRIBUTED
    assert "unattributed reconciliation" not in receipt.render_tally(scoped)
    assert "unattributed reconciliation $3.00" in receipt.render_tally(all_repos)


day = receipt._windows()[0]
budget.record_charge("openai", "provenance-fixture-model", "batch", PROVENANCE_GATE,
                     project=PROVENANCE_PROJECT, conv_id=PROVENANCE_CONVERSATION)
failures = []


def run_receipt_provenance_case(case):
    try:
        case()
        print(f"PASS {case.__name__}")
    except (AssertionError, KeyError) as error:
        failures.append(case.__name__)
        print(f"FAIL {case.__name__}: {type(error).__name__}: {error}")


run_receipt_provenance_case(gate_only_receipt_unchanged)
budget.record_reconciled(day, "openai", PROVENANCE_ADDITION, project=PROVENANCE_PROJECT)
run_receipt_provenance_case(positive_provider_reconciliation)
budget.record_reconciled(day, "anthropic", -PROVENANCE_SUBTRACTION, project=PROVENANCE_PROJECT)
run_receipt_provenance_case(negative_provider_reconciliation)
budget.record_reconciled(day, "openai", PROVENANCE_UNATTRIBUTED)
budget.record_reconciled(day, "anthropic", PROVENANCE_OTHER, project=PROVENANCE_OTHER_PROJECT)
run_receipt_provenance_case(scoped_provider_reconciliation)
assert not failures, f"Receipt provenance cases failed: {failures}"
