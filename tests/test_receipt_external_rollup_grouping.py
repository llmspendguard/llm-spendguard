"""External receipt totals read covered closed days without ledger scans."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-receipt-external-rollup-")

import datetime  # noqa: E402
from unittest.mock import patch  # noqa: E402

from spendguard import budget  # noqa: E402
from spendguard.store.money_ledger import require_ready_receipt_rollups  # noqa: E402
from spendguard.store.spend_search import ledger_read_accessors  # noqa: E402
from _receipt_rollup_fixture import complete_receipt_fixture_rollup  # noqa: E402


def test_receipt_external_daily_groups_use_closed_rollup():
    closed = (datetime.date.today() - datetime.timedelta(days=2)).isoformat()
    today = datetime.date.today().isoformat()
    for index, day in enumerate((closed, today)):
        budget._record_spend_event(provider="fixture", model=None, source="fixture", project="external-projection",
                                   kind="external", cost="1.25", occurred_at=day + "T12:00:00+00:00",
                                   dedup_key=f"external-projection-{index}")
    expected = budget.by_day(kind="external", since=closed)
    assert expected[closed] == expected[today] == 1.25
    complete_receipt_fixture_rollup()
    with require_ready_receipt_rollups(), patch.object(
            ledger_read_accessors, "resolve_read_ledger_rows", side_effect=AssertionError("ledger scan")):
        assert budget.by_day(kind="external", since=closed) == expected


if __name__ == "__main__":
    test_receipt_external_daily_groups_use_closed_rollup()
