"""The exported snapshot API documents deferred verification and its budget."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)
from spendguard.platform import retain_verified_full_snapshots


def test_snapshot_export_documents_deferred_budget_contract():
    contract = retain_verified_full_snapshots.__doc__
    assert "budget_seconds" in contract and "deferred" in contract and "later invocation" in contract


if __name__ == "__main__":
    test_snapshot_export_documents_deferred_budget_contract()
