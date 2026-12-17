"""A timed-out refresh must not publish a partial receipt snapshot."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-refresh-deadline-")

from pathlib import Path  # noqa: E402
from unittest.mock import patch  # noqa: E402

from spendguard.analyze.spend_reporting import receipt_snapshot_materializer, receipt_tally  # noqa: E402
from spendguard.store.spend_search import LedgerQueryDeadline  # noqa: E402

RECEIPT_EXPIRED_BUDGET_SECONDS = 0.0
RECEIPT_ADEQUATE_BUDGET_SECONDS = 60.0
RECEIPT_PREVIOUS_BYTES = b'{"render_snapshot":{"as_of":"previous"}}\n'


def test_receipt_refresh_deadline_preserves_previous_snapshot():
    path = Path(receipt_tally._receipt_aggregate_cache_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(RECEIPT_PREVIOUS_BYTES)
    result = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
        deadline_s=RECEIPT_EXPIRED_BUDGET_SECONDS)
    assert result == {"status": "deferred"}
    assert path.read_bytes() == RECEIPT_PREVIOUS_BYTES


def test_receipt_refresh_interrupted_read_preserves_previous_snapshot():
    path = Path(receipt_tally._receipt_aggregate_cache_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(RECEIPT_PREVIOUS_BYTES)
    with patch.object(receipt_snapshot_materializer, "_est_cells",
                      side_effect=LedgerQueryDeadline(RECEIPT_ADEQUATE_BUDGET_SECONDS)):
        result = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
            deadline_s=RECEIPT_ADEQUATE_BUDGET_SECONDS)
    assert result == {"status": "deferred"}
    assert path.read_bytes() == RECEIPT_PREVIOUS_BYTES


def test_receipt_refresh_adequate_budget_publishes_complete_snapshot():
    path = Path(receipt_tally._receipt_aggregate_cache_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(RECEIPT_PREVIOUS_BYTES)
    result = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
        deadline_s=RECEIPT_ADEQUATE_BUDGET_SECONDS)
    assert result.get("as_of")
    assert path.read_bytes() != RECEIPT_PREVIOUS_BYTES


if __name__ == "__main__":
    test_receipt_refresh_deadline_preserves_previous_snapshot()
    test_receipt_refresh_interrupted_read_preserves_previous_snapshot()
    test_receipt_refresh_adequate_budget_publishes_complete_snapshot()
