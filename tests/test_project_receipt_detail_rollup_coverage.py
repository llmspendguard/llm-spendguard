"""Project receipt detail reads must defer when closed-day coverage is absent."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-project-detail-rollup-")

import datetime  # noqa: E402
import sqlite3  # noqa: E402
from pathlib import Path  # noqa: E402
from tempfile import TemporaryDirectory  # noqa: E402
from unittest.mock import patch  # noqa: E402

from spendguard import ledger  # noqa: E402
from spendguard.manage.admission import budget  # noqa: E402
from spendguard.store.money_ledger import ReceiptRollupNotReady, require_ready_receipt_rollups  # noqa: E402

PROJECT = "detail-fixture-project"
CLOSED_DAY = (datetime.date.today() - datetime.timedelta(days=2)).isoformat()
TOKEN_VALUES = (100, 20, 10)
NANO_PER_DOLLAR = 1_000_000_000


def test_project_receipt_details_defer_for_unbuilt_day():
    with TemporaryDirectory() as directory:
        path = str(Path(directory) / "ledger.db")
        reader = ledger.SpendLedger(path)
        with sqlite3.connect(path) as connection:
            reader._conn = connection
            with patch.object(budget, "_ledger", return_value=reader), require_ready_receipt_rollups():
                for read in (lambda: budget.input_cache_split.__wrapped__(since=CLOSED_DAY, project=PROJECT),
                             lambda: budget._read_receipt_reconciliation.__wrapped__(
                                 {"month": CLOSED_DAY}, {"month": 0}, project=PROJECT)):
                    try:
                        read()
                    except ReceiptRollupNotReady as error:
                        assert CLOSED_DAY in str(error)
                    else:
                        raise AssertionError("unbuilt project detail day must defer receipt")


def test_project_receipt_detail_totals_match_ledger_with_live_day():
    from spendguard.store.money_ledger.ledger_daily_rollup import reporting_rollup_open_day
    from spendguard.store.money_ledger import ledger_project_spend_rollup as projection
    from spendguard.store.spend_search import ledger_read_accessors

    with TemporaryDirectory() as directory:
        path = str(Path(directory) / "ledger.db")
        reader = ledger.SpendLedger(path)
        open_day = reporting_rollup_open_day(reader._daily_rollup_settings.spend_daily_rollup_reporting_timezone())
        with sqlite3.connect(path) as connection:
            reader._conn = connection
            connection.create_aggregate("dec_sum", 1, ledger._DecSum)
            for index, (day, amount, reconciled) in enumerate(((CLOSED_DAY, 2, 0), (CLOSED_DAY, -1, 1),
                                                                 (open_day, 3, 0), (open_day, 4, 1))):
                connection.execute("INSERT INTO spend_events "
                                   "(id,day,project_primary,batch_usd,batch_usd_nano,reconciled,recon_marker,"
                                   "in_tok,cache_read_tok,cache_write_tok) VALUES (?,?,?,?,?,?,?,?,?,?)",
                                   (str(index), day, PROJECT, str(amount), amount * NANO_PER_DOLLAR, reconciled,
                                    budget._RECONCILED if reconciled else None, *TOKEN_VALUES))
            connection.commit()
            with patch.object(budget, "_ledger", return_value=reader):
                grouped_arguments = dict(cols=ledger.LLM_USD_COLS, filt="COALESCE(reconciled,0)=0",
                                         since=CLOSED_DAY, where={"project_primary": PROJECT},
                                         int_cols=["in_tok", "cache_read_tok", "cache_write_tok"])
                expected_groups = reader.sum_by("day", **grouped_arguments)
                expected_cache = budget.input_cache_split.__wrapped__(since=CLOSED_DAY, project=PROJECT)
                expected_recon = budget._read_receipt_reconciliation.__wrapped__(
                    {"month": CLOSED_DAY}, {"month": 5}, project=PROJECT)
                projection._initialize_project_spend_rollup(connection, ledger.SPEND_EVENT_NANO_COLUMNS)
                projection._rebuild_project_spend_day(connection, CLOSED_DAY, ledger.SPEND_EVENT_NANO_COLUMNS,
                                                       ledger.spend_event_nano_expression)
                connection.execute(f"UPDATE {projection.PROJECT_SPEND_STATE_TABLE} SET cursor=? WHERE singleton=1",
                                   ((datetime.date.fromisoformat(open_day) - datetime.timedelta(days=1)).isoformat(),))
                connection.commit()
                with require_ready_receipt_rollups(), patch.object(
                        ledger_read_accessors, "resolve_read_ledger_rows", side_effect=AssertionError("history scan")):
                    assert reader.sum_by("day", **grouped_arguments) == expected_groups
                    assert budget.input_cache_split.__wrapped__(since=CLOSED_DAY, project=PROJECT) == expected_cache
                    assert budget._read_receipt_reconciliation.__wrapped__(
                        {"month": CLOSED_DAY}, {"month": 5}, project=PROJECT) == expected_recon
                assert expected_cache["input_tok"] == 2 * sum(TOKEN_VALUES)
                assert expected_recon["month"]["reconciled_provider"] == 4
                assert expected_recon["month"]["over_attribution"] == 1


if __name__ == "__main__":
    test_project_receipt_details_defer_for_unbuilt_day()
    test_project_receipt_detail_totals_match_ledger_with_live_day()
