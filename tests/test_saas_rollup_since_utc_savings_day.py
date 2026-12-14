"""The SaaS push includes the complete UTC savings day for an instant bound."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-saas-rollup-since-utc-savings-day-")
from contextlib import contextmanager
import datetime
from pathlib import Path
import sqlite3
import tempfile
from unittest.mock import patch

import pytest

from spendguard import saas
from spendguard.analyze.measurement import guard
from spendguard.store.spend_search import ledger_read

ROLLUP_BOUND_DAY = "2001-01-05"
ROLLUP_PRIOR_DAY = "2001-01-04"
ROLLUP_INSTANT = datetime.datetime.fromisoformat(ROLLUP_BOUND_DAY + "T12:30:00+00:00")


@contextmanager
def isolated_rollup_savings_ledger():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "rollup-savings.sqlite"
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE savings (ts TEXT, day TEXT, project TEXT, source TEXT, amount REAL, cv REAL)")
            for day in (ROLLUP_PRIOR_DAY, ROLLUP_BOUND_DAY):
                connection.execute("INSERT INTO savings VALUES (?, ?, ?, ?, ?, ?)",
                                   (day, day, "rollup-project", "rollup-source", 1, 0.1))

        @contextmanager
        def rollup_savings_connection(*_args, **_kwargs):
            with sqlite3.connect(path) as connection:
                yield connection

        with patch.object(guard.config, "db_path", return_value=str(path)), \
             patch.object(ledger_read, "_ledger_read_connection", rollup_savings_connection), \
             patch.object(saas, "saas_connection", return_value={"enabled": True, "visibility": "team"}), \
             patch.object(saas, "contributor_ok", return_value=(True, "ok")), \
             patch.object(saas, "_rollup_rows", return_value=[]) as timestamp_rows:
            yield timestamp_rows


@pytest.mark.parametrize("bound", [ROLLUP_INSTANT.isoformat(), ROLLUP_INSTANT.timestamp(), ROLLUP_INSTANT, ROLLUP_BOUND_DAY])
def test_saas_rollup_since_includes_start_utc_savings_day(bound):
    with isolated_rollup_savings_ledger() as timestamp_rows:
        result = saas.push_rollup(since=bound, dry=True)
        assert [row["day"] for row in result["guarded_totals"]] == [ROLLUP_BOUND_DAY]
        timestamp_rows.assert_called_once_with(since=bound)


def test_saas_rollup_since_refuses_invalid_bound():
    with isolated_rollup_savings_ledger():
        with pytest.raises(ledger_read.LedgerTimeBoundError):
            saas.push_rollup(since="invalid-rollup-bound", dry=True)


def test_saas_rollup_without_since_includes_all_savings():
    with isolated_rollup_savings_ledger() as timestamp_rows:
        result = saas.push_rollup(since=None, dry=True)
        assert [row["day"] for row in result["guarded_totals"]] == [ROLLUP_PRIOR_DAY, ROLLUP_BOUND_DAY]
        timestamp_rows.assert_called_once_with(since=None)


def test_saas_rollup_epoch_zero_derives_savings_day():
    with isolated_rollup_savings_ledger() as timestamp_rows:
        with patch.object(saas, "_guarded_rows", return_value=[]) as guarded_rows:
            saas.push_rollup(since=0, dry=True)
            guarded_rows.assert_called_once_with(since="1970-01-01")
            timestamp_rows.assert_called_once_with(since=0)


@pytest.mark.parametrize("bound,expected", [
    ("", ""), (ROLLUP_BOUND_DAY, ROLLUP_BOUND_DAY),
    (ROLLUP_INSTANT.isoformat(), ROLLUP_BOUND_DAY),
    (ROLLUP_INSTANT.timestamp(), ROLLUP_BOUND_DAY), (ROLLUP_INSTANT, ROLLUP_BOUND_DAY),
    ("2001-01-05T00:30:00+02:00", ROLLUP_PRIOR_DAY),
    ("2001-01-05T12:30:00", ROLLUP_BOUND_DAY),
])
def test_ledger_bound_utc_calendar_day_shapes(bound, expected):
    assert ledger_read.ledger_bound_utc_calendar_day(bound, "since") == expected


def test_ledger_bound_utc_calendar_day_requires_bound():
    with pytest.raises(ledger_read.LedgerTimeBoundRequired, match="since"):
        ledger_read.ledger_bound_utc_calendar_day(None, "since")


@pytest.mark.parametrize("bound", [True, float("nan"), "bad", datetime.datetime(2001, 1, 5)])
def test_ledger_bound_utc_calendar_day_refuses_invalid_shapes(bound):
    with pytest.raises(ledger_read.LedgerTimeBoundError):
        ledger_read.ledger_bound_utc_calendar_day(bound, "since")


if __name__ == "__main__":
    import os as _os, sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    from _pytest_fixture_bridge import run_pytest_style
    _sys.exit(run_pytest_style(globals()))
