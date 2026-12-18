"""Prepare fixture ledgers for tests that exercise complete receipt snapshots."""

import time

RECEIPT_FIXTURE_ROLLUP_BUDGET_SECONDS = 60.0


def complete_receipt_fixture_rollup():
    from spendguard.store import configuration
    from spendguard import ledger
    from spendguard.store.money_ledger import maintain_closed_day_rollups

    ledger.SpendLedger(configuration.db_path())
    deadline = time.monotonic() + RECEIPT_FIXTURE_ROLLUP_BUDGET_SECONDS
    while time.monotonic() < deadline:
        result = maintain_closed_day_rollups(configuration.db_path(), deadline_at=deadline)
        if result["status"] == "complete":
            return
    raise AssertionError("receipt fixture rollup did not complete within its budget")
