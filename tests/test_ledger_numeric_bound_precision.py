"""Exact numeric rounding and provenance of ledger time bounds."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ledger-numeric-bound-precision-")
import datetime
import math
import operator
from fractions import Fraction

from spendguard.store.spend_search import ledger_read

PRECISION_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
PRECISION_VALUES = (0, 0.0, 0.0000001, -0.0000001, math.nextafter(1.0, 0.0),
                    math.nextafter(-1.0, 0.0), 1, -1, 2**35, -(2**35))
PRECISION_OPERATORS = {">=": operator.ge, ">": operator.gt, "<=": operator.le, "<": operator.lt}
STORED_DAY_LABELS = ("legacy-label", "2020-01-01", "")


def check_numeric_time_bound_precision():
    mutations_caught = set()
    for value in PRECISION_VALUES:
        exact = Fraction(value)
        for symbol, compare in PRECISION_OPERATORS.items():
            bound = ledger_read.normalize_ledger_time_bound(value, "bound", symbol)
            assert bound.operator == symbol
            parsed = datetime.datetime.fromisoformat(ledger_read.bind_ledger_time_bound(bound))
            second = int((parsed - PRECISION_EPOCH).total_seconds())
            for row in {math.floor(value) - 1, math.floor(value), math.ceil(value), math.ceil(value) + 1}:
                assert compare(row, second) == compare(Fraction(row), exact), (value, symbol, row, second)
            old = datetime.datetime.fromtimestamp(value, datetime.timezone.utc)
            if old.microsecond and symbol in (">=", "<"):
                old += datetime.timedelta(seconds=1)
            old_second = int((old.replace(microsecond=0) - PRECISION_EPOCH).total_seconds())
            if any(compare(row, old_second) != compare(Fraction(row), exact)
                   for row in {math.floor(value), math.ceil(value)}):
                mutations_caught.add(symbol)
    assert mutations_caught == set(PRECISION_OPERATORS), mutations_caught
    for value in (float("inf"), float("nan"), 10**100, True, False):
        try:
            ledger_read.normalize_ledger_time_bound(value, "bound")
        except ledger_read.LedgerTimeBoundError:
            pass
        else:
            raise AssertionError(value)
    try:
        ledger_read._LedgerNormalizedTimeBound("2020-01-01", ">=")
    except TypeError:
        pass
    else:
        raise AssertionError("direct construction succeeded")
    assert ledger_read.bind_ledger_time_bound(
        ledger_read.normalize_ledger_time_bound("2020-01-01", "day", "=")) == "2020-01-01"
    legacy_label = "2020-01-01T00:00:00"
    assert ledger_read.bind_ledger_time_bound(
        ledger_read.normalize_ledger_time_bound(legacy_label, "day", "=")) == legacy_label


def check_legacy_day_label_bounds():
    for label in STORED_DAY_LABELS:
        for symbol in (*PRECISION_OPERATORS, "="):
            bound = ledger_read.normalize_ledger_time_bound(label, "day", symbol, precision="day_label")
            assert bound.operator == symbol
            assert ledger_read.bind_ledger_time_bound(bound) == label
    for invalid in (True, 42, object()):
        try:
            ledger_read.normalize_ledger_time_bound(invalid, "day", ">", precision="day_label")
        except (TypeError, ValueError):
            pass
        else:
            raise AssertionError(invalid)


if __name__ == "__main__":
    check_numeric_time_bound_precision()
    check_legacy_day_label_bounds()
    print("numeric bound precision and provenance passed")
