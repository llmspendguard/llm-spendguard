"""Offline exact-money, grain, mutation and snapshot guards for daily memoization."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)
import contextlib
import datetime
import os
import pathlib
import sqlite3
import sys
import tempfile
import threading
import traceback
import time
from decimal import Decimal
from unittest.mock import Mock, patch

from _runner_budget_calibration import measure_isolated_runner_budget_scale

_, runner_budget_scale = measure_isolated_runner_budget_scale()


import spendguard
from spendguard import budget, config, ledger

DAILY_GUARD_ROWS = 20000
DAILY_GUARD_CLOSED_DAYS = 4
DAILY_GUARD_RATIO_DENOMINATOR = 100
DAILY_GUARD_SOURCE = "daily-rollup-regression"
DAILY_GUARD_RACE_SOURCE = "daily-rollup-concurrent-regression"
DAILY_GUARD_DATABASE = "daily-rollup.sqlite"
DAILY_GUARD_ROLLUP_TABLE = "spend_daily_rollup"
DAILY_GUARD_FINGERPRINT_TABLE = "rollup_day_fingerprint"
DAILY_GUARD_AMOUNTS = ("0.0000000006", "0.1234567894", "1.0000000005")
DAILY_GUARD_MUTATION_AMOUNT = "3.1415926535"
DAILY_GUARD_FOREIGN_CURRENCY = "EUR"
DAILY_GUARD_CANONICAL_CURRENCY = "USD"
DAILY_GUARD_META_PERIOD = 2
DAILY_GUARD_RECONCILED_PERIOD = 7
DAILY_GUARD_VOID_PERIOD = 11
DAILY_GUARD_RECONSTRUCTED_PERIOD = 13
DAILY_GUARD_FOREIGN_PERIOD = 17
DAILY_GUARD_MIRROR_PERIOD = 19
DAILY_GUARD_REPRESENTATIVE_ROWS = max(
    DAILY_GUARD_META_PERIOD,
    DAILY_GUARD_RECONCILED_PERIOD,
    DAILY_GUARD_VOID_PERIOD,
    DAILY_GUARD_RECONSTRUCTED_PERIOD,
    DAILY_GUARD_FOREIGN_PERIOD,
    DAILY_GUARD_MIRROR_PERIOD,
) + 1
DAILY_GUARD_SCHEMA_REOPENS = 2
DAILY_GUARD_ARITHMETIC_MUTATION_NANOS = 1
DAILY_GUARD_BOUNDARY_SHIFTS = (1, -1, 0)
DAILY_GUARD_DIRTY_TABLE = "rollup_dirty_day"
DAILY_GUARD_HOT_READ_BASE_SECONDS = 0.5
DAILY_GUARD_HOT_READ_SCHEDULING_FACTOR = 30
DAILY_GUARD_HOT_READ_BOUND_SECONDS = (
    DAILY_GUARD_HOT_READ_BASE_SECONDS * DAILY_GUARD_HOT_READ_SCHEDULING_FACTOR)
DAILY_GUARD_BUSY_MESSAGES = ("connection busy", "expiry deferred")
DAILY_GUARD_REPORTING_ZONES = ("UTC", "Pacific/Honolulu")
DAILY_GUARD_FAKE_CLOCK_ORIGIN = 2 ** 40
DAILY_GUARD_REAL_CLOCK_BOUNDARY_SEED = 125.183499863
DAILY_GUARD_AUDIT_TICK_SECONDS = 1.0
DAILY_GUARD_AUDIT_START_DELAY_SECONDS = DAILY_GUARD_AUDIT_TICK_SECONDS / 4
DAILY_GUARD_AUDIT_COMPLETION_TICK_SECONDS = DAILY_GUARD_HOT_READ_BOUND_SECONDS
DAILY_GUARD_AUDIT_TIMEOUT_READ_NUMBER = 2


def daily_guard_complete_fingerprint_audit(writer, **kwargs):
    from spendguard import ledger_daily_rollup
    with patch.object(ledger_daily_rollup, "ROLLUP_AUDIT_TICK_SECONDS",
                      DAILY_GUARD_AUDIT_COMPLETION_TICK_SECONDS):
        return ledger_daily_rollup.rollup_fingerprint_audit(writer, **kwargs)


@contextlib.contextmanager
def daily_guard_fixture(row_count=DAILY_GUARD_REPRESENTATIVE_ROWS):
    """A realistic low-flag, high-conversation-cardinality ledger, never live data."""
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        path = pathlib.Path(directory) / DAILY_GUARD_DATABASE
        writer = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
        today = datetime.datetime.now(datetime.timezone.utc).date()
        days = tuple((today - datetime.timedelta(days=offset)).isoformat()
                     for offset in range(DAILY_GUARD_CLOSED_DAYS + 1))
        seed = writer.record_event({"source": DAILY_GUARD_SOURCE, "day": days[-1],
                                    "realtime_usd": DAILY_GUARD_AMOUNTS[1]})
        original = dict(writer._conn.execute("SELECT * FROM spend_events WHERE id=?", (seed,)).fetchone())
        columns = tuple(row[1] for row in writer._conn.execute('PRAGMA table_info(spend_events)'))
        insert = ("INSERT INTO spend_events (" + ",".join(columns) + ") VALUES ("
                  + ",".join("?" for _ in columns) + ")")
        writer._conn.execute("DELETE FROM spend_events")
        nano_column = ledger.SPEND_EVENT_NANO_COLUMNS["realtime_usd"]
        external_nano = ledger.SPEND_EVENT_NANO_COLUMNS["external_usd"]

        def daily_guard_rows():
            for index in range(row_count):
                row = dict(original)
                row.update(id=str(index), day=days[index % len(days)],
                           conv_id=str(index), chain=str(index),
                           realtime_usd=DAILY_GUARD_AMOUNTS[index % len(DAILY_GUARD_AMOUNTS)],
                           external_usd=DAILY_GUARD_AMOUNTS[index % len(DAILY_GUARD_AMOUNTS)],
                           is_meta=index % DAILY_GUARD_META_PERIOD,
                           reconciled=int(index % DAILY_GUARD_RECONCILED_PERIOD == 0),
                           status="void" if index % DAILY_GUARD_VOID_PERIOD == 0 else "posted",
                           cost_basis="reconstructed" if index % DAILY_GUARD_RECONSTRUCTED_PERIOD == 0 else "metered",
                           currency=(DAILY_GUARD_FOREIGN_CURRENCY if index % DAILY_GUARD_FOREIGN_PERIOD == 0
                                     else DAILY_GUARD_CANONICAL_CURRENCY))
                # Exercise the exact heap's SQL ROUND fallback, not Python rounding.
                row[nano_column] = (index if index % DAILY_GUARD_MIRROR_PERIOD == 0 else None)
                row[external_nano] = None
                yield tuple(row[column] for column in columns)

        writer._conn.executemany(insert, daily_guard_rows())
        writer._conn.commit()
        with patch.object(config, "db_path", return_value=path), \
                patch.object(budget._LEDGER_TL, "led", writer, create=True):
            try:
                yield writer, days
            finally:
                observer = getattr(budget._LEDGER_TL, "projection_observer", None)
                if observer is not None:
                    observer[1].__exit__(None, None, None)
                    del budget._LEDGER_TL.projection_observer
                writer._conn.close()


def daily_guard_expected(writer, since=None, until=None):
    options = {"since": since, "until": until}
    return (
        float(writer._cat_dec(ledger.LLM_USD_COLS, writer._COUNTABLE, **options)),
        round(float(writer._cat_dec(("external_usd",),
              writer._LIVE_FILTER + " AND " + writer._NOT_UNPRICED,
              where={"is_meta": 0}, **options)), 6),
        float(writer._cat_dec(ledger.LLM_USD_COLS,
              "COALESCE(is_meta,0)=1 AND " + writer._NOT_VOID, **options)),
    )


def daily_guard_roots(since):
    return (budget.spent_since(since), budget.external_spent_since(since), budget.meta_spent_since(since))


def daily_guard_assert_root_reconciliation(writer, since):
    assert daily_guard_roots(since) == daily_guard_expected(writer, since)


def daily_guard_tables(writer):
    return {row[0] for row in writer._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def daily_guard_verified_cache(writer, since):
    """Prove the exact result is served by the aggregate implementation itself."""
    from spendguard.ledger_daily_rollup import read_daily_rollup_category
    budget.spent_since(since)
    budget.spent_since(since)
    with budget.budget_projection_reader() as snapshot:
        result = read_daily_rollup_category(snapshot, ledger.LLM_USD_COLS,
                                           writer._COUNTABLE, since=since)
    assert result is not None, "warm supported window still takes the heap path"
    assert float(result) == daily_guard_expected(writer, since)[0]


def check_daily_rollup_reconciles_to_heap_every_root():
    with daily_guard_fixture() as (writer, days):
        deltas = []
        for day in (*days, None):
            expected = daily_guard_expected(writer, day)
            for actual, oracle in zip(daily_guard_roots(day), expected):
                deltas.append(abs(Decimal(str(actual)) - Decimal(str(oracle))))
        assert budget.spent_all_time() == daily_guard_expected(writer)[0]
        assert max(deltas) == 0, deltas
        daily_guard_verified_cache(writer, days[-1])
        # Scoped high-cardinality readers remain exact heap fallbacks.
        for conversation in (str(1), str(DAILY_GUARD_REPRESENTATIVE_ROWS - 1)):
            assert budget.spent_since(days[-1], conv=conversation) == float(writer._cat_dec(
                ledger.LLM_USD_COLS, writer._COUNTABLE, since=days[-1], where={"conv_id": conversation}))
        from spendguard import ledger_daily_rollup
        mutated = format(Decimal(writer._cat_dec(ledger.LLM_USD_COLS, writer._COUNTABLE))
                         + Decimal(DAILY_GUARD_ARITHMETIC_MUTATION_NANOS) / ledger.NANO_USD_PER_USD, "f")
        original_reader = ledger_daily_rollup.read_daily_rollup_category

        def daily_guard_mutate_snapshot_arithmetic(candidate, *args, **kwargs):
            if (getattr(candidate, "_budget_projection_snapshot", False)
                    and args[0] == ledger.LLM_USD_COLS and args[1] == writer._COUNTABLE):
                return mutated
            return original_reader(candidate, *args, **kwargs)

        with patch.object(ledger_daily_rollup, "read_daily_rollup_category",
                          side_effect=daily_guard_mutate_snapshot_arithmetic):
            try:
                daily_guard_assert_root_reconciliation(writer, None)
            except AssertionError:
                print("  arithmetic mutation detected: one nano-USD divergence")
            else:
                raise AssertionError("reconciliation guard missed a one-nano arithmetic mutation")
        print(f"  maximum reconciliation delta={max(deltas)}; fixture rows={DAILY_GUARD_REPRESENTATIVE_ROWS}")


def check_daily_rollup_window_boundaries_exact():
    with daily_guard_fixture() as (writer, days):
        for day in days:
            assert daily_guard_roots(day) == daily_guard_expected(writer, day)
            assert float(writer.spent_dec(since=day, until=day)) == daily_guard_expected(writer, day, day)[0]
        for operation in (budget.spent_since, budget.external_spent_since, budget.meta_spent_since):
            try:
                operation(days[-1] + "T12:00:00+00:00")
            except ledger.LedgerDateBoundaryError:
                pass
            else:
                raise AssertionError("timestamp boundary accepted")
        with patch.dict(os.environ, {"SPENDGUARD_REPORTING_TZ": "Pacific/Honolulu"}):
            assert ledger._reporting_tz() == os.environ["SPENDGUARD_REPORTING_TZ"]
        daily_guard_verified_cache(writer, days[-1])
        from spendguard import ledger_daily_rollup
        original_open_day = datetime.date.fromisoformat(days[0])
        unchanged_heap = tuple(tuple(row) for row in writer._conn.execute("SELECT * FROM spend_events ORDER BY id"))
        # Rollover changes the closed-day set even when no spend writer commits.
        # Moving backward also exercises a reporting-zone date change.
        for shift in DAILY_GUARD_BOUNDARY_SHIFTS:
            shifted_open_day = (original_open_day + datetime.timedelta(days=shift)).isoformat()
            with patch.object(ledger_daily_rollup, "reporting_rollup_open_day", return_value=shifted_open_day):
                for reporting_zone in DAILY_GUARD_REPORTING_ZONES:
                    with patch.dict(os.environ, {"SPENDGUARD_REPORTING_TZ": reporting_zone}):
                        daily_guard_assert_root_reconciliation(writer, None)
                        daily_guard_verified_cache(writer, days[-1])
                        daily_guard_assert_root_reconciliation(writer, None)
        assert tuple(tuple(row) for row in writer._conn.execute("SELECT * FROM spend_events ORDER BY id")) == unchanged_heap
        print("  no-write midnight rollover and reporting-zone changes remain exact")


def check_daily_rollup_backdated_insert_invalidates_day():
    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        before = budget.spent_all_time()
        identifier = writer.record_event({"source": DAILY_GUARD_SOURCE, "day": days[-1],
                                          "realtime_usd": DAILY_GUARD_MUTATION_AMOUNT})
        assert budget.spent_all_time() != before
        assert daily_guard_roots(days[-1]) == daily_guard_expected(writer, days[-1])
        daily_guard_verified_cache(writer, days[-1])
        nano = ledger.SPEND_EVENT_NANO_COLUMNS["realtime_usd"]
        writer._conn.execute(f"UPDATE spend_events SET {nano}={nano}+1 WHERE id=?", (identifier,))
        writer._conn.commit()
        assert daily_guard_roots(days[-1]) == daily_guard_expected(writer, days[-1])
        writer._conn.execute("DELETE FROM spend_events WHERE id=?", (identifier,))
        writer._conn.commit()
        assert daily_guard_roots(days[-1]) == daily_guard_expected(writer, days[-1])



def check_daily_rollup_today_write_does_not_revalidate_closed_days():
    from spendguard import ledger_daily_rollup
    with daily_guard_fixture(DAILY_GUARD_ROWS) as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        # The pre-dirty-marker implementation re-fingerprints all closed days after
        # a TODAY write. Keep its fingerprint spy as a compatibility probe so
        # the fail-before result demonstrates the actual invalidation defect.
        recompute_name = ("recompute_rollup_day" if hasattr(ledger_daily_rollup, "recompute_rollup_day")
                          else "spend_daily_rollup_digest")
        with patch.object(ledger_daily_rollup, recompute_name,
                          wraps=getattr(ledger_daily_rollup, recompute_name)) as recompute, \
                patch.object(ledger_daily_rollup, "rollup_fingerprint_audit", create=True) as audit, \
                patch("logging.Logger.info") as info_log, patch("logging.Logger.warning") as warning_log:
            writer.record_event({"source": DAILY_GUARD_SOURCE, "day": days[0],
                                 "realtime_usd": DAILY_GUARD_MUTATION_AMOUNT})
            started = time.monotonic()
            actual = budget.spent_all_time()
            elapsed = time.monotonic() - started
            assert recompute.call_count == 0, recompute.call_count
            assert audit.call_count == 0, audit.call_args_list
            assert elapsed < DAILY_GUARD_HOT_READ_BOUND_SECONDS * runner_budget_scale, elapsed
            logged = " ".join(str(call).lower() for call in (*info_log.call_args_list,
                                                            *warning_log.call_args_list))
            assert not any(message in logged for message in DAILY_GUARD_BUSY_MESSAGES), logged
        assert actual == daily_guard_expected(writer)[0]
        assert not list(writer._conn.execute(f"SELECT day FROM {DAILY_GUARD_DIRTY_TABLE}"))
        print(f"  post-TODAY-write read={elapsed * 1000:.3f} ms; closed recomputations=0")


def check_daily_rollup_publication_uses_admitted_writer():
    from spendguard.store.money_ledger import ledger_writer_accessors
    with daily_guard_fixture() as (writer, days):
        admitted = threading.Event()
        bypassed = threading.Event()
        original_write = ledger_writer_accessors.run_wired_ledger_write
        original_open = config.open_ledger_maintenance_connection

        def daily_guard_observe_writer_admission(callback, target, **kwargs):
            def daily_guard_record_writer_execution():
                if callback.__name__ == "apply_daily_memo_on_writer":
                    assert ledger_writer_accessors.resolve_active_ledger_writer_connection(target) is not None
                    admitted.set()
                return callback()
            return original_write(daily_guard_record_writer_execution, target, **kwargs)

        def daily_guard_detect_direct_publisher(*args, **kwargs):
            bypassed.set()
            return original_open(*args, **kwargs)

        with patch.object(ledger_writer_accessors, "run_wired_ledger_write",
                          side_effect=daily_guard_observe_writer_admission), \
                patch.object(config, "open_ledger_maintenance_connection",
                             side_effect=daily_guard_detect_direct_publisher):
            assert budget.spent_since(None) == daily_guard_expected(writer)[0]
            assert not bypassed.is_set(), "foreground memo opened its own write connection"
            assert admitted.is_set(), "memo publication did not complete on the ledger writer"


def check_daily_rollup_counter_advances_on_publication():
    from spendguard.store.money_ledger import read_closed_day_change_counter
    with daily_guard_fixture() as (writer, _days):
        initial = read_closed_day_change_counter(writer._conn)
        budget.spent_since(None)
        assert read_closed_day_change_counter(writer._conn) > initial


def check_daily_rollup_counter_advances_on_projection_repairs():
    from spendguard.store.money_ledger import read_closed_day_change_counter
    from spendguard.store.money_ledger import ledger_daily_rollup, ledger_push_rollup, ledger_receipt_est_rollup
    with patch.object(ledger_daily_rollup, "schedule_rollup_fingerprint_audit"):
        with daily_guard_fixture() as (writer, days):
            daily_guard_verified_cache(writer, days[-1])
            context = ledger_daily_rollup._ROLLUP_AUDIT_CONTEXTS[str(pathlib.Path(writer.db_path).resolve())]
            boundary = ledger_daily_rollup.reporting_rollup_open_day(config.spend_daily_rollup_reporting_timezone())
            for maintain in (ledger_push_rollup.maintain_push_rollup,
                             ledger_receipt_est_rollup.maintain_receipt_est_rollup):
                initial = read_closed_day_change_counter(writer._conn)
                maintain(context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS, 1)
                assert read_closed_day_change_counter(writer._conn) > initial, maintain.__name__


def check_daily_rollup_stale_publication_recomputes_on_writer():
    from spendguard import ledger_daily_rollup
    from spendguard.store.money_ledger import ledger_writer_accessors
    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        path = pathlib.Path(writer.db_path).resolve()
        watch = config.open_ledger_connection(path.as_uri() + "?mode=ro", uri=True, tune=False,
                                              timeout=config.SPEND_DAILY_ROLLUP_WRITE_TIMEOUT_S)
        version = watch.execute("PRAGMA data_version").fetchone()[0]
        old_rows = ledger_daily_rollup.recompute_rollup_day(writer, days[-1])
        writer.record_event({"source": DAILY_GUARD_RACE_SOURCE, "day": days[-1],
                             "realtime_usd": DAILY_GUARD_MUTATION_AMOUNT})
        original = ledger_writer_accessors.run_wired_ledger_write
        admitted = []

        def daily_guard_track_publication_admission(callback, target, **kwargs):
            def daily_guard_check_publication_owner():
                admitted.append(ledger_writer_accessors.resolve_active_ledger_writer_connection(target) is not None)
                return callback()
            return original(daily_guard_check_publication_owner, target, **kwargs)

        with patch.object(ledger_writer_accessors, "run_wired_ledger_write",
                          side_effect=daily_guard_track_publication_admission):
            ledger_daily_rollup._apply_spend_daily_memo(
                writer, old_rows, {days[-1]: None}, None, watch, version)
        assert len(admitted) >= 2 and all(admitted), admitted
        assert not writer._conn.execute(f"SELECT day FROM {DAILY_GUARD_DIRTY_TABLE} WHERE day=?", (days[-1],)).fetchall()
        digest = writer._conn.execute(f"SELECT fingerprint FROM {DAILY_GUARD_FINGERPRINT_TABLE} WHERE day=?",
                                      (days[-1],)).fetchone()[0]
        assert digest == ledger_daily_rollup.spend_daily_rollup_digest(
            ledger_daily_rollup.recompute_rollup_day(writer, days[-1]))


def check_daily_rollup_backdated_write_dirties_only_that_day():
    from spendguard import ledger_daily_rollup
    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        writer.record_event({"source": DAILY_GUARD_SOURCE, "day": days[-1],
                             "realtime_usd": DAILY_GUARD_MUTATION_AMOUNT})
        assert [row[0] for row in writer._conn.execute(
            f"SELECT day FROM {DAILY_GUARD_DIRTY_TABLE}")] == [days[-1]], list(writer._conn.execute(f"SELECT * FROM {DAILY_GUARD_DIRTY_TABLE}"))
        original_reader = ledger_daily_rollup.read_daily_rollup_category
        accelerated_results = []

        def daily_guard_require_dirty_aggregate(candidate, *args, **kwargs):
            result = original_reader(candidate, *args, **kwargs)
            accelerated_results.append(result)
            assert result is not None, "dirty-day read fell through to a full category heap scan"
            return result

        with patch.object(ledger_daily_rollup, "recompute_rollup_day",
                          wraps=ledger_daily_rollup.recompute_rollup_day) as recompute, \
                patch.object(ledger_daily_rollup, "read_daily_rollup_category",
                             side_effect=daily_guard_require_dirty_aggregate):
            actual = budget.spent_all_time()
        assert accelerated_results, "dirty-day aggregate was not dispatched"
        assert [call.args[1] for call in recompute.call_args_list] == [days[-1]]
        assert actual == daily_guard_expected(writer)[0]
        assert not list(writer._conn.execute(f"SELECT day FROM {DAILY_GUARD_DIRTY_TABLE}"))


def check_daily_rollup_concurrent_backdated_write_not_lost():
    from spendguard import ledger_daily_rollup
    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        writer.record_event({"source": DAILY_GUARD_SOURCE, "day": days[-1],
                             "realtime_usd": DAILY_GUARD_MUTATION_AMOUNT})
        before_race = daily_guard_expected(writer)[0]
        original_recompute = ledger_daily_rollup.recompute_rollup_day
        raced = []

        def daily_guard_race_dirty_recomputation(candidate, day):
            rows = original_recompute(candidate, day)
            if not raced:
                before_count = writer._conn.execute("SELECT COUNT(*) FROM spend_events").fetchone()[0]
                raced.append(writer.record_event({"source": DAILY_GUARD_RACE_SOURCE, "day": day,
                                                  "realtime_usd": DAILY_GUARD_MUTATION_AMOUNT}))
                assert writer._conn.execute("SELECT COUNT(*) FROM spend_events").fetchone()[0] > before_count
            return rows

        with patch.object(ledger_daily_rollup, "recompute_rollup_day",
                          side_effect=daily_guard_race_dirty_recomputation):
            assert budget.spent_all_time() == before_race
        assert raced, "concurrent writer was not interleaved"
        assert [row[0] for row in writer._conn.execute(
            f"SELECT day FROM {DAILY_GUARD_DIRTY_TABLE}")] == [days[-1]], list(writer._conn.execute(f"SELECT * FROM {DAILY_GUARD_DIRTY_TABLE}"))
        assert budget.spent_all_time() == daily_guard_expected(writer)[0]
        assert not list(writer._conn.execute(f"SELECT day FROM {DAILY_GUARD_DIRTY_TABLE}"))


def check_daily_rollup_audit_runs_off_hot_path():
    from spendguard import ledger_daily_rollup
    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        original_recompute = ledger_daily_rollup.recompute_rollup_day
        observed_snapshots = []

        def daily_guard_observe_audit_snapshot(candidate, day):
            observed_snapshots.append(getattr(candidate, "_budget_projection_snapshot", False))
            return original_recompute(candidate, day)

        # Corrupt both stored measure and its checksum: a memo-integrity check
        # alone cannot detect this drift away from the authoritative heap.
        nano = ledger.SPEND_EVENT_NANO_COLUMNS["realtime_usd"]
        writer._conn.execute(f"UPDATE {DAILY_GUARD_ROLLUP_TABLE} SET {nano}='0' WHERE day=?", (days[-1],))
        dimensions = ",".join(ledger_daily_rollup.DAILY_ROLLUP_DIMENSIONS)
        money_columns = ",".join(ledger.SPEND_EVENT_NANO_COLUMNS.values())
        corrupted_rows = [tuple(row) for row in writer._conn.execute(
            f"SELECT day,{dimensions},{money_columns},event_count,max_event_rowid "
            f"FROM {DAILY_GUARD_ROLLUP_TABLE} WHERE day=?", (days[-1],))]
        writer._conn.execute(f"UPDATE {DAILY_GUARD_FINGERPRINT_TABLE} SET fingerprint=? WHERE day=?",
                             (ledger_daily_rollup.spend_daily_rollup_digest(corrupted_rows), days[-1]))
        writer._conn.commit()
        from spendguard.store.money_ledger import ledger_writer_accessors
        original_write = ledger_writer_accessors.run_wired_ledger_write
        owner_checks = []

        def daily_guard_observe_audit_owner(callback, path, **kwargs):
            def daily_guard_check_owner():
                owner_checks.append(ledger_writer_accessors.resolve_active_ledger_writer_connection(path) is not None)
                return callback()
            return original_write(daily_guard_check_owner, path, **kwargs)

        with patch.object(ledger_writer_accessors, "run_wired_ledger_write", side_effect=daily_guard_observe_audit_owner), \
                patch.object(ledger_daily_rollup, "recompute_rollup_day",
                          side_effect=daily_guard_observe_audit_snapshot) as recompute, \
                patch.object(ledger_daily_rollup._DAILY_ROLLUP_LOG, "warning") as warning_log, \
                patch.object(ledger_daily_rollup._DAILY_ROLLUP_LOG, "info") as info_log:
            daily_guard_complete_fingerprint_audit(writer, force=True)
            assert owner_checks and all(owner_checks), "audit state did not use the ledger writer"
            assert observed_snapshots and all(observed_snapshots), observed_snapshots
            assert days[-1] in [call.args[1] for call in recompute.call_args_list]
            assert warning_log.called or info_log.called, "audit mismatch was not logged"
            assert budget.spent_all_time() == daily_guard_expected(writer)[0]
            recompute.reset_mock()
            with patch.object(config, "spend_daily_rollup_audit_interval_seconds",
                              return_value=DAILY_GUARD_HOT_READ_BOUND_SECONDS):
                daily_guard_complete_fingerprint_audit(writer)
                assert recompute.call_count == 0, "maintenance ignored its cadence"
        with patch.object(ledger_daily_rollup, "rollup_fingerprint_audit") as audit:
            daily_guard_roots(days[-1])
            assert audit.call_count == 0, "foreground read invoked full audit"


def check_daily_rollup_audit_refusal_keeps_discovered_drift_dirty():
    from spendguard import ledger_daily_rollup
    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        nano = ledger.SPEND_EVENT_NANO_COLUMNS["realtime_usd"]
        # Simulate corruption outside trigger coverage, then refuse repair.
        writer._conn.execute(f"UPDATE {ledger_daily_rollup.ROLLUP_STATE_TABLE} SET publishing=1")
        writer._conn.execute(f"UPDATE {DAILY_GUARD_ROLLUP_TABLE} SET {nano}='0' WHERE day=?", (days[-1],))
        writer._conn.execute(f"UPDATE {ledger_daily_rollup.ROLLUP_STATE_TABLE} SET publishing=0")
        writer._conn.commit()
        assert not writer._conn.execute(f"SELECT day FROM {DAILY_GUARD_DIRTY_TABLE}").fetchall()
        with patch.object(ledger_daily_rollup, "_publish_spend_daily_memo"):
            daily_guard_complete_fingerprint_audit(writer, force=True)
        marked = {row[0] for row in writer._conn.execute(f"SELECT day FROM {DAILY_GUARD_DIRTY_TABLE}")}
        assert days[-1] in marked, marked
        assert budget.spent_all_time() == daily_guard_expected(writer)[0]


def check_daily_rollup_audit_refuses_cache_when_dirty_marker_fails():
    from spendguard import ledger_daily_rollup
    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        nano = ledger.SPEND_EVENT_NANO_COLUMNS["realtime_usd"]
        writer._conn.execute(f"UPDATE {DAILY_GUARD_ROLLUP_TABLE} SET {nano}='0' WHERE day=?", (days[-1],))
        writer._conn.commit()
        key = str(pathlib.Path(writer.db_path).resolve())
        with patch.object(ledger_daily_rollup._DAILY_ROLLUP_LOG, "warning", side_effect=RuntimeError("marker refused")):
            refused = False
            try:
                daily_guard_complete_fingerprint_audit(writer, force=True)
            except RuntimeError:
                refused = True
        assert refused, "audit should propagate marker failure"
        assert key in ledger_daily_rollup._ROLLUP_AUDIT_UNTRUSTED
        assert budget.spent_all_time() == daily_guard_expected(writer)[0]
        daily_guard_complete_fingerprint_audit(writer, force=True)
        assert key not in ledger_daily_rollup._ROLLUP_AUDIT_UNTRUSTED


def check_daily_rollup_fallback_on_missing_or_corrupt_rollup():
    with daily_guard_fixture() as (writer, days):
        from spendguard import ledger_daily_rollup
        daily_guard_verified_cache(writer, days[-1])
        nano = ledger.SPEND_EVENT_NANO_COLUMNS["realtime_usd"]
        for mutation in (f"UPDATE {DAILY_GUARD_ROLLUP_TABLE} SET {nano}='NaN'",
                         f"DELETE FROM {DAILY_GUARD_ROLLUP_TABLE} WHERE rowid=(SELECT MIN(rowid) FROM {DAILY_GUARD_ROLLUP_TABLE})"):
            writer._conn.execute(mutation)
            writer._conn.commit()
            with patch.object(ledger_daily_rollup._DAILY_ROLLUP_LOG, "info") as refresh_log:
                assert daily_guard_roots(days[-1]) == daily_guard_expected(writer, days[-1])
                assert refresh_log.called, "corrupt or missing cache must log degradation"
            daily_guard_verified_cache(writer, days[-1])
        for table in (DAILY_GUARD_ROLLUP_TABLE, DAILY_GUARD_FINGERPRINT_TABLE):
            writer._conn.execute(f"DROP TABLE IF EXISTS {table}")
            writer._conn.commit()
            assert daily_guard_roots(days[-1]) == daily_guard_expected(writer, days[-1])
        with patch.object(ledger.SpendLedger, "_cat_dec", side_effect=sqlite3.OperationalError("injected heap failure")):
            try:
                budget.spent_since(days[-1])
            except Exception:
                pass
            else:
                raise AssertionError("underlying heap failure returned money")


def check_daily_rollup_cache_day_move_invalidates_both_days():
    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        displaced_day = (datetime.date.fromisoformat(days[-1])
                         - datetime.timedelta(days=DAILY_GUARD_CLOSED_DAYS)).isoformat()
        writer._conn.execute(
            f"UPDATE {DAILY_GUARD_ROLLUP_TABLE} SET day=? WHERE day=?",
            (displaced_day, days[-1]))
        writer._conn.commit()
        marked = {row[0] for row in writer._conn.execute(f"SELECT day FROM {DAILY_GUARD_DIRTY_TABLE}")}
        assert {displaced_day, days[-1]} <= marked, marked
        assert daily_guard_roots(None) == daily_guard_expected(writer)


def check_daily_rollup_reopen_missing_memo_rebuilds_boundary():
    for table in (DAILY_GUARD_ROLLUP_TABLE, DAILY_GUARD_FINGERPRINT_TABLE, DAILY_GUARD_DIRTY_TABLE):
        with daily_guard_fixture() as (writer, days):
            daily_guard_verified_cache(writer, days[-1])
            writer._conn.execute(f"DROP TABLE {table}")
            writer._conn.commit()
            reopened = ledger.SpendLedger(writer.db_path,
                                          owned_connection=config.open_ledger_connection(writer.db_path))
            try:
                assert daily_guard_roots(None) == daily_guard_expected(writer)
            finally:
                reopened._conn.close()


def check_daily_rollup_cold_rebuild_removes_aggregate_only_orphans():
    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        writer._conn.execute(f"DROP TABLE {DAILY_GUARD_FINGERPRINT_TABLE}")
        writer._conn.commit()
        reopened = ledger.SpendLedger(writer.db_path,
                                      owned_connection=config.open_ledger_connection(writer.db_path))
        try:
            # The partial loss resets the trusted frontier. Raw deletes during
            # that cold interval need no marker, but retained memos must vanish.
            reopened._conn.execute("DELETE FROM spend_events WHERE day=?", (days[-1],))
            reopened._conn.commit()
            assert reopened._conn.execute(
                f"SELECT COUNT(*) FROM {DAILY_GUARD_ROLLUP_TABLE} WHERE day=?",
                (days[-1],)).fetchone()[0] > 0
            assert daily_guard_roots(None) == daily_guard_expected(writer)
            assert reopened._conn.execute(
                f"SELECT COUNT(*) FROM {DAILY_GUARD_ROLLUP_TABLE} WHERE day=?",
                (days[-1],)).fetchone()[0] == 0
        finally:
            reopened._conn.close()


def check_daily_rollup_snapshot_semantics_preserved():
    for pin_before_first_rollup in (False, True):
        with daily_guard_fixture() as (writer, days):
            daily_guard_verified_cache(writer, days[-1])
            baseline = daily_guard_expected(writer)[0]
            with budget.budget_projection_reader() as snapshot:
                if pin_before_first_rollup:
                    # Any earlier consumer can pin SQLite's transaction before
                    # this snapshot invokes its first money/rollup operation.
                    snapshot._conn.execute("SELECT COUNT(*) FROM spend_events").fetchone()
                    first = baseline
                else:
                    first = snapshot.spent_dec(deadline_s=None)
                writer.record_event({"source": DAILY_GUARD_SOURCE, "day": days[-1],
                                     "realtime_usd": DAILY_GUARD_MUTATION_AMOUNT})
                assert float(snapshot.spent_dec(deadline_s=None)) == float(first) == baseline
            after_snapshot = budget.spent_since(None)
            expected_after_snapshot = daily_guard_expected(writer)[0]
            assert after_snapshot == expected_after_snapshot, (after_snapshot, expected_after_snapshot, baseline)
            print(f"  snapshot exact; arbitrary SQL pinned before first rollup={pin_before_first_rollup}")
    with daily_guard_fixture() as (writer, days):
        baseline = daily_guard_expected(writer)[0]
        interleaved_commits = []

        from spendguard import ledger_daily_rollup
        original_publish = ledger_daily_rollup._apply_spend_daily_memo
        def daily_guard_publish_then_backdated_writer(*args, **kwargs):
            original_publish(*args, **kwargs)
            interleaved_commits.append(writer.record_event({
                "source": DAILY_GUARD_SOURCE, "day": days[-1],
                "realtime_usd": DAILY_GUARD_MUTATION_AMOUNT}))

        with patch.object(ledger_daily_rollup, "_apply_spend_daily_memo",
                          side_effect=daily_guard_publish_then_backdated_writer):
            assert budget.spent_since(None) == baseline
        assert interleaved_commits, "publication COMMIT interleave did not execute"
        after_publish = daily_guard_expected(writer)[0]
        assert after_publish != baseline
        assert budget.spent_since(None) == after_publish
        daily_guard_verified_cache(writer, days[-1])
        print("  committed backdated write between cache COMMIT and verification remains exact")


def check_daily_rollup_migration_additive_idempotent():
    with daily_guard_fixture() as (writer, days):
        baseline = tuple(tuple(row) for row in writer._conn.execute("SELECT * FROM spend_events ORDER BY id"))
        daily_guard_roots(days[-1])
        assert DAILY_GUARD_ROLLUP_TABLE in daily_guard_tables(writer)
        assert DAILY_GUARD_FINGERPRINT_TABLE in daily_guard_tables(writer)
        assert DAILY_GUARD_DIRTY_TABLE in daily_guard_tables(writer)
        for _ in range(DAILY_GUARD_SCHEMA_REOPENS):
            reopened = ledger.SpendLedger(writer.db_path, owned_connection=config.open_ledger_connection(writer.db_path))
            reopened._conn.close()
        assert tuple(tuple(row) for row in writer._conn.execute("SELECT * FROM spend_events ORDER BY id")) == baseline


def check_daily_rollup_config_and_naming():
    with daily_guard_fixture() as (writer, days):
        daily_guard_roots(days[-1])
        columns = {row[1] for row in writer._conn.execute(f"PRAGMA table_info({DAILY_GUARD_ROLLUP_TABLE})")}
        assert columns, "rollup schema missing"
        assert not {"conv_id", "chain", "project_primary"}.intersection(columns), columns
        with patch.dict(os.environ, {"SPENDGUARD_REPORTING_TZ": "Pacific/Honolulu"}):
            assert config.spend_daily_rollup_reporting_timezone() == os.environ["SPENDGUARD_REPORTING_TZ"]


def check_daily_rollup_rollup_is_orders_of_magnitude_smaller_than_heap():
    with daily_guard_fixture(DAILY_GUARD_ROWS) as (writer, days):
        daily_guard_roots(days[-1])
        rolled = writer._conn.execute(f"SELECT COUNT(*) FROM {DAILY_GUARD_ROLLUP_TABLE}").fetchone()[0]
        heap = writer._conn.execute("SELECT COUNT(*) FROM spend_events").fetchone()[0]
        assert 0 < rolled < heap / DAILY_GUARD_RATIO_DENOMINATOR, (rolled, heap)
        print(f"  rollup_rows={rolled}; heap_rows={heap}; ratio={rolled / heap}")


# The differential grid is deliberately independent of the roll-up and _cat_dec.
DAILY_GRID_SOURCE = "daily-grid"
DAILY_GRID_PHASE = "grid-phase"
DAILY_GRID_INTENT = "grid:intent"
DAILY_GRID_OTHER_INTENT = "grid:other"
DAILY_GRID_UNRELATED_INTENT = "unrelated:intent"
DAILY_GRID_NANOS_PER_DOLLAR = 1000000000
DAILY_GRID_WINDOW_SECONDS = 86400
DAILY_PUSH_CLOSED_DAYS = 64
DAILY_PUSH_ROWS_PER_DAY = 2


def check_daily_rollup_push_open_only_before_initialization():
    """An uninitialized projection serves only after proving no closed day exists."""
    from spendguard.store.money_ledger import ledger_daily_rollup, ledger_push_rollup

    with daily_guard_fixture(DAILY_GUARD_ROWS) as (writer, days):
        writer._conn.execute("UPDATE spend_events SET day=?", (days[0],))
        writer._conn.commit()
        expected = writer.sum_by(
            list(ledger_push_rollup.PUSH_ROLLUP_DIMENSIONS), cols=ledger.BILLED_USD_COLS,
            filt=writer._NOT_UNPRICED + " AND COALESCE(billed, 1) = 1",
            int_cols=list(ledger_push_rollup.PUSH_ROLLUP_TOKENS))
        with patch.object(ledger_daily_rollup, "request_push_rollup_maintenance") as requested:
            assert writer.push_rollup_groups(ledger.BILLED_USD_COLS) == expected
            requested.assert_called_once_with(writer.db_path)
            writer._conn.execute("UPDATE spend_events SET day=? WHERE id=(SELECT id FROM spend_events LIMIT 1)", (days[-1],))
            writer._conn.commit()
            try:
                writer.push_rollup_groups(ledger.BILLED_USD_COLS)
            except RuntimeError:
                pass
            else:
                raise AssertionError("closed events require the initialized projection")


def check_daily_rollup_push_uses_bounded_heap_and_matches_full_grouping():
    """The push keeps exact grouped values without scanning the closed heap."""
    from spendguard.egress import saas
    from spendguard.store.spend_search import ledger_read, ledger_read_accessors
    from spendguard.store.money_ledger import ledger_daily_rollup, ledger_push_rollup

    with daily_guard_fixture(DAILY_PUSH_CLOSED_DAYS * DAILY_PUSH_ROWS_PER_DAY) as (writer, days):
        today = datetime.date.fromisoformat(days[0])
        for index, (event_id,) in enumerate(writer._conn.execute("SELECT id FROM spend_events")):
            day = (today - datetime.timedelta(days=index % (DAILY_PUSH_CLOSED_DAYS + 1))).isoformat()
            writer._conn.execute("UPDATE spend_events SET day=? WHERE id=?", (day, event_id))
        writer._conn.commit()
        grouped = writer.sum_by(
            ["day", "provider", "model", "cost_type", "is_meta", "project_primary"],
            cols=ledger.BILLED_USD_COLS,
            filt=writer._NOT_UNPRICED + " AND COALESCE(billed, 1) = 1",
            int_cols=["in_tok", "out_tok", "cache_read_tok"])
        expected = [dict(day=day, provider=provider or "?", model=model or "?",
                         kind="meta" if is_meta else (cost_type or "workload"),
                         project=project or "", cost=float(values["usd"]), calls=values["n"],
                         in_tok=values["in_tok"], out_tok=values["out_tok"],
                         cache_read_tok=values["cache_read_tok"])
                    for (day, provider, model, cost_type, is_meta, project), values in grouped.items()]
        daily_guard_verified_cache(writer, None)
        context = ledger_daily_rollup._ROLLUP_AUDIT_CONTEXTS[str(pathlib.Path(writer.db_path).resolve())]
        boundary = ledger_daily_rollup.reporting_rollup_open_day(config.spend_daily_rollup_reporting_timezone())
        while not ledger_push_rollup.maintain_push_rollup(
                context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS,
                ledger_daily_rollup.ROLLUP_AUDIT_DAYS_PER_TICK):
            pass
        statements = []
        original_reader = ledger_read_accessors.resolve__ledger_read_connection
        original_direct_reader = ledger_read._ledger_read_connection

        @contextlib.contextmanager
        def daily_push_trace_reader(*args, **kwargs):
            with original_reader(*args, **kwargs) as connection:
                connection.set_trace_callback(statements.append)
                try:
                    yield connection
                finally:
                    connection.set_trace_callback(None)

        @contextlib.contextmanager
        def daily_push_trace_direct_reader(*args, **kwargs):
            with original_direct_reader(*args, **kwargs) as connection:
                connection.set_trace_callback(statements.append)
                try:
                    yield connection
                finally:
                    connection.set_trace_callback(None)

        with patch.object(ledger_read_accessors, "resolve__ledger_read_connection", daily_push_trace_reader), \
                patch.object(ledger_read, "_ledger_read_connection", daily_push_trace_direct_reader), \
                patch.object(saas, "contributor"), patch.object(saas, "saas_connection"), \
                patch.object(saas, "_project_filter"), \
                patch.object(saas, "build_rollup_rows", side_effect=lambda raw, _ref, _flt: raw):
            actual = saas._rollup_rows()
        assert sorted(actual, key=repr) == sorted(expected, key=repr)
        heap_reads = [statement.lower() for statement in statements
                      if "from spend_events" in statement.lower()]
        assert heap_reads, "query spy did not observe the live-day heap read"
        assert all("day" in statement.partition(" where ")[2].partition(" group by ")[0]
                   for statement in heap_reads), heap_reads
        corrupt_day = writer._conn.execute("SELECT MIN(day) FROM spend_events WHERE day<?", (boundary,)).fetchone()[0]
        audit_day, mismatch = ledger_daily_rollup._next_rollup_audit_day(
            context, writer.db_path, None, boundary, DAILY_GUARD_HOT_READ_BOUND_SECONDS)
        assert audit_day == corrupt_day and not mismatch
        writer._conn.execute(f"UPDATE {ledger_push_rollup.PUSH_ROLLUP_TABLE} SET n=n+1 WHERE day=?", (corrupt_day,))
        writer._conn.commit()
        audit_day, mismatch = ledger_daily_rollup._next_rollup_audit_day(
            context, writer.db_path, None, boundary, DAILY_GUARD_HOT_READ_BOUND_SECONDS)
        assert audit_day == corrupt_day and mismatch
        daily_guard_complete_fingerprint_audit(writer, force=True)
        assert writer._conn.execute(
            f"SELECT 1 FROM {ledger_push_rollup.PUSH_ROLLUP_DIRTY_TABLE} WHERE day=?", (corrupt_day,)).fetchone()
        with patch.object(ledger_daily_rollup, "request_push_rollup_maintenance"):
            try:
                writer.push_rollup_groups(ledger.BILLED_USD_COLS)
            except RuntimeError:
                pass
            else:
                raise AssertionError("corrupt push projection must fail closed after audit")
        while not ledger_push_rollup.maintain_push_rollup(
                context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS,
                ledger_daily_rollup.ROLLUP_AUDIT_DAYS_PER_TICK):
            pass
        assert writer.push_rollup_groups(ledger.BILLED_USD_COLS) == grouped
        event_id = writer._conn.execute("SELECT id FROM spend_events WHERE day=? LIMIT 1", (days[-1],)).fetchone()[0]
        for mutation in ("UPDATE spend_events SET in_tok=NULL WHERE id=?", "DELETE FROM spend_events WHERE id=?"):
            writer._conn.execute(mutation, (event_id,))
            writer._conn.commit()
            with patch.object(ledger_daily_rollup, "request_push_rollup_maintenance"):
                try:
                    writer.push_rollup_groups(ledger.BILLED_USD_COLS)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("dirty push projection must fail closed")
            while not ledger_push_rollup.maintain_push_rollup(
                    context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS,
                    ledger_daily_rollup.ROLLUP_AUDIT_DAYS_PER_TICK):
                pass
            assert writer.push_rollup_groups(ledger.BILLED_USD_COLS) == writer.sum_by(
                list(ledger_push_rollup.PUSH_ROLLUP_DIMENSIONS), cols=ledger.BILLED_USD_COLS,
                filt=writer._NOT_UNPRICED + " AND COALESCE(billed, 1) = 1",
                int_cols=list(ledger_push_rollup.PUSH_ROLLUP_TOKENS))
        next_boundary = (datetime.date.fromisoformat(boundary) + datetime.timedelta(days=1)).isoformat()
        while not ledger_push_rollup.maintain_push_rollup(
                context, next_boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS,
                ledger_daily_rollup.ROLLUP_AUDIT_DAYS_PER_TICK):
            pass
        with patch.object(ledger_daily_rollup, "reporting_rollup_open_day", return_value=next_boundary):
            assert writer.push_rollup_groups(ledger.BILLED_USD_COLS) == writer.sum_by(
                list(ledger_push_rollup.PUSH_ROLLUP_DIMENSIONS), cols=ledger.BILLED_USD_COLS,
                filt=writer._NOT_UNPRICED + " AND COALESCE(billed, 1) = 1",
                int_cols=list(ledger_push_rollup.PUSH_ROLLUP_TOKENS))


def daily_grid_raw_total(connection, since=None, where=None):
    """Aggregate the complete committed heap without any ledger aggregation helper."""
    rows = connection.execute(
        "SELECT *, CAST(ROUND(batch_usd * ?) AS INTEGER) AS batch_fallback, "
        "CAST(ROUND(realtime_usd * ?) AS INTEGER) AS realtime_fallback FROM spend_events",
        (DAILY_GRID_NANOS_PER_DOLLAR, DAILY_GRID_NANOS_PER_DOLLAR)).fetchall()
    total = 0
    for row in rows:
        if (since is not None and (row["day"] is None or row["day"] < since)):
            continue
        if any(row[key] != value for key, value in (where or {}).items()):
            continue
        if (row["is_meta"] or row["reconciled"] or row["status"] in ("void", "reversed")
                or row["cost_basis"] == "reconstructed"):
            continue
        for column in ("batch", "realtime"):
            amount = row[f"{column}_usd_nano"]
            if amount is None and row["currency"] == DAILY_GUARD_CANONICAL_CURRENCY:
                amount = row[f"{column}_fallback"]
            total += amount or 0
    return float(Decimal(total) / DAILY_GRID_NANOS_PER_DOLLAR)


@contextlib.contextmanager
def daily_grid_trace_request(work):
    """Count SQLite trace callbacks on request and publication connections."""
    from spendguard.store.spend_search import ledger_read_accessors
    from spendguard.store.money_ledger import ledger_wal_maintenance
    original_checkpoint = ledger_wal_maintenance.truncate_ledger_wal_bounded
    original_reader = ledger_read_accessors.resolve__ledger_read_connection
    original_writer = config.open_ledger_maintenance_connection

    def daily_grid_trace_sql(statement):
        work["trace_callbacks"] += 1
        command = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else ""
        if command in {"INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER"}:
            work["write_trace_callbacks"] += 1
        if command == "PRAGMA" and "wal_checkpoint" in statement.lower():
            work["checkpoint_trace_callbacks"] += 1

    @contextlib.contextmanager
    def daily_grid_trace_reader(*args, **kwargs):
        with original_reader(*args, **kwargs) as connection:
            connection.set_trace_callback(daily_grid_trace_sql)
            try:
                yield connection
            finally:
                connection.set_trace_callback(None)

    def daily_grid_trace_writer(*args, **kwargs):
        connection = original_writer(*args, **kwargs)
        connection.set_trace_callback(daily_grid_trace_sql)
        return connection

    def daily_grid_observe_checkpoint(*args, **kwargs):
        work["checkpoint_invocations"] += 1
        return original_checkpoint(*args, **kwargs)

    with patch.object(ledger_read_accessors, "resolve__ledger_read_connection", daily_grid_trace_reader), \
            patch.object(config, "open_ledger_maintenance_connection", daily_grid_trace_writer), \
            patch.object(ledger_wal_maintenance, "truncate_ledger_wal_bounded", daily_grid_observe_checkpoint):
        yield


def check_daily_rollup_request_differential_grid():
    """Pin request answers against raw heap; print work, never impose work limits."""
    from spendguard import ledger_daily_rollup
    scenarios = (
        "empty", "cold", "warm", "late_insert", "same_day_update", "move_day",
        "delete", "delete_newest", "corrupt", "missing", "rollover", "uncommitted",
        "phase", "intent_exact", "intent_prefix", "rolling_window",
    )
    for scenario in scenarios:
        with daily_guard_fixture(0 if scenario == "empty" else DAILY_GUARD_REPRESENTATIVE_ROWS) as (writer, days):
            if scenario not in ("empty", "cold"):
                budget.spent_since(None)
            identifier = None
            if scenario in ("late_insert", "same_day_update", "move_day", "delete", "delete_newest",
                            "uncommitted"):
                identifier = writer.record_event({"source": DAILY_GRID_SOURCE, "day": days[-1],
                                                  "realtime_usd": DAILY_GUARD_MUTATION_AMOUNT,
                                                  "intent": DAILY_GRID_INTENT, "phase": DAILY_GRID_PHASE})
                if scenario not in ("late_insert", "uncommitted"):
                    budget.spent_since(None)
            if scenario == "same_day_update":
                writer._conn.execute("UPDATE spend_events SET realtime_usd_nano=realtime_usd_nano+1 WHERE id=?", (identifier,))
            elif scenario == "move_day":
                writer._conn.execute("UPDATE spend_events SET day=? WHERE id=?", (days[-2], identifier))
            elif scenario in ("delete", "delete_newest"):
                if scenario == "delete":
                    identifier = writer._conn.execute("SELECT id FROM spend_events WHERE id != ? AND COALESCE(is_meta,0)=0 AND COALESCE(reconciled,0)=0 AND status NOT IN ('void','reversed') AND cost_basis != 'reconstructed' ORDER BY rowid LIMIT 1", (identifier,)).fetchone()[0]
                assert writer._conn.execute("DELETE FROM spend_events WHERE id=?", (identifier,)).rowcount == 1
            elif scenario == "corrupt":
                writer._conn.execute(f"UPDATE {DAILY_GUARD_ROLLUP_TABLE} SET realtime_usd_nano='NaN' WHERE day=?", (days[-1],))
            elif scenario == "missing":
                writer._conn.execute(f"DELETE FROM {DAILY_GUARD_ROLLUP_TABLE} WHERE day=?", (days[-1],))
            writer._conn.commit()
            if scenario == "uncommitted":
                writer._conn.execute("BEGIN IMMEDIATE")
                writer._conn.execute("UPDATE spend_events SET realtime_usd_nano=realtime_usd_nano+1 WHERE id=?", (identifier,))
            if scenario == "uncommitted":
                from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline
                try:
                    budget.spent_since(None)
                except LedgerQueryDeadline:
                    pass  # Publication waits for the writer within its deadline.
                else:
                    raise AssertionError("publication bypassed the held SQLite writer")
                finally:
                    writer._conn.rollback()
                assert budget.spent_since(None) == daily_guard_expected(writer)[0]
                continue
            since = days[-2] if scenario == "rolling_window" else None
            scoped = scenario in ("phase", "intent_exact", "intent_prefix")
            if scoped:
                writer._conn.execute("CREATE TABLE IF NOT EXISTS calls (id TEXT, ts TEXT, intent TEXT, cost REAL, cost_nano INTEGER)")
                now = datetime.datetime.now(datetime.timezone.utc)
                for index, (intent, offset, cost) in enumerate((
                        (DAILY_GRID_INTENT, 0, 1), (DAILY_GRID_OTHER_INTENT, 0, 2),
                        (DAILY_GRID_UNRELATED_INTENT, 0, 8),
                        (DAILY_GRID_INTENT, DAILY_GRID_WINDOW_SECONDS * 2, 4))):
                    ts = (now - datetime.timedelta(seconds=offset)).isoformat(timespec="seconds")
                    writer._conn.execute("INSERT INTO calls VALUES (?,?,?,?,?)",
                                         (str(index), ts, intent, cost, cost * DAILY_GRID_NANOS_PER_DOLLAR))
                writer._conn.commit()
            where = None
            # A second connection sees only the committed version during the writer case.
            oracle_connection = sqlite3.connect(writer.db_path)
            oracle_connection.row_factory = sqlite3.Row
            try:
                if scoped:
                    cutoff = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
                        seconds=DAILY_GRID_WINDOW_SECONDS)).isoformat(timespec="seconds")
                    expected = sum(row["cost_nano"] for row in oracle_connection.execute("SELECT * FROM calls")
                                   if row["ts"] >= cutoff and (
                                       row["intent"] in (DAILY_GRID_INTENT, DAILY_GRID_OTHER_INTENT)
                                       if scenario == "phase" else
                                       row["intent"].startswith("grid:") if scenario == "intent_prefix" else
                                       row["intent"] == DAILY_GRID_INTENT)) / DAILY_GRID_NANOS_PER_DOLLAR
                else:
                    expected = daily_grid_raw_total(oracle_connection, since, where)
            finally:
                oracle_connection.close()
            work = {"trace_callbacks": 0, "write_trace_callbacks": 0,
                    "checkpoint_trace_callbacks": 0, "checkpoint_invocations": 0,
                    "recomputed_day_input_rows": 0, "rows_scanned": None, "vm_steps": None}
            recomputed_days = []
            original_recompute = ledger_daily_rollup.recompute_rollup_day

            def daily_grid_observe_recompute(candidate, day, observed=recomputed_days, recompute=original_recompute):
                observed.append(day)
                return recompute(candidate, day)
            boundary = ((datetime.date.fromisoformat(days[0]) + datetime.timedelta(days=1)).isoformat()
                        if scenario == "rollover" else days[0])
            with patch.object(ledger_daily_rollup, "reporting_rollup_open_day", return_value=boundary), \
                    daily_grid_trace_request(work), \
                    patch.object(ledger_daily_rollup, "recompute_rollup_day", daily_grid_observe_recompute):
                if scoped:
                    from spendguard.store.call_corpus import calls
                    with budget.budget_projection_reader():
                        if scenario == "phase":
                            actual = sum(calls.intent_spend(label, DAILY_GRID_WINDOW_SECONDS)
                                         for label in (DAILY_GRID_INTENT, DAILY_GRID_OTHER_INTENT))
                        elif scenario == "intent_prefix":
                            actual = calls.intent_spend("grid:", DAILY_GRID_WINDOW_SECONDS, family=True)
                        else:
                            actual = calls.intent_spend(DAILY_GRID_INTENT, DAILY_GRID_WINDOW_SECONDS)
                else:
                    actual = budget.spent_since(since)
            work["recomputed_day_input_rows"] = sum(
                writer._conn.execute("SELECT COUNT(*) FROM spend_events WHERE day=?", (day,)).fetchone()[0]
                for day in recomputed_days)
            print(f"  grid {scenario}: expected={expected}, actual={actual}, work={work}")
            assert actual == expected, (scenario, actual, expected)
    print(f"  differential grid rows={len(scenarios)}")

def check_daily_rollup_audit_cursor_resumes_after_interruption():
    from spendguard import ledger_daily_rollup
    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        expected = sorted(days[1:])
        observed = []
        original = ledger_daily_rollup.recompute_rollup_day

        def daily_guard_record_audit_day(candidate, day):
            observed.append(day)
            return original(candidate, day)

        def daily_guard_interrupt_audit_day(candidate, day):
            observed.append(day)
            raise sqlite3.OperationalError("interrupted")

        with patch.object(ledger_daily_rollup, "ROLLUP_AUDIT_DAYS_PER_TICK", 1, create=True), \
                patch.object(ledger_daily_rollup, "recompute_rollup_day", side_effect=daily_guard_record_audit_day):
            ledger_daily_rollup.rollup_fingerprint_audit(writer, force=True)
            assert observed == expected[:1], observed
            cursor = writer._conn.execute(
                f"SELECT day,status FROM {ledger_daily_rollup.ROLLUP_AUDIT_CURSOR_TABLE}").fetchone()
            assert tuple(cursor) == (expected[0], "deferred")
        # A new process has no in-memory cadence or pending state.
        audit_key = str(pathlib.Path(writer.db_path).resolve())
        ledger_daily_rollup._ROLLUP_AUDIT_PENDING.discard(audit_key)
        ledger_daily_rollup._ROLLUP_AUDIT_ATTEMPTS.pop(audit_key, None)
        with patch.object(ledger_daily_rollup.threading, "Thread") as worker:
            ledger_daily_rollup.schedule_rollup_fingerprint_audit(writer.db_path)
            worker.assert_not_called()
            assert audit_key in ledger_daily_rollup._ROLLUP_AUDIT_PENDING
        with patch.object(ledger_daily_rollup, "recompute_rollup_day", side_effect=daily_guard_interrupt_audit_day):
            try:
                ledger_daily_rollup.rollup_fingerprint_audit(writer)
            except RuntimeError as failure:
                assert isinstance(failure.__cause__, sqlite3.OperationalError)
            else:
                raise AssertionError("interrupted audit did not propagate")
        assert tuple(writer._conn.execute(
            f"SELECT day,status FROM {ledger_daily_rollup.ROLLUP_AUDIT_CURSOR_TABLE}").fetchone()) == (expected[0], "deferred")
        with patch.object(ledger_daily_rollup, "ROLLUP_AUDIT_DAYS_PER_TICK", 1, create=True), \
                patch.object(ledger_daily_rollup, "recompute_rollup_day", side_effect=daily_guard_record_audit_day):
            for _ in expected:
                ledger_daily_rollup.rollup_fingerprint_audit(writer)
        assert observed == [expected[0], expected[1], *expected[1:]], observed
        assert tuple(writer._conn.execute(
            f"SELECT day,status FROM {ledger_daily_rollup.ROLLUP_AUDIT_CURSOR_TABLE}").fetchone()) == (None, "complete")


def check_daily_rollup_maintenance_resumes_after_audit_read_timeout():
    from spendguard import ledger_daily_rollup
    from spendguard.store.spend_search import LedgerReadTimeout

    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])

        def daily_guard_maintenance_tick():
            return ledger.maintain_closed_day_rollups(
                writer.db_path, deadline_at=time.monotonic() + DAILY_GUARD_AUDIT_COMPLETION_TICK_SECONDS)

        with patch.object(ledger_daily_rollup, "ROLLUP_AUDIT_TICK_SECONDS", DAILY_GUARD_AUDIT_COMPLETION_TICK_SECONDS):
            assert daily_guard_maintenance_tick()["status"] == "complete"
            ledger_daily_rollup.schedule_rollup_fingerprint_audit(writer.db_path)
            original_next = ledger_daily_rollup._next_rollup_audit_day
            visited = []

            def daily_guard_timeout_second_audit_read(context, path, cursor, boundary, remaining):
                visited.append(cursor)
                if len(visited) == DAILY_GUARD_AUDIT_TIMEOUT_READ_NUMBER:
                    raise LedgerReadTimeout(remaining)
                return original_next(context, path, cursor, boundary, remaining)

            with patch.object(ledger_daily_rollup, "_next_rollup_audit_day", daily_guard_timeout_second_audit_read):
                deferred = daily_guard_maintenance_tick()
            assert deferred["status"] == "deferred" and deferred["reason"] == "deadline"
            assert deferred["operation"] == "rollup_fingerprint_audit"
            saved = writer._conn.execute(
                f"SELECT day,status FROM {ledger_daily_rollup.ROLLUP_AUDIT_CURSOR_TABLE}").fetchone()
            assert tuple(saved) == (sorted(days[1:])[0], "deferred")
            with patch.object(ledger_daily_rollup, "_next_rollup_audit_day", wraps=original_next) as resumed:
                assert daily_guard_maintenance_tick()["status"] == "complete"
            assert resumed.call_args_list[0].args[2] == saved[0]
            assert tuple(writer._conn.execute(
                f"SELECT day,status FROM {ledger_daily_rollup.ROLLUP_AUDIT_CURSOR_TABLE}").fetchone()) == (None, "complete")


def check_daily_rollup_audit_elapsed_budget_and_snapshot_lifetimes():
    """Each elapsed tick advances one day using a separately closed snapshot."""
    from spendguard.store.money_ledger import ledger_daily_rollup

    with daily_guard_fixture() as (writer, days):
        daily_guard_verified_cache(writer, days[-1])
        key = str(pathlib.Path(writer.db_path).resolve())
        context = ledger_daily_rollup._ROLLUP_AUDIT_CONTEXTS[key]
        original_snapshot = context._daily_rollup_snapshot_connection
        original_state_write = ledger_daily_rollup._run_rollup_audit_state_write
        clock = [DAILY_GUARD_FAKE_CLOCK_ORIGIN]
        snapshots = []
        active = []

        def daily_guard_delayed_audit_start(path, callback, deadline_at):
            result = original_state_write(path, callback, deadline_at)
            if callback is ledger_daily_rollup._start_rollup_audit_state:
                clock[0] += DAILY_GUARD_AUDIT_START_DELAY_SECONDS
            return result

        @contextlib.contextmanager
        def daily_guard_timed_snapshot(path, time_budget):
            assert not active, "audit snapshots overlap"
            with original_snapshot(path, time_budget=time_budget) as connection:
                active.append(connection)
                snapshots.append(time_budget)
                try:
                    yield connection
                finally:
                    active.pop()
                    clock[0] += DAILY_GUARD_AUDIT_TICK_SECONDS

        with patch.object(context, "_daily_rollup_snapshot_connection", daily_guard_timed_snapshot), \
                patch.object(ledger_daily_rollup, "time", Mock(monotonic=lambda: clock[0])), \
                patch.object(ledger_daily_rollup, "_run_rollup_audit_state_write", daily_guard_delayed_audit_start), \
                patch.object(ledger_daily_rollup, "ROLLUP_AUDIT_TICK_SECONDS", DAILY_GUARD_AUDIT_TICK_SECONDS):
            for day in sorted(days[1:]):
                before = len(snapshots)
                ledger_daily_rollup.rollup_fingerprint_audit(writer, force=True)
                assert len(snapshots) == before + 1
                assert not active
                assert tuple(writer._conn.execute(
                    f"SELECT day,status FROM {ledger_daily_rollup.ROLLUP_AUDIT_CURSOR_TABLE}").fetchone()) == (day, "deferred")
            ledger_daily_rollup.rollup_fingerprint_audit(writer, force=True)
            assert tuple(writer._conn.execute(
                f"SELECT day,status FROM {ledger_daily_rollup.ROLLUP_AUDIT_CURSOR_TABLE}").fetchone()) == (None, "complete")
        assert len(snapshots) == len(days)
        assert all(budget == DAILY_GUARD_AUDIT_TICK_SECONDS - DAILY_GUARD_AUDIT_START_DELAY_SECONDS
                   for budget in snapshots), (snapshots, clock[0])


def test_daily_rollup_fake_clock_ignores_real_clock_boundary():
    """Real monotonic values across a float exponent boundary must not alter budgets."""
    with patch.object(time, "monotonic", return_value=DAILY_GUARD_REAL_CLOCK_BOUNDARY_SEED):
        check_daily_rollup_audit_elapsed_budget_and_snapshot_lifetimes()


RECEIPT_ROLLUP_TEST_DAYS = 20
RECEIPT_ROLLUP_TEST_ROWS = 120
RECEIPT_ROLLUP_TICK_DAYS = 1


def check_daily_rollup_receipt_est_parity_and_resumption():
    """Closed-day projection and bounded live reads match every full-scan cell."""
    from spendguard.store.money_ledger import ledger_daily_rollup, ledger_receipt_est_rollup

    with daily_guard_fixture(RECEIPT_ROLLUP_TEST_ROWS) as (writer, days):
        today = datetime.date.fromisoformat(days[0])
        for index, (event_id,) in enumerate(writer._conn.execute("SELECT id FROM spend_events")):
            day = (today - datetime.timedelta(days=index % (RECEIPT_ROLLUP_TEST_DAYS + 1))).isoformat()
            writer._conn.execute(
                "UPDATE spend_events SET day=?,source=?,org=?,team=?,project_primary=?,"
                "est_chat_usd=?,est_chat_usd_nano=?,billed=?,is_meta=?,reconciled=?,status=? WHERE id=?",
                (day, f"source-{index % 3}", f"org-{index % 2}", f"team-{index % 4}",
                 f"project-{index % 5}", "0.125", 125000000, int(index % 11 == 0),
                 int(index % 13 == 0), int(index % 17 == 0),
                 "void" if index % 19 == 0 else "posted", event_id))
        writer._conn.commit()
        daily_guard_verified_cache(writer, None)
        context = ledger_daily_rollup._ROLLUP_AUDIT_CONTEXTS[str(pathlib.Path(writer.db_path).resolve())]
        boundary = ledger_daily_rollup.reporting_rollup_open_day(config.spend_daily_rollup_reporting_timezone())
        start = (today - datetime.timedelta(days=RECEIPT_ROLLUP_TEST_DAYS)).isoformat()
        end = (today + datetime.timedelta(days=1)).isoformat()
        expected = writer._conn.execute(
            "SELECT source,day,org,team,project_primary,"
            f"SUM(COALESCE(est_chat_usd_nano,0))/{ledger.NANO_USD_PER_USD}.0 FROM spend_events "
            "WHERE day>=? AND day<=? AND est_chat_usd IS NOT NULL AND billed=0 AND "
            f"{writer._LIVE_FILTER} GROUP BY source,day,org,team,project_primary", (start, end)).fetchall()
        completed = ledger_receipt_est_rollup.maintain_receipt_est_rollup(
            context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS, RECEIPT_ROLLUP_TICK_DAYS)
        assert not completed
        first_cursor = tuple(writer._conn.execute(
            f"SELECT cursor,frontier FROM {ledger_receipt_est_rollup.RECEIPT_EST_STATE_TABLE}").fetchone())
        assert first_cursor[0] is not None
        assert not ledger_receipt_est_rollup.maintain_receipt_est_rollup(
            context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS, RECEIPT_ROLLUP_TICK_DAYS)
        writer._conn.execute("UPDATE spend_events SET est_chat_usd=est_chat_usd WHERE day=?", (first_cursor[0],))
        writer._conn.commit()
        expected_full_basis = writer.sum_by("cost_basis", since=start, until=end,
                                            where={"is_meta": 0, "reconciled": 0}, filt=writer._NOT_UNPRICED)
        expected_full_basis = {(key or ""): {"cost": float(value["usd"]), "n": value["n"]}
                               for key, value in expected_full_basis.items()}
        partial_statements = []
        writer._conn.set_trace_callback(partial_statements.append)
        try:
            partial_est = ledger_receipt_est_rollup.read_receipt_est_rollup(writer, start, end, boundary, lambda _: None)
            partial_basis = ledger_receipt_est_rollup.read_receipt_est_rollup(
                writer, start, end, boundary, lambda _: None, basis=True)
        finally:
            writer._conn.set_trace_callback(None)
        assert sorted(partial_est, key=repr) == sorted(map(tuple, expected), key=repr)
        assert partial_basis == expected_full_basis
        assert any(f"FROM {ledger_receipt_est_rollup.RECEIPT_EST_ROLLUP_TABLE}" in statement
                   for statement in partial_statements)
        assert all("day=" in statement.lower().partition(" where ")[2] or
                   "day>=" in statement.lower().partition(" where ")[2]
                   for statement in partial_statements if "from spend_events" in statement.lower())
        ticks = 2
        while not ledger_receipt_est_rollup.maintain_receipt_est_rollup(
                context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS, RECEIPT_ROLLUP_TICK_DAYS):
            ticks += 1
        assert ticks >= RECEIPT_ROLLUP_TEST_DAYS
        closed_end = (datetime.date.fromisoformat(boundary) - datetime.timedelta(days=1)).isoformat()
        expected_basis = writer.sum_by("cost_basis", since=start, until=closed_end,
                                       where={"is_meta": 0, "reconciled": 0}, filt=writer._NOT_UNPRICED)
        money_columns = writer._daily_rollup_money_columns
        measures = ",".join(f"dec_sum(basis_{money_columns[column]})"
                            for column in ledger_receipt_est_rollup.RECEIPT_EST_MONEY)
        basis_rows = writer._conn.execute(
            f"SELECT cost_basis,{measures},SUM(basis_count) "
            f"FROM {ledger_receipt_est_rollup.RECEIPT_EST_ROLLUP_TABLE} "
            "WHERE day>=? AND day<=? AND basis_count>0 GROUP BY cost_basis", (start, closed_end)).fetchall()
        actual_basis = {row[0]: (sum((writer._daily_rollup_nano_to_decimal(int(value or 0))
                                       for value in row[1:-1]), Decimal(0)), row[-1]) for row in basis_rows}
        assert actual_basis == {key: (Decimal(value["usd"]), value["n"])
                                for key, value in expected_basis.items()}
        statements = []
        writer._conn.set_trace_callback(statements.append)
        try:
            actual = ledger_receipt_est_rollup.read_receipt_est_rollup(writer, start, end, boundary, lambda _: None)
            assert ledger_receipt_est_rollup.read_receipt_est_rollup(
                writer, start, end, boundary, lambda _: None, basis=True) == expected_full_basis
        finally:
            writer._conn.set_trace_callback(None)
        assert sorted(map(tuple, actual), key=repr) == sorted(map(tuple, expected), key=repr)
        heap_reads = [statement.lower() for statement in statements if "from spend_events" in statement.lower()]
        assert heap_reads
        assert all("day" in statement.partition(" where ")[2] for statement in heap_reads), heap_reads
        corrupt_day = writer._conn.execute("SELECT MIN(day) FROM spend_events WHERE day<?", (boundary,)).fetchone()[0]
        writer._conn.execute(f"UPDATE {ledger_receipt_est_rollup.RECEIPT_EST_ROLLUP_TABLE} "
                             "SET est_nano=est_nano+1 WHERE day=?", (corrupt_day,))
        writer._conn.commit()
        audit_day, mismatch = ledger_daily_rollup._next_rollup_audit_day(
            context, writer.db_path, None, boundary, DAILY_GUARD_HOT_READ_BOUND_SECONDS)
        assert audit_day == corrupt_day and mismatch
        daily_guard_complete_fingerprint_audit(writer, force=True)
        assert writer._conn.execute(f"SELECT 1 FROM {ledger_receipt_est_rollup.RECEIPT_EST_DIRTY_TABLE} WHERE day=?",
                                    (corrupt_day,)).fetchone()
        while not ledger_receipt_est_rollup.maintain_receipt_est_rollup(
                context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS, RECEIPT_ROLLUP_TICK_DAYS):
            pass
        assert sorted(ledger_receipt_est_rollup.read_receipt_est_rollup(
            writer, start, end, boundary, lambda _: None), key=repr) == sorted(map(tuple, expected), key=repr)


def check_daily_rollup_audit_skips_unbuilt_projections():
    """Unbuilt caches are not corruption, but covered receipt days are audited."""
    from spendguard.store.money_ledger import ledger_daily_rollup, ledger_receipt_est_rollup

    with daily_guard_fixture(RECEIPT_ROLLUP_TEST_ROWS) as (writer, _):
        daily_guard_verified_cache(writer, None)
        context = ledger_daily_rollup._ROLLUP_AUDIT_CONTEXTS[str(pathlib.Path(writer.db_path).resolve())]
        boundary = ledger_daily_rollup.reporting_rollup_open_day(config.spend_daily_rollup_reporting_timezone())
        ledger_receipt_est_rollup._initialize_receipt_est_rollup(writer._conn, writer._daily_rollup_money_columns)
        writer._conn.execute(f"UPDATE {ledger_daily_rollup.ROLLUP_STATE_TABLE} SET open_day=NULL")
        writer._conn.commit()
        audit = lambda: ledger_daily_rollup._next_rollup_audit_day(
            context, writer.db_path, None, boundary, DAILY_GUARD_HOT_READ_BOUND_SECONDS)
        day, mismatch = audit()
        assert day and not mismatch
        assert not ledger_receipt_est_rollup.maintain_receipt_est_rollup(
            context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS, 1)
        writer._conn.execute(f"UPDATE {ledger_receipt_est_rollup.RECEIPT_ACTIVITY_ROLLUP_TABLE} "
                             "SET call_count=call_count+1 WHERE day=?", (day,))
        writer._conn.commit()
        assert audit() == (day, True)


def check_daily_rollup_projection_progress_with_repeated_dirty_days():
    """A busy dirty stream cannot prevent the shared projection sweep advancing."""
    from spendguard.store.money_ledger import ledger_daily_rollup, ledger_receipt_est_rollup

    with daily_guard_fixture(RECEIPT_ROLLUP_TEST_ROWS) as (writer, _):
        daily_guard_verified_cache(writer, None)
        context = ledger_daily_rollup._ROLLUP_AUDIT_CONTEXTS[str(pathlib.Path(writer.db_path).resolve())]
        boundary = ledger_daily_rollup.reporting_rollup_open_day(config.spend_daily_rollup_reporting_timezone())
        maintain = lambda: ledger_receipt_est_rollup.maintain_receipt_est_rollup(
            context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS, 1)
        assert not maintain()
        state_table = ledger_receipt_est_rollup.RECEIPT_EST_STATE_TABLE
        dirty_table = ledger_receipt_est_rollup.RECEIPT_EST_DIRTY_TABLE
        first = writer._conn.execute(f"SELECT cursor FROM {state_table}").fetchone()[0]
        writer._conn.execute(f"INSERT OR IGNORE INTO {dirty_table} VALUES (?)", (first,))
        writer._conn.commit()
        assert not maintain()
        assert writer._conn.execute(f"SELECT 1 FROM {dirty_table} WHERE day=?", (first,)).fetchone() is None
        writer._conn.execute(f"INSERT OR IGNORE INTO {dirty_table} VALUES (?)", (first,))
        writer._conn.commit()
        assert not maintain()
        assert writer._conn.execute(f"SELECT cursor FROM {state_table}").fetchone()[0] > first


def check_daily_rollup_receipt_activity_migration_and_null_days():
    """Old state, partial backfill, null days, and repaired projections retain the old cells."""
    from spendguard.store.money_ledger import ledger_daily_rollup, ledger_receipt_est_rollup

    with daily_guard_fixture(RECEIPT_ROLLUP_TEST_ROWS) as (writer, days):
        writer._conn.execute("UPDATE spend_events SET day=NULL,intent=?,project_primary=? WHERE id=?",
                             ("null-day-intent", "null-day-project", "0"))
        writer._conn.execute("UPDATE spend_events SET day='' WHERE id=?", ("1",))
        writer._conn.execute("UPDATE spend_events SET intent=?,project_primary=? WHERE id!=?",
                             ("normal-intent", "normal-project", "0"))
        writer._conn.commit()
        daily_guard_verified_cache(writer, None)
        context = ledger_daily_rollup._ROLLUP_AUDIT_CONTEXTS[str(pathlib.Path(writer.db_path).resolve())]
        boundary = ledger_daily_rollup.reporting_rollup_open_day(config.spend_daily_rollup_reporting_timezone())
        expected_projects = sorted(row[0] for row in writer._conn.execute(
            "SELECT DISTINCT project_primary FROM spend_events WHERE is_meta=0 AND reconciled=0") if row[0])
        expected_intents = {}
        for day, intent, batch, realtime, count in writer._conn.execute(
                "SELECT day,intent,SUM(batch_usd_nano),SUM(realtime_usd_nano),COUNT(*) "
                f"FROM spend_events WHERE {writer._COUNTABLE} GROUP BY day,intent"):
            expected_intents.setdefault(day, {})[intent or "(unlabelled)"] = {
                "cost": float(Decimal((batch or 0) + (realtime or 0)) / ledger.NANO_USD_PER_USD), "calls": count}
        expected = (expected_projects, expected_intents)
        maintain = lambda: ledger_receipt_est_rollup.maintain_receipt_est_rollup(
            context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS, RECEIPT_ROLLUP_TICK_DAYS)
        while not maintain():
            pass
        writer._conn.execute(f"DROP TABLE {ledger_receipt_est_rollup.RECEIPT_ACTIVITY_ROLLUP_TABLE}")
        writer._conn.commit()
        read = lambda: ledger_receipt_est_rollup.read_receipt_activity_rollup(writer, boundary, lambda _: None)
        assert read() == expected
        while not maintain():
            assert read() == expected
        assert read() == expected
        writer._conn.execute("UPDATE spend_events SET day=day WHERE day='' ")
        writer._conn.commit()
        while not maintain():
            pass
        assert read() == expected
        day = days[-1]
        writer._conn.execute(f"UPDATE {ledger_receipt_est_rollup.RECEIPT_ACTIVITY_ROLLUP_TABLE} "
                             "SET call_count=call_count+1 WHERE day=?", (day,))
        writer._conn.commit()
        assert ledger_receipt_est_rollup.receipt_est_rollup_day_mismatch(
            writer._conn, day, writer._daily_rollup_money_columns, writer._COUNTABLE)
        daily_guard_complete_fingerprint_audit(writer, force=True)
        while not maintain():
            pass
        assert read() == expected


def check_daily_rollup_publication_precedes_projection_maintenance():
    """Hold the audit scheduler so only ordered publication can precede maintenance."""
    from spendguard.store.money_ledger import ledger_daily_rollup, ledger_receipt_est_rollup
    with patch.object(ledger_daily_rollup, "schedule_rollup_fingerprint_audit"):
        with daily_guard_fixture() as (writer, days):
            assert budget.spent_all_time() == daily_guard_expected(writer)[0]
            assert writer._conn.execute(
                f"SELECT 1 FROM {DAILY_GUARD_FINGERPRINT_TABLE} WHERE day=?", (days[-1],)).fetchone()
            context = ledger_daily_rollup._ROLLUP_AUDIT_CONTEXTS[str(pathlib.Path(writer.db_path).resolve())]
            boundary = ledger_daily_rollup.reporting_rollup_open_day(config.spend_daily_rollup_reporting_timezone())
            ledger_receipt_est_rollup.maintain_receipt_est_rollup(
                context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS, 1)


def check_daily_rollup_publication_precedes_dirty_day_probe():
    """A later mutation must dirty the frontier established by the completed read."""
    from spendguard.store.money_ledger import ledger_daily_rollup
    with patch.object(ledger_daily_rollup, "schedule_rollup_fingerprint_audit"):
        with daily_guard_fixture() as (writer, days):
            assert budget.spent_all_time() == daily_guard_expected(writer)[0]
            writer.record_event({"source": DAILY_GUARD_RACE_SOURCE, "day": days[-1],
                                 "realtime_usd": DAILY_GUARD_MUTATION_AMOUNT})
            assert writer._conn.execute(
                f"SELECT 1 FROM {DAILY_GUARD_DIRTY_TABLE} WHERE day=?", (days[-1],)).fetchone()


def check_daily_rollup_project_backfill_and_correction():
    """Each project/day is exact after resumable, invalidation-aware maintenance."""
    from spendguard.store.money_ledger import ledger_daily_rollup, ledger_project_spend_rollup
    with daily_guard_fixture(RECEIPT_ROLLUP_TEST_ROWS) as (writer, days):
        writer._conn.execute("UPDATE spend_events SET project_primary='project-' || (CAST(id AS INTEGER) % 3)")
        writer._conn.commit()
        daily_guard_verified_cache(writer, None)
        context = ledger_daily_rollup._ROLLUP_AUDIT_CONTEXTS[str(pathlib.Path(writer.db_path).resolve())]
        boundary = ledger_daily_rollup.reporting_rollup_open_day(config.spend_daily_rollup_reporting_timezone())
        maintain = lambda: ledger_project_spend_rollup.maintain_project_spend_rollup(
            context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS, 1)
        assert not maintain()
        cursor = writer._conn.execute(
            f"SELECT cursor FROM {ledger_project_spend_rollup.PROJECT_SPEND_STATE_TABLE}").fetchone()[0]
        assert cursor is not None
        ticks = 1
        while not maintain():
            ticks += 1
        assert ticks >= DAILY_GUARD_CLOSED_DAYS
        money = writer._daily_rollup_money_columns['realtime_usd']
        for day in days[1:]:
            for project in ('project-0', 'project-1', 'project-2'):
                expected = writer._conn.execute(
                    f"SELECT dec_sum({writer._daily_rollup_nano_expression('realtime_usd')}) "
                    "FROM spend_events WHERE day=? AND project_primary=?", (day, project)).fetchone()[0]
                actual = writer._conn.execute(
                    f"SELECT dec_sum({money}) FROM {ledger_project_spend_rollup.PROJECT_SPEND_ROLLUP_TABLE} "
                    "WHERE day=? AND project_primary=?", (day, project)).fetchone()[0]
                assert int(actual or 0) == int(expected or 0)
        before = ledger_daily_rollup.read_closed_day_change_counter(writer._conn)
        writer._conn.execute("UPDATE spend_events SET realtime_usd_nano=7 WHERE day=?", (days[-1],))
        writer._conn.commit()
        while not maintain():
            pass
        assert ledger_daily_rollup.read_closed_day_change_counter(writer._conn) > before
        actual = writer._conn.execute(
            f"SELECT dec_sum({money}) FROM {ledger_project_spend_rollup.PROJECT_SPEND_ROLLUP_TABLE} WHERE day=?",
            (days[-1],)).fetchone()[0]
        expected = writer._conn.execute("SELECT dec_sum(realtime_usd_nano) FROM spend_events WHERE day=?",
                                        (days[-1],)).fetchone()[0]
        assert int(actual or 0) == int(expected or 0)
        writer._conn.execute(f"DROP TABLE {ledger_project_spend_rollup.PROJECT_SPEND_ROLLUP_TABLE}")
        writer._conn.commit()
        try:
            ledger_project_spend_rollup.require_project_spend_coverage(writer._conn, boundary, since=days[-1])
        except ledger_project_spend_rollup.ReceiptRollupNotReady as error:
            assert days[-1] in str(error)
        else:
            raise AssertionError("pruned project rollup did not defer")
        assert not maintain()
        while not maintain():
            pass
        actual = writer._conn.execute(
            f"SELECT dec_sum({money}) FROM {ledger_project_spend_rollup.PROJECT_SPEND_ROLLUP_TABLE} WHERE day=?",
            (days[-1],)).fetchone()[0]
        assert int(actual or 0) == int(expected or 0)


def check_daily_rollup_project_receipt_reads_closed_projection():
    """Project cells defer until covered and combine each day without a closed heap query."""
    from spendguard.store.money_ledger import ledger_daily_rollup, ledger_project_spend_rollup, ledger_receipt_est_rollup
    with daily_guard_fixture(RECEIPT_ROLLUP_TEST_ROWS) as (writer, days):
        writer._conn.execute("UPDATE spend_events SET project_primary='project-' || (CAST(id AS INTEGER) % 3)")
        writer._conn.commit()
        daily_guard_verified_cache(writer, None)
        context = ledger_daily_rollup._ROLLUP_AUDIT_CONTEXTS[str(pathlib.Path(writer.db_path).resolve())]
        boundary = ledger_daily_rollup.reporting_rollup_open_day(config.spend_daily_rollup_reporting_timezone())
        with ledger_receipt_est_rollup.require_ready_receipt_rollups():
            try:
                writer._cat_dec(('realtime_usd',), writer._COUNTABLE, since=days[-1],
                                where={'project_primary': 'project-0'})
            except ledger_receipt_est_rollup.ReceiptRollupNotReady as error:
                assert days[-1] in str(error)
            else:
                raise AssertionError("unbuilt project rollup did not defer")
        maintain = lambda: ledger_project_spend_rollup.maintain_project_spend_rollup(
            context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS, 1)
        while not maintain():
            pass
        visited_days = []

        def observe_project_spend_event(day, amount):
            visited_days.append(day)
            return amount

        writer._conn.create_function("observe_project_spend_event", 2, observe_project_spend_event)
        columns = [row[1] for row in writer._conn.execute("PRAGMA main.table_info(spend_events)")]
        observed_columns = [
            'observe_project_spend_event(day, realtime_usd_nano) AS realtime_usd_nano'
            if column == 'realtime_usd_nano' else '"' + column.replace('"', '""') + '"'
            for column in columns
        ]
        writer._conn.execute("CREATE TEMP VIEW spend_events AS SELECT " + ','.join(observed_columns) +
                             " FROM main.spend_events")
        for day in days:
            for project in ('project-0', 'project-1', 'project-2'):
                visited_days.clear()
                expected = writer._cat_dec(('realtime_usd',), writer._COUNTABLE, since=day, until=day,
                                            where={'project_primary': project})
                expected_visits = tuple(visited_days)
                visited_days.clear()
                queries = []
                writer._conn.set_trace_callback(queries.append)
                try:
                    with ledger_receipt_est_rollup.require_ready_receipt_rollups():
                        actual = writer._cat_dec(('realtime_usd',), writer._COUNTABLE, since=day, until=day,
                                                 where={'project_primary': project})
                finally:
                    writer._conn.set_trace_callback(None)
                assert Decimal(actual) == Decimal(expected)
                assert not [visited for visited in visited_days if visited < boundary], visited_days
                if day < boundary and Decimal(expected):
                    assert expected_visits, (day, project)
                heap = [query.lower() for query in queries if 'from spend_events' in query.lower()]
                assert all('day >=' in query for query in heap), heap


def check_daily_rollup_project_cells_match_full_ledger_at_scale():
    """Every closed project/day cell matches an independent full-ledger read."""
    from spendguard.store.money_ledger import ledger_daily_rollup, ledger_project_spend_rollup
    from spendguard.store.money_ledger.ledger_receipt_est_rollup import require_ready_receipt_rollups

    row_count = 5000
    project_count = 7
    with daily_guard_fixture(row_count) as (writer, days):
        writer._conn.execute("UPDATE spend_events SET project_primary='project-' || (CAST(id AS INTEGER) % ?)",
                             (project_count,))
        writer._conn.commit()
        daily_guard_verified_cache(writer, None)
        context = ledger_daily_rollup._ROLLUP_AUDIT_CONTEXTS[str(pathlib.Path(writer.db_path).resolve())]
        boundary = ledger_daily_rollup.reporting_rollup_open_day(config.spend_daily_rollup_reporting_timezone())
        while not ledger_project_spend_rollup.maintain_project_spend_rollup(
                context, boundary, time.monotonic() + DAILY_GUARD_HOT_READ_BOUND_SECONDS, 1):
            pass
        for day in days:
            if day >= boundary:
                continue
            for index in range(project_count):
                project = f"project-{index}"
                categories = (
                    (ledger.LLM_USD_COLS, writer._COUNTABLE, {}),
                    (("external_usd",), writer._LIVE_FILTER + " AND " + writer._NOT_UNPRICED, {"is_meta": 0}),
                    (ledger.LLM_USD_COLS, "COALESCE(is_meta,0)=1 AND " + writer._NOT_VOID, {}),
                )
                for columns, category_filter, scope in categories:
                    options = dict(since=day, until=day, where={"project_primary": project, **scope})
                    direct = Decimal(writer._cat_dec(columns, category_filter, **options))
                    with require_ready_receipt_rollups():
                        projected = Decimal(writer._cat_dec(columns, category_filter, **options))
                    assert projected == direct, (day, project, columns, projected, direct)


def run_daily_rollup_guards():
    spendguard.require()
    failures = []
    test_daily_rollup_fake_clock_ignores_real_clock_boundary()
    for name, operation in tuple(globals().items()):
        if name.startswith("check_daily_rollup_"):
            try:
                operation()
                print(f"[OK] {name}")
            except Exception:
                failures.append(name)
                print(f"[FAIL] {name}")
                traceback.print_exc()
    return bool(failures)


if __name__ == "__main__":
    sys.exit(run_daily_rollup_guards())
