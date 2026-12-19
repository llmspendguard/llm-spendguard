"""External receipt totals read covered closed days without ledger scans."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-receipt-external-rollup-")

import datetime  # noqa: E402
from unittest.mock import patch  # noqa: E402

from spendguard import budget  # noqa: E402
from spendguard.analyze.spend_reporting import receipt_tally  # noqa: E402
from spendguard.store.money_ledger import require_ready_receipt_rollups  # noqa: E402
from spendguard.store.spend_search import ledger_read_accessors  # noqa: E402
from _receipt_rollup_fixture import complete_receipt_fixture_rollup  # noqa: E402

EXTERNAL_WINDOW_DATES = (("2026-05-02", "2026-04-26", "2026-05-01"),
                         ("2026-05-20", "2026-05-14", "2026-05-01"))
EXTERNAL_WEEK_AMOUNT = 1.25
EXTERNAL_MONTH_AMOUNT = 2.5
EXTERNAL_TODAY_AMOUNT = 3.75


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


def test_external_tally_reads_overlapping_windows_once():
    from spendguard.manage.admission import admission_accessors

    # The rolling week can start before or after the calendar month.
    for today, week, month in EXTERNAL_WINDOW_DATES:
        amounts = {week: EXTERNAL_WEEK_AMOUNT, month: EXTERNAL_MONTH_AMOUNT, today: EXTERNAL_TODAY_AMOUNT}
        with patch.object(receipt_tally, "_windows", return_value=(today, week, month)), \
             patch.object(admission_accessors, "resolve_by_day", side_effect=lambda *, kind, since, amounts=amounts:
                          {day: value for day, value in amounts.items() if day >= since}) as read:
            expected = {name: round(sum(value for day, value in amounts.items() if day >= since), 6)
                        for name, since in (("today", today), ("week", week), ("month", month))}
            assert receipt_tally._external_tally() == expected
            read.assert_called_once_with(kind="external", since=min(week, month))


if __name__ == "__main__":
    test_receipt_external_daily_groups_use_closed_rollup()
    test_external_tally_reads_overlapping_windows_once()
