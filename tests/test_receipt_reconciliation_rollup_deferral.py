"""A missing closed-day projection defers reconciliation instead of hiding it."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-recon-rollup-")

from unittest.mock import patch  # noqa: E402

from spendguard.manage.admission import budget  # noqa: E402
from spendguard.store.money_ledger.ledger_receipt_est_rollup import ReceiptRollupNotReady  # noqa: E402

MISSING_ROLLUP_DAY = "2026-01-01"


def test_receipt_reconciliation_propagates_missing_rollup_day():
    missing = ReceiptRollupNotReady(f"project spend rollup awaiting closed day {MISSING_ROLLUP_DAY}")
    with patch.object(budget, "_read_receipt_reconciliation", side_effect=missing):
        try:
            budget.receipt_reconciliation({}, {}, [], project="example")
        except ReceiptRollupNotReady as error:
            assert error is missing
        else:
            raise AssertionError("missing project rollup day must defer receipt")


if __name__ == "__main__":
    test_receipt_reconciliation_propagates_missing_rollup_day()
