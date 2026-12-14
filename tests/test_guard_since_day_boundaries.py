"""Day-granular guard readers reject bounds in any other shape."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-guard-since-day-boundaries-")
from contextlib import contextmanager
import datetime
from pathlib import Path
import sqlite3
import tempfile
import traceback
from unittest.mock import patch

from spendguard.analyze.measurement import guard
from spendguard.store.money_ledger.ledger import LedgerDateBoundaryError
from spendguard.store.spend_search import ledger_read

GUARD_BOUND_DAY = "2001-01-05"
GUARD_EARLIER_DAY = "2000-01-05"
GUARD_BOUND_INTENT = "guard_day_bound_intent"
GUARD_BOUND_PROJECT = "guard_day_bound_project"
GUARD_BOUND_SOURCE = "guard_day_bound_source"
GUARD_BOUND_INSTANT = datetime.datetime.fromisoformat(GUARD_BOUND_DAY + "T00:00:00+00:00")
GUARD_INVALID_DAY_BOUNDS = (GUARD_BOUND_INSTANT.isoformat(), GUARD_BOUND_INSTANT.timestamp(),
                            GUARD_BOUND_INSTANT, "2001-1-5")


@contextmanager
def isolated_guard_day_database():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "guard-day.sqlite"
        with sqlite3.connect(path) as connection:
            columns = ", ".join(f"{column} TEXT" for column in guard._DECISION_COLS)
            connection.execute(f"CREATE TABLE decisions ({columns}, saved_usd_nano INTEGER)")
            connection.execute("CREATE TABLE savings (ts TEXT, day TEXT, project TEXT, source TEXT, amount REAL, cv REAL)")
            for day in (GUARD_EARLIER_DAY, GUARD_BOUND_DAY):
                connection.execute("INSERT INTO decisions (ts, day, intent, saved_usd, saved_usd_nano) VALUES (?, ?, ?, ?, ?)",
                                   (day, day, GUARD_BOUND_INTENT, 1, 1000000000))
                connection.execute("INSERT INTO savings VALUES (?, ?, ?, ?, ?, ?)",
                                   (day, day, GUARD_BOUND_PROJECT, GUARD_BOUND_SOURCE, 1, 0.1))

        @contextmanager
        def guard_day_connection_accessor(*_args, **_kwargs):
            connection = sqlite3.connect(path)
            try:
                yield connection
            finally:
                connection.close()

        with patch.object(guard.config, "db_path", return_value=str(path)), \
             patch.object(ledger_read, "_ledger_read_connection", guard_day_connection_accessor):
            yield


def assert_guard_day_bounds_refused(reader):
    accepted = []
    for bound in GUARD_INVALID_DAY_BOUNDS:
        try:
            reader(bound)
        except LedgerDateBoundaryError:
            continue
        accepted.append(bound)
    assert not accepted, f"invalid day bounds accepted: {accepted!r}"


def test_guard_decisions_summary_since_refuses_non_dates():
    """decisions_summary refuses non-date lower bounds for decisions.day."""
    with isolated_guard_day_database():
        assert_guard_day_bounds_refused(lambda bound: guard.decisions_summary(bound, intent_limit=1))


def test_guard_by_dims_since_refuses_non_dates():
    """by_dims_guarded refuses non-date lower bounds for savings.day."""
    with isolated_guard_day_database():
        assert_guard_day_bounds_refused(guard.by_dims_guarded)


def test_guard_decisions_since_refuses_non_dates():
    """decisions_since refuses non-date lower bounds for decisions.day."""
    with isolated_guard_day_database():
        assert_guard_day_bounds_refused(guard.decisions_since)


def test_guard_saved_since_refuses_non_dates():
    """saved_since refuses non-date lower bounds for savings.day."""
    with isolated_guard_day_database():
        assert_guard_day_bounds_refused(guard.saved_since)


def test_guard_since_canonical_and_empty_days_preserve_results():
    with isolated_guard_day_database():
        for bound, expected_count in ((GUARD_BOUND_DAY, 1), (None, 2), ("", 2)):
            assert guard.decisions_summary(bound, intent_limit=1)["decisions"] == expected_count
            assert len(guard.decisions_since(bound)) == expected_count
            assert len(guard.by_dims_guarded(bound)) == expected_count
            assert guard.saved_since(bound)["total"] == expected_count


if __name__ == "__main__":
    failures = []
    for test in (test_guard_since_canonical_and_empty_days_preserve_results,
                 test_guard_decisions_summary_since_refuses_non_dates,
                 test_guard_by_dims_since_refuses_non_dates,
                 test_guard_decisions_since_refuses_non_dates,
                 test_guard_saved_since_refuses_non_dates):
        try:
            test()
        except Exception:
            failures.append(test.__name__)
            traceback.print_exc()
    if failures:
        raise SystemExit(f"failed: {', '.join(failures)}")
