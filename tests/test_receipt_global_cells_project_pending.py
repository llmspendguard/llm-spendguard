"""A missing project rollup must not hide the published global receipt."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-global-pending-")

import contextlib  # noqa: E402
import datetime  # noqa: E402
import io  # noqa: E402
from unittest.mock import patch  # noqa: E402

from _receipt_rollup_fixture import complete_receipt_fixture_rollup  # noqa: E402
from spendguard import budget  # noqa: E402
from spendguard.analyze.spend_reporting import receipt_cli, receipt_snapshot_reader, receipt_tally  # noqa: E402
from spendguard.manage import admission  # noqa: E402
from spendguard.store.money_ledger import ledger_daily_rollup  # noqa: E402

PENDING_RECEIPT_PROJECT = "global-pending-fixture-project"
PENDING_RECEIPT_AMOUNT = "12.50"
PENDING_RECEIPT_DAY_OFFSET = 1


def test_published_global_cells_survive_project_backfill_pending():
    today = datetime.datetime.now(datetime.timezone.utc)
    closed_day = (today.date() - datetime.timedelta(days=PENDING_RECEIPT_DAY_OFFSET)).isoformat()
    budget._record_spend_event(provider="fixture", model=None, kind="realtime", cost=PENDING_RECEIPT_AMOUNT,
                               source="fixture", dedup_key="global-pending-today", project=PENDING_RECEIPT_PROJECT,
                               occurred_at=today.date().isoformat() + "T12:00:00+00:00")
    complete_receipt_fixture_rollup()
    snapshot = {"as_of": today.isoformat(), "project": PENDING_RECEIPT_PROJECT,
                "tally": receipt_tally.tally(), "est_cells": [], "diagnostics": {}}
    with patch.object(ledger_daily_rollup, "schedule_rollup_fingerprint_audit"):
        budget._record_spend_event(provider="fixture", model=None, kind="realtime", cost="1",
                                   source="fixture", dedup_key="global-pending-closed",
                                   project=PENDING_RECEIPT_PROJECT, occurred_at=closed_day + "T12:00:00+00:00")
    output = io.StringIO()
    with patch.object(receipt_snapshot_reader, "read_receipt_render_snapshot", return_value=snapshot), \
            patch.object(admission, "receipt_flow_project", return_value=PENDING_RECEIPT_PROJECT), \
            contextlib.redirect_stdout(output):
        assert receipt_cli.cli([]) == 0
    rendered = output.getvalue()
    assert PENDING_RECEIPT_AMOUNT in rendered, rendered
    assert "pending" in rendered.lower(), rendered
    assert closed_day in rendered, rendered
    assert "receipt not yet computed" not in rendered.lower(), rendered


if __name__ == "__main__":
    test_published_global_cells_survive_project_backfill_pending()
