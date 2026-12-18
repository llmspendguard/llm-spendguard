"""A receipt refresh must not fall back to unbuilt closed-day projections."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-backfill-readiness-")

import datetime  # noqa: E402
import time  # noqa: E402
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


def test_global_receipt_survives_project_rollup_deferral_and_recovers():
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup
    from spendguard.manage import admission

    complete_receipt_fixture_rollup()
    original_tally = receipt_snapshot_materializer.tally

    def project_rollup_unavailable(project=None, conv=None):
        if project == READINESS_FIXTURE_PROJECT:
            raise ReceiptRollupNotReady("project rollup pending")
        return original_tally(project=project, conv=conv)

    with patch.object(admission, "receipt_flow_project", return_value=READINESS_FIXTURE_PROJECT):
        with patch.object(receipt_snapshot_materializer, "tally", side_effect=project_rollup_unavailable):
            deadline = time.monotonic() + READINESS_FIXTURE_BUDGET_SECONDS
            while True:
                snapshot = receipt_snapshot_materializer.refresh_receipt_render_snapshot(deadline_s=READINESS_FIXTURE_BUDGET_SECONDS)
                if snapshot.get("reason") != "generation_changed":
                    break
                assert time.monotonic() < deadline
        assert "tally" in snapshot, snapshot
        assert "error" not in snapshot["tally"]
        assert "ReceiptRollupNotReady" in snapshot["project_tallies"][READINESS_FIXTURE_PROJECT]["error"]
        recovered = receipt_snapshot_materializer.refresh_receipt_render_snapshot(deadline_s=READINESS_FIXTURE_BUDGET_SECONDS)
        assert "error" not in recovered["project_tallies"][READINESS_FIXTURE_PROJECT]


if __name__ == "__main__":
    test_receipt_refresh_defers_without_scanning_unbuilt_closed_days()
    test_receipt_refresh_names_project_day_when_tally_defers()
    test_global_receipt_survives_project_rollup_deferral_and_recovers()
