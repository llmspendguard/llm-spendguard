"""Offline reconciliation scans use the maintenance lifetime budget."""
from contextlib import contextmanager, nullcontext
import os
from types import SimpleNamespace
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reconcile-offline-read-budget-")

from spendguard.analyze.reconciliation import reconcile_estimate_stage, reconcile_gap_ownership
from spendguard.analyze.reconciliation.reconcile_maintenance_owner import RECONCILE_MAINTENANCE_DEFAULT_TIME_BUDGET_S


def expected_reconcile_offline_read_budget():
    return float(os.getenv("SPENDGUARD_RECONCILE_BULK_READ_TIME_BUDGET_S",
                           str(RECONCILE_MAINTENANCE_DEFAULT_TIME_BUDGET_S)))


def test_reconcile_estimate_uses_maintenance_budget():
    assert reconcile_estimate_stage.RECONCILE_BULK_READ_TIME_BUDGET_S == expected_reconcile_offline_read_budget()


def test_reconcile_ownership_uses_maintenance_budget():
    expected = expected_reconcile_offline_read_budget()

    class CapturedOwnershipBudget(Exception):
        pass

    @contextmanager
    def capture_ownership_offline_read_budget(_path, time_budget, *, bulk_chunked):
        assert time_budget == expected
        assert bulk_chunked
        raise CapturedOwnershipBudget
        yield

    with patch.object(reconcile_gap_ownership, "observe_reconcile_read", return_value=nullcontext({})), \
         patch.object(reconcile_gap_ownership, "_ledger_read_connection", capture_ownership_offline_read_budget):
        try:
            reconcile_gap_ownership.apply_reconcile_gap_provider_ownership(SimpleNamespace(db_path=None), None)
        except CapturedOwnershipBudget:
            pass
        else:
            raise AssertionError("ownership did not open the offline read")


if __name__ == "__main__":
    import traceback

    failures = []
    for check in (test_reconcile_estimate_uses_maintenance_budget, test_reconcile_ownership_uses_maintenance_budget):
        try:
            check()
        except (AssertionError, TypeError):
            failures.append(traceback.format_exc())
    if failures:
        print("\n".join(failures))
        raise SystemExit(1)
    print("PASS reconcile offline read budget")
