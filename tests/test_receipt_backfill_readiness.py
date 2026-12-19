"""A receipt refresh must not fall back to unbuilt closed-day projections."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-backfill-readiness-")

import datetime  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest.mock import patch  # noqa: E402

from spendguard import budget  # noqa: E402
from spendguard.analyze.spend_reporting import receipt_snapshot_materializer, receipt_tally  # noqa: E402
from spendguard.store.money_ledger import ledger_daily_rollup  # noqa: E402
from spendguard.store.money_ledger import ReceiptRollupNotReady  # noqa: E402

READINESS_FIXTURE_CLOSED_DAY_OFFSET = 1
READINESS_FIXTURE_BUDGET_SECONDS = 60.0
READINESS_FIXTURE_PRIOR_SNAPSHOT = b'{"render_snapshot":{"as_of":"previous"}}\n'
READINESS_FIXTURE_PROJECT = "receipt-readiness-project"


def test_receipt_refresh_defers_without_scanning_unbuilt_closed_days():
    closed_day = (datetime.datetime.now(datetime.timezone.utc).date()
                  - datetime.timedelta(days=READINESS_FIXTURE_CLOSED_DAY_OFFSET)).isoformat()
    path = Path(receipt_tally._receipt_aggregate_cache_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(READINESS_FIXTURE_PRIOR_SNAPSHOT)
    with patch.object(ledger_daily_rollup, "schedule_rollup_fingerprint_audit"):
        budget._record_spend_event(provider="fixture", model=None, kind="est_chat", cost="1",
                                   source="fixture", dedup_key="receipt-readiness-fixture",
                                   occurred_at=closed_day + "T12:00:00+00:00")
        with patch.object(receipt_snapshot_materializer, "_est_cells", return_value=[]) as cells:
            result = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
                deadline_s=READINESS_FIXTURE_BUDGET_SECONDS)
    assert result["status"] == "deferred"
    assert result["reason"] == "rollup_backfill_incomplete"
    cells.assert_not_called()
    assert path.read_bytes() == READINESS_FIXTURE_PRIOR_SNAPSHOT


def test_receipt_refresh_names_project_day_when_tally_defers():
    closed_day = (datetime.datetime.now(datetime.timezone.utc).date()
                  - datetime.timedelta(days=READINESS_FIXTURE_CLOSED_DAY_OFFSET)).isoformat()
    failure = ReceiptRollupNotReady(f"project spend rollup awaiting closed day {closed_day}")
    with patch.object(receipt_snapshot_materializer, "_materialize_receipt_snapshot", side_effect=failure):
        result = receipt_snapshot_materializer.refresh_receipt_render_snapshot(
            deadline_s=READINESS_FIXTURE_BUDGET_SECONDS)
    assert result["status"] == "deferred"
    assert result["reason"] == "rollup_backfill_incomplete"
    assert closed_day in result["detail"]




if __name__ == "__main__":
    test_receipt_refresh_defers_without_scanning_unbuilt_closed_days()
    test_receipt_refresh_names_project_day_when_tally_defers()
