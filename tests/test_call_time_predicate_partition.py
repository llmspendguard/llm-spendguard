"""Direct, temporary-ledger checks for the calls timestamp predicate."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-call-time-predicate-partition-")

import datetime
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest
from test_call_day_start_boundary import (
    BOUNDARY_DATABASE_NAME, BOUNDARY_DAY, BOUNDARY_LATER, BOUNDARY_NEXT_DAY,
    BOUNDARY_START, BOUNDARY_PREVIOUS_DAY, check_call_boundary_partition,
    seed_boundary_partition_ledger,
)
from spendguard import config
from spendguard.store.spend_search.call_time_boundary import ledger_time_boundary_predicate
from spendguard.store.spend_search import call_time_boundary
from spendguard.store.spend_search.ledger_read import normalize_ledger_time_bound


def test_call_boundary_day_shape_survives_optimization():
    noncanonical_day = BOUNDARY_DAY.replace("-0", "-", 1)
    program = (
        "import sys\n"
        "from spendguard.store.spend_search.call_time_boundary import _assert_call_boundary_day_shape\n"
        "try:\n"
        "    _assert_call_boundary_day_shape(sys.argv[1])\n"
        "except AssertionError:\n"
        "    pass\n"
        "else:\n"
        "    raise SystemExit('noncanonical day accepted under optimization')\n"
    )
    subprocess.run([sys.executable, "-O", "-c", program, noncanonical_day], check=True)


def test_call_boundary_rejects_conflicting_operator():
    bound = normalize_ledger_time_bound(BOUNDARY_START, "boundary", "<")
    with pytest.raises(ValueError, match="operator disagrees"):
        call_time_boundary.ledger_nullable_call_time_predicate("ts", bound, ">=")
    assert call_time_boundary.ledger_nullable_call_time_predicate("ts", bound, "<")[1] == (BOUNDARY_START,)


def test_call_boundary_reports_missing_binder():
    bound = normalize_ledger_time_bound(BOUNDARY_START, "boundary", ">=")
    with mock.patch.object(call_time_boundary, "_call_time_bound_binder", None):
        with pytest.raises(RuntimeError, match="binder has not been installed"):
            call_time_boundary.ledger_time_boundary_predicate("ts", bound)
        with pytest.raises(RuntimeError, match="binder has not been installed"):
            call_time_boundary.ledger_nullable_call_time_predicate("ts", None)
        with pytest.raises(RuntimeError, match="binder has not been installed"):
            call_time_boundary.ledger_table_time_predicate("other", "ts", bound, ">=")


def check_call_predicate_verbatim_spellings(path):
    connection = config.open_ledger_connection(path)
    spellings = (
        (BOUNDARY_START, {BOUNDARY_DAY, BOUNDARY_START, BOUNDARY_LATER, BOUNDARY_NEXT_DAY}),
        (BOUNDARY_START.replace("+00:00", "Z"), {BOUNDARY_DAY, BOUNDARY_LATER, BOUNDARY_NEXT_DAY}),
        (BOUNDARY_START.replace("T", "t"), {BOUNDARY_DAY, BOUNDARY_NEXT_DAY}),
        (BOUNDARY_LATER, {BOUNDARY_LATER, BOUNDARY_NEXT_DAY}),
        (BOUNDARY_DAY, {BOUNDARY_DAY, BOUNDARY_START, BOUNDARY_LATER, BOUNDARY_NEXT_DAY}),
    )
    for value, expected in spellings:
        for operator in (">=", ">", "<=", "<", "="):
            bound = normalize_ledger_time_bound(value, "boundary", operator)
            _, bound_parameters = ledger_time_boundary_predicate("ts", bound)
            assert bound_parameters == (value,)
        normalized = normalize_ledger_time_bound(value, "since")
        sql, parameters = ledger_time_boundary_predicate("ts", normalized)
        assert parameters == (value,)
        selected = {row[0] for row in connection.execute("SELECT ts FROM calls WHERE " + sql, parameters)}
        assert selected == expected, (value, selected)
    timezone_free = BOUNDARY_START.removesuffix("+00:00")
    for comparison, expected in ((">=", {BOUNDARY_DAY, BOUNDARY_START, BOUNDARY_LATER, BOUNDARY_NEXT_DAY}),
                                 ("<", {BOUNDARY_PREVIOUS_DAY})):
        normalized = normalize_ledger_time_bound(timezone_free, "boundary", comparison)
        sql, parameters = ledger_time_boundary_predicate("ts", normalized)
        assert parameters == (timezone_free,)
        selected = {row[0] for row in connection.execute("SELECT ts FROM calls WHERE " + sql, parameters)}
        assert selected == expected, (timezone_free, comparison, selected)
    midnight_epoch = datetime.datetime.fromisoformat(BOUNDARY_START).timestamp()
    normalized = normalize_ledger_time_bound(midnight_epoch, "since")
    sql, parameters = ledger_time_boundary_predicate("ts", normalized)
    assert len(parameters) == 1
    selected = {row[0] for row in connection.execute("SELECT ts FROM calls WHERE " + sql, parameters)}
    assert selected == {BOUNDARY_DAY, BOUNDARY_START, BOUNDARY_LATER, BOUNDARY_NEXT_DAY}
    nonzero = BOUNDARY_DAY + "T00:00:00+01:00"
    normalized = normalize_ledger_time_bound(nonzero, "since")
    sql, parameters = ledger_time_boundary_predicate("ts", normalized)
    assert sql == "ts >= ?" and parameters == (nonzero,)
    compact = BOUNDARY_START.replace("-", "")
    normalized = normalize_ledger_time_bound(compact, "since")
    sql, parameters = ledger_time_boundary_predicate("ts", normalized)
    assert sql == "ts >= ?" and parameters == (compact,)
    hostile = BOUNDARY_START.replace("T", " ").replace("+00:00", "+00:00:00.000000")
    normalized = normalize_ledger_time_bound(hostile, "since")
    sql, parameters = ledger_time_boundary_predicate("ts", normalized)
    assert parameters == (hostile,)
    assert sql == f"(ts >= ? OR ts = '{BOUNDARY_DAY}')"
    connection.execute("SELECT ts FROM calls WHERE " + sql, parameters).fetchall()
    hostile_equality = BOUNDARY_DAY + "' OR 1=1 --"
    normalized = normalize_ledger_time_bound(hostile_equality, "boundary", "=")
    sql, parameters = ledger_time_boundary_predicate("ts", normalized)
    assert sql == "ts = ?" and parameters == (hostile_equality,)
    assert not connection.execute("SELECT ts FROM calls WHERE " + sql, parameters).fetchall()
    connection.close()


def check_call_time_predicate_partition():
    with tempfile.TemporaryDirectory(prefix="call-time-predicate-") as directory:
        path = Path(directory) / BOUNDARY_DATABASE_NAME
        seed_boundary_partition_ledger(path)
        check_call_boundary_partition(path)
        check_call_predicate_verbatim_spellings(path)


if __name__ == "__main__":
    check_call_time_predicate_partition()
    test_call_boundary_day_shape_survives_optimization()
    test_call_boundary_rejects_conflicting_operator()
    test_call_boundary_reports_missing_binder()
    print("call time predicate partition passed")
