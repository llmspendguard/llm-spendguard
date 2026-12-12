"""Receipt lane activity retains epoch zero and validates bounds before fallback."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-lane-time-bound-")
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from spendguard.analyze.spend_reporting import receipt_tally
from spendguard.egress import saas
from spendguard.generate.spend_capture import resources
from spendguard.store.spend_search import ledger_read, ledger_read_accessors


def check_receipt_lane_time_bound_defaults():
    default = "2024-01-01"
    calls = []

    def capture_receipt_lane_bound(bound):
        calls.append(bound)
        return []

    with patch.object(receipt_tally, "_windows", return_value=(default, default, default)), \
         patch.object(ledger_read_accessors, "resolve_read_receipt_lane_activity", side_effect=capture_receipt_lane_bound):
        for bound in (None, "", 0):
            receipt_tally._lane_activity(bound)
        assert calls == [default, default, "1970-01-01T00:00:00+00:00"], calls
        for bound in (False, True):
            try:
                receipt_tally._lane_activity(bound)
            except ledger_read.LedgerTimeBoundError:
                pass
            else:
                raise AssertionError(f"boolean bound accepted: {bound!r}")


def check_saas_crosscheck_time_bound():
    with patch.object(saas, "ready", return_value=(True, "")), \
         patch.object(saas, "_rollup_rows", return_value=[]) as local, \
         patch.object(resources, "sync", return_value={"day_totals": []}), \
         patch.object(resources, "_all_instances", return_value=[]), \
         patch.object(saas, "_request", return_value={"rows": []}) as request:
        result = saas.crosscheck(0)
        expected = "1970-01-01T00:00:00+00:00"
        assert result["since"] == expected, result
        assert local.call_args.kwargs["since"] == expected
        assert parse_qs(urlsplit(request.call_args.args[1]).query)["since"] == [expected]
        for bound in (False, True):
            try:
                saas.crosscheck(bound)
            except ledger_read.LedgerTimeBoundError:
                pass
            else:
                raise AssertionError(f"boolean bound accepted: {bound!r}")


if __name__ == "__main__":
    check_receipt_lane_time_bound_defaults()
    check_saas_crosscheck_time_bound()
    print("OK receipt lane bounds")
