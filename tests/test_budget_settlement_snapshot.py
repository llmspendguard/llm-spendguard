"""A committed input floor cannot slip between a measured total and the unfinished calls it carries."""
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)
os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"

from spendguard import budget, calls, config, ledger_read

BUDGET_SNAPSHOT_FLOOR = 0.25
BUDGET_SNAPSHOT_DAY = budget._utc().strftime("%Y-%m-%d")
BUDGET_SNAPSHOT_SCOPES = ("read-only-snapshot", "conversation-snapshot")
BUDGET_SNAPSHOT_CALL_INSERT = """INSERT INTO calls
    (ts,project,settlement_complete,input_cost_floor) VALUES (?,?,0,?)"""
BUDGET_SNAPSHOT_EVENT_INSERT = """INSERT INTO spend_events
    (id,day,source,realtime_usd,project_primary,conv_id,status,is_meta,reconciled)
    VALUES (?,?,?,?,?,?,'posted',0,0)"""


def test_budget_coverage_and_spend_share_snapshot_during_incomplete_write():
    budget._ledger()
    calls._calls_db()
    snapshot_path = config.db_path()
    original_unfinished_read = ledger_read._read_unfinished_call_exposure
    for snapshot_scope in BUDGET_SNAPSHOT_SCOPES:
        def commit_incomplete_snapshot_settlement(snapshot_scope=snapshot_scope):
            with sqlite3.connect(snapshot_path) as snapshot_writer:
                snapshot_writer.execute(BUDGET_SNAPSHOT_CALL_INSERT,
                                        (BUDGET_SNAPSHOT_DAY, snapshot_scope, BUDGET_SNAPSHOT_FLOOR))
                snapshot_writer.execute(BUDGET_SNAPSHOT_EVENT_INSERT,
                                        (snapshot_scope, BUDGET_SNAPSHOT_DAY, snapshot_scope,
                                         str(BUDGET_SNAPSHOT_FLOOR), snapshot_scope, snapshot_scope))

        def insert_floor_before_unfinished_read(*args, commit=commit_incomplete_snapshot_settlement, **kwargs):
            with ThreadPoolExecutor() as snapshot_pool:
                snapshot_pool.submit(commit).result()
            return original_unfinished_read(*args, **kwargs)

        snapshot_options = ({"read_only": True} if snapshot_scope == BUDGET_SNAPSHOT_SCOPES[0]
                            else {"conv": snapshot_scope})
        with patch.object(ledger_read, "_read_unfinished_call_exposure",
                          side_effect=insert_floor_before_unfinished_read) as unfinished_read:
            snapshot_total = budget.spent_since(BUDGET_SNAPSHOT_DAY, project=snapshot_scope,
                                                **snapshot_options)
        unfinished_read.assert_called_once()
        assert snapshot_total == 0, f"input floor reported as complete: {snapshot_total}"
        assert ledger_read.unfinished_exposure_of(snapshot_total).count == 0, "the two reads saw different snapshots"
        assert ledger_read.read_incomplete_call_settlements(project=snapshot_scope)["n"] == 1
        next_total = budget.spent_since(BUDGET_SNAPSHOT_DAY, project=snapshot_scope, **snapshot_options)
        unfinished = ledger_read.unfinished_exposure_of(next_total)
        assert unfinished.count == 1, "subsequent snapshot must see committed incomplete settlement"
        assert next_total + unfinished.estimated_usd > BUDGET_SNAPSHOT_FLOOR


def test_meta_cap_compares_and_reports_one_measurement():
    with patch.object(config, "meta_cap", return_value=BUDGET_SNAPSHOT_FLOOR), patch.object(
        budget, "meta_spent_today", side_effect=(BUDGET_SNAPSHOT_FLOOR, 0)
    ) as snapshot_meta_read:
        assert budget.meta_exceeded(pending=BUDGET_SNAPSHOT_FLOOR) == (
            "meta", BUDGET_SNAPSHOT_FLOOR, BUDGET_SNAPSHOT_FLOOR + BUDGET_SNAPSHOT_FLOOR)
        snapshot_meta_read.assert_called_once_with()


if __name__ == "__main__":
    test_budget_coverage_and_spend_share_snapshot_during_incomplete_write()
    test_meta_cap_compares_and_reports_one_measurement()
    print("budget settlement snapshot guards passed")
