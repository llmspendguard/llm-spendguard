"""All overage reports retain their complete results above the read-page cap."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-overage-report-complete-paging-")
import contextlib
import io
import os
import tempfile
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp())

from spendguard import budget, claudecode, ledger_read
from spendguard.store.spend_search.ledger_read_contracts import LedgerReadRequest, LedgerReadTooLarge

PAGE_CAP = 2
FIXTURE_GROUP_COUNT = PAGE_CAP + 2
FIXTURE_TIME = "2026-01-03T00:00:00+00:00"
FIXTURE_WINDOW_START = 0.0
FIXTURE_WINDOW_END = 4102444800.0
FIXTURE_AMOUNT = 1.0

for index in range(FIXTURE_GROUP_COUNT):
    for source, kind, intent in (("claude-code-overflow", "realtime", "claude-code:overage"),
                                 ("claude-code", "est_chat", "claude-code:usage"),
                                 ("anthropic-invoice", "realtime", "anthropic-invoice:cc-overage")):
        budget._record_spend_event("anthropic", "test-model", kind, FIXTURE_AMOUNT,
            conv_id=f"conversation-{index}", project="test", occurred_at=FIXTURE_TIME,
            source=source, intent=f"{intent}:{index}", dedup_key=f"{source}:{index}")


def collect_complete_overage_reports():
    with patch.object(claudecode, "_overage_events", return_value=[]), \
            patch.object(claudecode, "_overage_windows", return_value=([(FIXTURE_WINDOW_START, FIXTURE_WINDOW_END)], None)), \
            patch.object(claudecode, "_sidebar_titles", return_value={}), contextlib.redirect_stdout(io.StringIO()):
        attribution = claudecode.attribute_overage()
    return claudecode.overage_tally(), claudecode.overflow_by_conversation(), attribution


# Compare each replacement against its pre-fix read on the same under-cap ledger.
old_overflow = ledger_read.read_ledger_rows(LedgerReadRequest(
    columns=ledger_read.CC_OVERFLOW_COLUMNS, where_sql="source='claude-code-overflow'", group_by=("conv_id",)))
old_attribution = ledger_read.read_ledger_rows(LedgerReadRequest(
    columns=ledger_read.CC_ATTRIBUTION_FALLBACK_COLUMNS, where_sql=ledger_read.CC_ESTIMATE_PREDICATE,
    group_by=("mo", "conv_id")))
old_invoices = budget._ledger().source_rows("%-invoice", cols=("provider", "month", "realtime_usd", "intent"),
                                            source_is_like=True)
expected = collect_complete_overage_reports()
assert expected[1] == {row[0]: float(row[1]) for row in (item.values for item in old_overflow)}
assert {row[1] for row in (item.values for item in old_attribution)} == set(expected[2])
assert expected[0]["anthropic"]["invoiced_usd"] == round(sum(float(row[2]) for row in old_invoices), 2)
with patch.object(ledger_read, "DEFAULT_LEDGER_READ_ROW_CAP", PAGE_CAP):
    actual = collect_complete_overage_reports()
    assert actual == expected
    assert len(actual[1]) == FIXTURE_GROUP_COUNT
    assert len(actual[2]) == FIXTURE_GROUP_COUNT
    # Reproduce each prior bounded query and prove the fixture trips its old failure.
    old_requests = (
        LedgerReadRequest(columns=("provider", "substr(occurred_at,1,7) AS month", "realtime_usd", "intent"),
                          where_sql="source LIKE ?", parameters=("%-invoice",)),
        LedgerReadRequest(columns=ledger_read.CC_OVERFLOW_COLUMNS,
                          where_sql="source='claude-code-overflow'", group_by=("conv_id",)),
        LedgerReadRequest(columns=ledger_read.CC_ATTRIBUTION_FALLBACK_COLUMNS,
                          where_sql=ledger_read.CC_ESTIMATE_PREDICATE, group_by=("mo", "conv_id")),
    )
    for request in old_requests:
        try:
            ledger_read.read_ledger_rows(request)
        except LedgerReadTooLarge:
            pass
        else:
            raise AssertionError("old bounded report unexpectedly fit the lowered cap")
print("PASS overage tally, overflow, attribution: under-cap parity and old cap failures")
