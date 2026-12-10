"""Presence and receipt denominator regressions at the typed ledger boundary."""
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard.analyze.spend_reporting import receipt_tally
from spendguard.store.spend_search import ledger_read
from spendguard.store.spend_search import ledger_read_accessors
from spendguard.store.spend_search.ledger_read_contracts import LEDGER_CALLS_TABLE

PRESENCE_DAY = "2026-12-10"
PRESENCE_EPOCH = "1970-01-01T00:00:00+00:00"


def check_conversation_time_presence():
    for value, expected in ((None, ()), ("", ()), (0, (PRESENCE_EPOCH,)),
                            (0.0, (PRESENCE_EPOCH,)), (PRESENCE_DAY, (PRESENCE_DAY,))):
        with patch.object(ledger_read, "read_ledger_rows", return_value=()) as read:
            ledger_read.read_cc_conversation_turns(value)
        request = read.call_args.args[0]
        assert request.parameters == expected, (value, request.parameters)
        if value == 0 and not isinstance(value, str):
            assert request.parameters != (() if not value else expected)
    for invalid in (False, True, "not-a-day"):
        with patch.object(ledger_read, "read_ledger_rows", side_effect=AssertionError("SQL reached")):
            try:
                ledger_read.read_cc_conversation_turns(invalid)
            except ledger_read.LedgerTimeBoundError:
                pass
            else:
                raise AssertionError(("invalid min_day accepted", invalid))


def check_receipt_count_time_boundary():
    for value, expected in ((PRESENCE_DAY, PRESENCE_DAY), (0.0, PRESENCE_EPOCH)):
        with (patch.object(receipt_tally, "_windows", return_value=(value, value, value)),
              patch.object(ledger_read_accessors, "resolve_read_receipt_truncation_groups", return_value=()),
              patch.object(ledger_read, "read_ledger_count", return_value=0) as count):
            assert receipt_tally._truncation_rows(None) == []
        request = count.call_args.args[0]
        assert request.table == LEDGER_CALLS_TABLE
        assert request.parameters == (expected,), request.parameters
        if not isinstance(value, str):
            assert request.parameters != (value,)


def check_attribution_window_precision():
    with patch.object(ledger_read, "_read_complete_grouped_report", return_value=()) as report:
        ledger_read.read_cc_attribution_evidence(windows=((0.0000001, 0.0000001),))
    parameters = report.call_args_list[1].args[1]
    assert parameters == ("1970-01-01T00:00:01+00:00",) * 2
    assert parameters != (PRESENCE_EPOCH,) * 2  # Old datetime conversion rounded both down.


def check_represented_cell_legacy_day_label():
    legacy_day = "fixture-day"
    with (patch.object(ledger_read, "read_ledger_sql", return_value=()),
          patch.object(ledger_read, "read_ledger_rows", return_value=((0,),)) as read):
        ledger_read.read_represented_call_cell("intent", "model", legacy_day)
    assert read.call_args.args[0].parameters[-1] == legacy_day


if __name__ == "__main__":
    check_conversation_time_presence()
    check_receipt_count_time_boundary()
    check_attribution_window_precision()
    check_represented_cell_legacy_day_label()
    print("ledger reader presence and receipt boundary passed")
