"""Regression coverage for writer admission during rollup maintenance."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)
import pathlib
from contextlib import contextmanager
import tempfile
import threading
import time
from unittest.mock import patch

from spendguard import config, ledger, ledger_writer
from spendguard.store.money_ledger import ledger_daily_rollup as daily
from spendguard.store.money_ledger import ledger_push_rollup as push

LEASE_TEST_WAIT = 10
LEASE_TEST_OBSERVATION = 0.2
LEASE_TEST_BUDGET = 30
LEASE_TEST_DAY = "2000-01-01"
LEASE_TEST_BOUNDARY = "2000-01-02"
LEASE_TEST_DATABASE = "maintenance.sqlite"


def lease_test_fixture(directory):
    path = pathlib.Path(directory) / LEASE_TEST_DATABASE
    current = ledger.SpendLedger(path, owned_connection=config.open_ledger_connection(path))
    current._conn.execute("CREATE TABLE lease_test_values (value TEXT)")
    current._conn.commit()
    return current


def lease_test_upgrade(path, observed, finished, results):
    def perform_upgrade():
        connection = ledger_writer.current_ledger_writer_connection(path)
        connection.execute("BEGIN")
        connection.execute("SELECT * FROM lease_test_values").fetchall()
        connection.execute("INSERT INTO lease_test_values VALUES ('writer')")
        connection.commit()
        return "writer committed"
    try:
        results.append(ledger_writer.run_ledger_write(perform_upgrade, path))
    except Exception as failure:
        results.append(failure)
    finally:
        finished.set()
        observed.set()


def lease_test_compete(path, entered, release, maintenance, maintenance_results):
    # Create the owner before the race so its admission lock can be observed.
    ledger_writer.run_ledger_write(lambda: None, path)
    owner = ledger_writer._ledger_writer_registry[str(pathlib.Path(path).resolve())]
    original_lock = ledger_writer.deadline_ledger_writer_lock
    observed, finished = threading.Event(), threading.Event()
    writer_results = []
    writer = threading.Thread(target=lease_test_upgrade, args=(path, observed, finished, writer_results), daemon=True)

    @contextmanager
    def observe_lease_test_admission(lock, *args, **kwargs):
        if threading.current_thread() is writer and lock is owner.admission:
            if lock.acquire(blocking=False):
                lock.release()
            else:
                observed.set()
        with original_lock(lock, *args, **kwargs):
            yield

    worker = threading.Thread(target=maintenance, daemon=True)
    with patch.object(ledger_writer, "deadline_ledger_writer_lock", observe_lease_test_admission):
        worker.start()
        try:
            assert entered.wait(LEASE_TEST_WAIT), "maintenance did not enter transaction"
            writer.start()
            # The writer either completes (old bypass) or reaches occupied admission.
            assert observed.wait(LEASE_TEST_WAIT), "writer neither completed nor reached admission"
        finally:
            release.set()
            worker.join(LEASE_TEST_WAIT)
            if writer.ident is not None:
                writer.join(LEASE_TEST_WAIT)
    assert not worker.is_alive() and not writer.is_alive(), "threads failed to finish"
    assert writer_results == ["writer committed"], repr(writer_results)
    assert maintenance_results == [True], repr(maintenance_results)


def test_projection_transaction_uses_writer_lease():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        current = lease_test_fixture(directory)
        entered, release = threading.Event(), threading.Event()
        results = []
        def initialize(connection, money):
            connection.execute("INSERT INTO lease_test_values VALUES ('maintenance')")
            entered.set()
            assert release.wait(LEASE_TEST_WAIT)
        def maintain():
            try:
                results.append(push.maintain_daily_projection(
                    current, LEASE_TEST_BOUNDARY, time.monotonic() + LEASE_TEST_BUDGET,
                    0, initialize, None, "unused_state", "unused_dirty") is False)
            except Exception as failure:
                results.append(failure)
        lease_test_compete(current.db_path, entered, release, maintain, results)
        assert current._conn.execute("SELECT COUNT(*) FROM lease_test_values").fetchone()[0] == 2


def test_audit_cursor_transaction_uses_writer_lease():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        current = lease_test_fixture(directory)
        key = str(pathlib.Path(current.db_path).resolve())
        daily._ROLLUP_AUDIT_CONTEXTS[key] = current
        entered, release = threading.Event(), threading.Event()
        results = []
        original = daily._persist_rollup_audit_progress
        def block_cursor_write(state, *args):
            def trace(statement):
                if statement.startswith("UPDATE " + daily.ROLLUP_AUDIT_CURSOR_TABLE):
                    entered.set()
                    if not release.wait(LEASE_TEST_WAIT):
                        raise AssertionError("cursor release timed out")
            state.set_trace_callback(trace)
            try:
                return original(state, *args)
            finally:
                state.set_trace_callback(None)
        days = iter(((LEASE_TEST_DAY, False), (None, False)))
        def maintain():
            try:
                with patch.object(daily, "_next_rollup_audit_day", side_effect=lambda *args: next(days)), patch.object(daily, "_persist_rollup_audit_progress", block_cursor_write), patch.object(daily, "ROLLUP_AUDIT_TICK_SECONDS", LEASE_TEST_BUDGET):
                    results.append(daily.rollup_fingerprint_audit(current, force=True))
            except Exception as failure:
                results.append(failure)
        try:
            lease_test_compete(current.db_path, entered, release, maintain, results)
            assert current._conn.execute(f"SELECT status FROM {daily.ROLLUP_AUDIT_CURSOR_TABLE}").fetchone()[0] == "complete"
        finally:
            daily._ROLLUP_AUDIT_CONTEXTS.pop(key, None)
            daily._ROLLUP_AUDIT_PENDING.discard(key)


def test_memo_publication_skips_busy_writer():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        current = lease_test_fixture(directory)
        current._budget_projection_generation_observer = lambda: 1
        entered, release, published = threading.Event(), threading.Event(), threading.Event()
        failures = []
        def hold():
            def callback():
                entered.set()
                assert release.wait(LEASE_TEST_WAIT)
            try:
                ledger_writer.run_ledger_write(callback, current.db_path)
            except Exception as failure:
                failures.append(failure)
        holder = threading.Thread(target=hold, daemon=True)
        def publish():
            try:
                daily._publish_spend_daily_memo(current, 1, [], completed_boundary=(LEASE_TEST_BOUNDARY, "UTC"))
            except Exception as failure:
                failures.append(failure)
            finally:
                published.set()
        holder.start()
        publisher = threading.Thread(target=publish, daemon=True)
        try:
            assert entered.wait(LEASE_TEST_WAIT)
            publisher.start()
            assert published.wait(LEASE_TEST_OBSERVATION), "publication waited for writer"
            assert current._conn.execute(f"SELECT open_day FROM {daily.ROLLUP_STATE_TABLE}").fetchone()[0] is None
        finally:
            release.set()
            holder.join(LEASE_TEST_WAIT)
            if publisher.ident is not None:
                publisher.join(LEASE_TEST_WAIT)
        assert not failures, repr(failures)
        daily._publish_spend_daily_memo(current, 1, [], completed_boundary=(LEASE_TEST_BOUNDARY, "UTC"))
        assert current._conn.execute(f"SELECT open_day FROM {daily.ROLLUP_STATE_TABLE}").fetchone()[0] == LEASE_TEST_BOUNDARY


def test_nonblocking_lease_skips_timed_out_inflight_writer():
    from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline

    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        current = lease_test_fixture(directory)
        entered, release = threading.Event(), threading.Event()
        failures = []

        def hold_inflight_write():
            def callback():
                entered.set()
                assert release.wait(LEASE_TEST_WAIT)
            try:
                ledger_writer.run_ledger_write(
                    callback, current.db_path,
                    deadline_at=time.monotonic() + LEASE_TEST_OBSERVATION,
                )
            except Exception as failure:
                failures.append(failure)

        holder = threading.Thread(target=hold_inflight_write, daemon=True)
        holder.start()
        try:
            assert entered.wait(LEASE_TEST_WAIT)
            holder.join(LEASE_TEST_WAIT)
            assert not holder.is_alive(), "writer caller did not time out"
            assert len(failures) == 1 and isinstance(failures[0], LedgerQueryDeadline), repr(failures)
            with ledger_writer.exclusive_ledger_writer_connection(current.db_path, blocking=False) as connection:
                assert connection is None
        finally:
            release.set()
            owner = ledger_writer._ledger_writer_registry[str(pathlib.Path(current.db_path).resolve())]
            owner.jobs.join()


if __name__ == "__main__":
    for case in (test_projection_transaction_uses_writer_lease,
                 test_audit_cursor_transaction_uses_writer_lease,
                 test_memo_publication_skips_busy_writer,
                 test_nonblocking_lease_skips_timed_out_inflight_writer):
        case()
        print(f"PASS {case.__name__}", flush=True)
