"""Offline script guards for process admission, per-open schema repair and isolation."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ledger-connection-bounds-")
import concurrent.futures
import gc
import os
import psutil
import resource
import runpy
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp())

from spendguard import config
from spendguard.store.configuration import ledger_connection, ledger_thread_pool_reaper
from spendguard.ledger import SpendLedger
from spendguard import lane_economics, lane_queue
from spendguard.ledger_writer import close_ledger_writers
from spendguard.store.call_corpus import callio
from spendguard.store.money_ledger import ledger_daily_rollup

BOUNDS_FD_SOFT_LIMIT = 256
BOUNDS_FD_LARGER_LIMIT = BOUNDS_FD_SOFT_LIMIT * 2
BOUNDS_FD_MINIMUM_LIMIT = ledger_connection.LEDGER_HOST_FD_RESERVE + 1
BOUNDS_SINGLE_SLOT_CEILING = 1
BOUNDS_MEMORY_DATABASE = ":memory:"
BOUNDS_FORK_POOL_KEY = "bounds-fork-parent"
BOUNDS_TEST_CEILING = 3
BOUNDS_WRITER_OWNERS = 1
BOUNDS_FORK_CEILING = BOUNDS_SINGLE_SLOT_CEILING + BOUNDS_WRITER_OWNERS
BOUNDS_TEST_WORKERS = 4
BOUNDS_COHORT_WAIT_S = config.LEDGER_WRITE_TIMEOUT_S
BOUNDS_TEST_SCHEMA = "CREATE TABLE IF NOT EXISTS bounds_probe(value INTEGER)"
BOUNDS_AUDIT_INTERLEAVING_WAIT_S = 0.5
BOUNDS_SHORT_BUSY_TIMEOUT_MS = 20
BOUNDS_EXTERNAL_RELEASE_DELAY_S = 0.2
BOUNDS_CONTENDED_DEADLINE_S = BOUNDS_EXTERNAL_RELEASE_DELAY_S


def check_ledger_bounds(label, condition, failures):
    print(f"[{'OK' if condition else 'FAIL'}] {label}")
    if not condition:
        failures.append(label)


def check_live_soft_limit_after_import(failures):
    original_soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < BOUNDS_FD_LARGER_LIMIT:
        raise RuntimeError("hard descriptor limit cannot support live-limit test")
    try:
        with patch.object(ledger_connection, "_cfg_get", side_effect=lambda section, key, default: default):
            resource.setrlimit(resource.RLIMIT_NOFILE, (BOUNDS_FD_SOFT_LIMIT, hard))
            lower = ledger_connection.ledger_connection_limit()
            resource.setrlimit(resource.RLIMIT_NOFILE, (BOUNDS_FD_LARGER_LIMIT, hard))
            higher = ledger_connection.ledger_connection_limit()
        check_ledger_bounds("live soft limit raised after import changes cap", higher > lower, failures)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (original_soft, hard))


def ensure_bounds_probe(connection):
    connection.execute(BOUNDS_TEST_SCHEMA)


def reject_bounds_schema(connection):
    raise RuntimeError("schema initialization failed")


def open_bounds_worker(path):
    try:
        return config.pooled_ledger_conn("bounds-worker", ensure_bounds_probe, path)
    except config.LedgerConnectionLimitError:
        return None


def run_ledger_bounds_checks(failures):
    with patch.object(resource, "getrlimit", return_value=(BOUNDS_FD_SOFT_LIMIT, BOUNDS_FD_LARGER_LIMIT)),             patch.object(ledger_connection, "_cfg_get", side_effect=lambda section, key, default: default):
        small_limit = config.ledger_connection_limit()
    with patch.object(resource, "getrlimit", return_value=(BOUNDS_FD_LARGER_LIMIT, BOUNDS_FD_LARGER_LIMIT)),             patch.object(ledger_connection, "_cfg_get", side_effect=lambda section, key, default: default):
        large_limit = config.ledger_connection_limit()
    check_ledger_bounds("default ceiling reserves descriptors and scales with soft limit",
                        0 < small_limit < BOUNDS_FD_SOFT_LIMIT // 2 and large_limit > small_limit, failures)
    with patch.object(resource, "getrlimit", return_value=(BOUNDS_FD_SOFT_LIMIT, BOUNDS_FD_LARGER_LIMIT)),             patch.object(ledger_connection, "_cfg_get", return_value=BOUNDS_FD_LARGER_LIMIT):
        check_ledger_bounds("configured ceiling cannot reach soft limit",
                            config.ledger_connection_limit() < BOUNDS_FD_SOFT_LIMIT, failures)
    with patch.object(resource, "getrlimit", return_value=(BOUNDS_FD_MINIMUM_LIMIT, BOUNDS_FD_LARGER_LIMIT)),             patch.object(ledger_connection, "_cfg_get", side_effect=lambda section, key, default: default):
        check_ledger_bounds("minimum usable soft limit reserves a descriptor",
                            config.ledger_connection_limit() == BOUNDS_SINGLE_SLOT_CEILING, failures)
    with patch.object(resource, "getrlimit", return_value=(resource.RLIM_INFINITY, resource.RLIM_INFINITY)),             patch.object(ledger_connection, "_cfg_get", side_effect=lambda section, key, default: default):
        check_ledger_bounds("unlimited soft limit uses finite fallback",
                            config.ledger_connection_limit() == ledger_connection.LEDGER_MAX_CONNECTIONS_DEFAULT, failures)
    with patch.object(resource, "getrlimit", return_value=(BOUNDS_SINGLE_SLOT_CEILING, BOUNDS_FD_LARGER_LIMIT)):
        try:
            config.ledger_connection_limit()
        except config.LedgerConnectionLimitError:
            check_ledger_bounds("unusable soft limit fails closed", True, failures)
        else:
            check_ledger_bounds("unusable soft limit fails closed", False, failures)
    # Deterministically emulate allocator address reuse in an isolated config
    # namespace. Both old and replacement handles report the same identity;
    # finalizing the closed old handle must not release the replacement's slot.
    recycled_identity = object()
    recycled_config = runpy.run_path(ledger_connection.__file__, init_globals={
        "id": lambda connection: recycled_identity,
    })
    recycled_open = recycled_config["open_ledger_connection"]
    with patch.dict(recycled_open.__globals__, ledger_connection_limit=lambda: BOUNDS_SINGLE_SLOT_CEILING):
        stale_handle = recycled_open(BOUNDS_MEMORY_DATABASE, tune=False)
        stale_handle.close()
        current_handle = recycled_open(BOUNDS_MEMORY_DATABASE, tune=False)
        stale_handle.__del__()
        check_ledger_bounds("recycled identity retains live replacement count",
                            recycled_config["ledger_connection_count"]() == BOUNDS_SINGLE_SLOT_CEILING, failures)
        try:
            overflow_handle = recycled_open(BOUNDS_MEMORY_DATABASE, tune=False)
        except recycled_config["LedgerConnectionLimitError"]:
            check_ledger_bounds("recycled identity cannot bypass ceiling", True, failures)
        else:
            overflow_handle.close()
            check_ledger_bounds("recycled identity cannot bypass ceiling", False, failures)
        current_handle.close()

    with tempfile.TemporaryDirectory() as bounds_dir:
        bounds_path = Path(bounds_dir) / "bounds.sqlite"
        baseline = config.ledger_connection_count()
        with patch.object(ledger_connection, "_cfg_get", return_value=BOUNDS_TEST_CEILING):
            check_ledger_bounds("ceiling is read from ledger configuration",
                                config.ledger_connection_limit() == BOUNDS_TEST_CEILING, failures)
        with patch.object(ledger_connection, "_cfg_get", return_value=0):
            try:
                config.ledger_connection_limit()
            except ValueError:
                check_ledger_bounds("invalid ceiling fails closed", True, failures)
            else:
                check_ledger_bounds("invalid ceiling fails closed", False, failures)
        with patch.object(ledger_connection, "ledger_connection_limit", return_value=baseline + BOUNDS_WRITER_OWNERS + BOUNDS_TEST_CEILING):
            config.fresh_ledger_conn(ensure_bounds_probe, bounds_path).close()
            baseline = config.ledger_connection_count()
            connections = [config.fresh_ledger_conn(ensure_bounds_probe, bounds_path)
                           for _ in range(BOUNDS_TEST_CEILING)]
            check_ledger_bounds("live count includes fresh connections",
                                config.ledger_connection_count() == baseline + BOUNDS_TEST_CEILING, failures)
            for opener in (lambda: config.fresh_ledger_conn(ensure_bounds_probe, bounds_path),
                           lambda: config.pooled_ledger_conn("overflow", ensure_bounds_probe, bounds_path),
                           lane_economics._cum_tokens_by_executor):
                try:
                    unexpected = opener()
                except config.LedgerConnectionLimitError as exc:
                    check_ledger_bounds("ceiling raises with ceiling and live count",
                                        str(baseline + BOUNDS_TEST_CEILING) in str(exc), failures)
                else:
                    check_ledger_bounds("ceiling rejects all managed openers", False, failures)
                    getattr(unexpected, "_conn", unexpected).close()
            connections.pop().close()
            replacement = config.fresh_ledger_conn(ensure_bounds_probe, bounds_path)
            check_ledger_bounds("close releases a slot", config.ledger_connection_count() == baseline + BOUNDS_TEST_CEILING, failures)
            stale_connection = connections.pop()
            stale_connection.close()
            live_replacement = config.fresh_ledger_conn(ensure_bounds_probe, bounds_path)
            stale_connection.__del__()
            check_ledger_bounds("stale finalization preserves replacement slot",
                                config.ledger_connection_count() == baseline + BOUNDS_TEST_CEILING, failures)
            try:
                config.open_ledger_connection(bounds_path)
            except config.LedgerConnectionLimitError:
                check_ledger_bounds("stale finalization cannot bypass ceiling", True, failures)
            else:
                check_ledger_bounds("stale finalization cannot bypass ceiling", False, failures)
            live_replacement.close()
            replacement.close()
            replacement.close()
            for connection in connections:
                connection.close()
            close_ledger_writers()
            baseline -= BOUNDS_WRITER_OWNERS
        check_ledger_bounds("double close does not corrupt count", config.ledger_connection_count() == baseline, failures)
        try:
            config.fresh_ledger_conn(reject_bounds_schema, bounds_path)
        except RuntimeError:
            pass
        close_ledger_writers()
        check_ledger_bounds("failed setup releases admission", config.ledger_connection_count() == baseline, failures)

        # Hold worker results so thread teardown cannot hide admission/accounting bugs.
        start = threading.Barrier(BOUNDS_TEST_WORKERS)

        def contend_bounds_worker():
            try:
                start.wait(timeout=BOUNDS_COHORT_WAIT_S)
                return open_bounds_worker(bounds_path)
            except BaseException:
                start.abort()
                raise

        with patch.object(ledger_connection, "ledger_connection_limit", return_value=baseline + BOUNDS_TEST_CEILING + BOUNDS_WRITER_OWNERS):
            config.fresh_ledger_conn(ensure_bounds_probe, bounds_path).close()
            with concurrent.futures.ThreadPoolExecutor(max_workers=BOUNDS_TEST_WORKERS) as workers:
                worker_results = list(workers.map(lambda _: contend_bounds_worker(), range(BOUNDS_TEST_WORKERS)))
            admitted = [c for c in worker_results if c is not None]
            check_ledger_bounds("concurrent admission never overshoots ceiling", len(admitted) == BOUNDS_TEST_CEILING, failures)
            check_ledger_bounds("thread teardown does not exceed admission ceiling",
                                config.ledger_connection_count() <= baseline + len(admitted) + BOUNDS_WRITER_OWNERS, failures)
            for connection in admitted:
                connection.close()
            close_ledger_writers()

        traced = []
        original_connect = sqlite3.connect

        def trace_bounds_connection(*args, **kwargs):
            connection = original_connect(*args, **kwargs)
            connection.set_trace_callback(traced.append)
            return connection

        schema_path = Path(bounds_dir) / "schema.sqlite"
        with patch.object(sqlite3, "connect", side_effect=trace_bounds_connection):
            first = SpendLedger(schema_path)
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as worker:
                second = worker.submit(SpendLedger, schema_path).result()
            table_queries = [s for s in traced if s == "PRAGMA table_info(spend_events)"]
            check_ledger_bounds("SpendLedger table_info runs once per instance across threads", len(table_queries) == 2, failures)
            check_ledger_bounds("SpendLedger index_list runs once per instance across threads",
                                traced.count("PRAGMA index_list(spend_events)") == 2, failures)
            check_ledger_bounds("SpendLedger columns agree across ensured connections", set(first._cols) == set(second._cols), failures)
            close_ledger_writers()
            schema_path.unlink()
            recreated = SpendLedger(schema_path)
            check_ledger_bounds("recreated database is ensured again",
                                len([s for s in traced if s == "PRAGMA table_info(spend_events)"]) == 3, failures)
            close_ledger_writers()

        # A DROP keeps the file identity intact but invalidates every schema fact.
        queue_path = Path(bounds_dir) / "queue-repair.sqlite"
        queue_before = config.fresh_ledger_conn(lane_queue._ensure_queue_schema, queue_path)
        queue_columns = tuple(row[1] for row in queue_before.execute("PRAGMA table_info(lane_queue)"))
        queue_indexes = tuple(row[1] for row in queue_before.execute("PRAGMA index_list(lane_queue)"))
        queue_identity = (queue_path.stat().st_dev, queue_path.stat().st_ino)
        queue_before.execute("DROP TABLE lane_queue")
        queue_before.commit()
        queue_before.close()
        queue_after = config.fresh_ledger_conn(lane_queue._ensure_queue_schema, queue_path)
        check_ledger_bounds("same-file drop preserves file identity",
                            queue_identity == (queue_path.stat().st_dev, queue_path.stat().st_ino), failures)
        check_ledger_bounds("same-file drop restores base and all additive queue columns",
                            queue_columns == tuple(row[1] for row in queue_after.execute("PRAGMA table_info(lane_queue)")), failures)
        check_ledger_bounds("same-file drop restores all required queue indexes",
                            set(queue_indexes) == {row[1] for row in queue_after.execute("PRAGMA index_list(lane_queue)")}, failures)
        queue_after.execute("INSERT INTO lane_queue(intent, task, sla_class) VALUES (?, ?, ?)",
                            (ensure_bounds_probe.__name__, ensure_bounds_probe.__name__, ensure_bounds_probe.__name__))
        queue_after.commit()
        queue_after.close()
        queue_durable = config.fresh_ledger_conn(lane_queue._ensure_queue_schema, queue_path)
        check_ledger_bounds("same-file repaired queue write is durable on next open",
                            queue_durable.execute("SELECT COUNT(*) FROM lane_queue").fetchone()[0] == 1, failures)
        queue_durable.close()

        setup_calls = []

        def ensure_bounds_counted(connection):
            setup_calls.append(connection)
            ensure_bounds_probe(connection)

        outer = config.pooled_ledger_conn("bounds-outer", ensure_bounds_counted, bounds_path)
        inner = config.pooled_ledger_conn("bounds-inner", ensure_bounds_counted, bounds_path)
        check_ledger_bounds("cross-subsystem connections remain distinct", outer is not inner, failures)
        check_ledger_bounds("schema setup runs for each subsystem connection", len(setup_calls) == 2, failures)
        outer.execute("INSERT INTO bounds_probe VALUES (?)", (BOUNDS_TEST_CEILING,))
        with config.ledger_op("bounds-inner", ensure_bounds_counted, bounds_path):
            pass
        check_ledger_bounds("nested subsystem commit cannot commit outer transaction", outer.in_transaction, failures)
        outer.rollback()
        inner = config.pooled_ledger_conn("bounds-inner", ensure_bounds_counted, bounds_path)
        check_ledger_bounds("outer rollback remains effective", inner.execute("SELECT COUNT(*) FROM bounds_probe").fetchone()[0] == 0, failures)
        ceiling = config.ledger_connection_limit()
        check_ledger_bounds("cache budget fits process ceiling",
                            -outer.execute("PRAGMA cache_size").fetchone()[0] * ceiling <= config.LEDGER_CACHE_BUDGET_KIB, failures)
        check_ledger_bounds("mmap budget fits process ceiling",
                            outer.execute("PRAGMA mmap_size").fetchone()[0] * ceiling <= config.LEDGER_MMAP_BUDGET_BYTES, failures)
        config.reset_ledger_conn("bounds-outer")
        config.reset_ledger_conn("bounds-inner")
        close_ledger_writers()
        baseline = config.ledger_connection_count()
        transient = config.open_ledger_connection(bounds_path)
        del transient
        gc.collect()
        check_ledger_bounds("collection releases unreferenced connections", config.ledger_connection_count() == baseline, failures)
        inherited = config.open_ledger_connection(bounds_path, tune=False)
        with patch.object(ledger_connection, "ledger_connection_limit", return_value=ceiling + 1):
            try:
                resized = config.open_ledger_connection(bounds_path)
            except config.LedgerConnectionLimitError:
                check_ledger_bounds("live ceiling changes cannot overallocate memory", True, failures)
            else:
                resized.close()
                check_ledger_bounds("live ceiling changes cannot overallocate memory", False, failures)
        check_ledger_bounds("untuned readers share the cache budget",
                            -inherited.execute("PRAGMA cache_size").fetchone()[0] * ceiling <= config.LEDGER_CACHE_BUDGET_KIB, failures)
        inherited.close()
        with patch.object(ledger_connection, "ledger_connection_limit", return_value=BOUNDS_FORK_CEILING):
            inherited = config.pooled_ledger_conn(BOUNDS_FORK_POOL_KEY, ensure_bounds_probe, bounds_path)
            parent_generation = ledger_connection._LEDGER_ADMISSION
            ledger_connection._abandon_inherited_ledger_generation_in_fork_child()
            check_ledger_bounds("same-process hook preserves live accounting",
                                ledger_connection._LEDGER_ADMISSION is parent_generation
                                and config.ledger_connection_count() == BOUNDS_FORK_CEILING, failures)
            sys.stdout.flush()
            child_pid = os.fork()
            if child_pid:
                _, child_status = os.waitpid(child_pid, 0)
                check_ledger_bounds("real fork child admission checks pass", os.waitstatus_to_exitcode(child_status) == 0, failures)
                check_ledger_bounds("fork leaves parent generation and handle intact",
                                    ledger_connection._LEDGER_ADMISSION is parent_generation
                                    and config.ledger_connection_count() == BOUNDS_FORK_CEILING
                                    and inherited.execute("SELECT COUNT(*) FROM bounds_probe").fetchone()[0] == 0, failures)
                config.reset_ledger_conn(BOUNDS_FORK_POOL_KEY)
                return
            check_ledger_bounds("child records abandoned inherited count",
                                ledger_connection._LEDGER_ADMISSION.abandoned_inherited_count == BOUNDS_FORK_CEILING, failures)
            check_ledger_bounds("fork reset abandons inherited accounting", config.ledger_connection_count() == 0, failures)
            child_connections = [config.pooled_ledger_conn(BOUNDS_FORK_POOL_KEY, ensure_bounds_probe, bounds_path)]
            check_ledger_bounds("fork reset abandons inherited pooled handle",
                                child_connections[0] is not inherited, failures)
            inherited.__del__()
            inherited.close()
            check_ledger_bounds("inherited finalization cannot release child slots",
                                config.ledger_connection_count() == BOUNDS_FORK_CEILING, failures)
            try:
                config.open_ledger_connection(bounds_path)
            except config.LedgerConnectionLimitError:
                check_ledger_bounds("child ceiling blocks after stale finalization", True, failures)
            else:
                check_ledger_bounds("child ceiling blocks after stale finalization", False, failures)
            config.reset_ledger_conn(BOUNDS_FORK_POOL_KEY)
            sys.stdout.flush()
            os._exit(bool(failures))


def check_thread_exit_ledger_descriptors(failures):
    """Workers release pooled SQLite handles at thread exit even when references survive."""
    with tempfile.TemporaryDirectory() as directory:
        path = (Path(directory) / "thread-exit.sqlite").resolve()
        config.fresh_ledger_conn(ensure_bounds_probe, path).close()
        close_ledger_writers()
        def ledger_descriptors():
            return {entry.fd for entry in psutil.Process().open_files()
                    if entry.path in (str(path), str(path) + "-wal", str(path) + "-shm")}

        baseline = ledger_descriptors()
        retained = []
        def use_thread_pool():
            connection = config.pooled_ledger_conn("bounds-thread-exit", ensure_bounds_probe, path)
            connection.execute("INSERT INTO bounds_probe VALUES (?)", (BOUNDS_TEST_WORKERS,))
            connection.commit()
            connection.execute("SELECT COUNT(*) FROM bounds_probe").fetchone()
            retained.append(connection)

        workers = [threading.Thread(target=use_thread_pool) for _ in range(BOUNDS_TEST_WORKERS)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        with ledger_connection._LEDGER_READ_POOL_CONDITION:
            released = ledger_connection._LEDGER_READ_POOL_CONDITION.wait_for(
                lambda: len(retained) == BOUNDS_TEST_WORKERS and all(c._ledger_released for c in retained),
                timeout=BOUNDS_COHORT_WAIT_S)
        close_ledger_writers()
        check_ledger_bounds("thread exit releases retained pooled descriptors", released and ledger_descriptors() == baseline, failures)
        for connection in retained:
            connection.close()
        close_ledger_writers()


def check_ledger_reaper_live_owner_and_fork(failures):
    """The reaper preserves live workers and resets inherited state in a child."""
    with tempfile.TemporaryDirectory() as directory:
        path = (Path(directory) / "reaper-fork.sqlite").resolve()
        ready = threading.Event()
        finish = threading.Event()
        handles = []

        def hold_ledger_pool():
            handles.append(config.pooled_ledger_conn("bounds-live-owner", ensure_bounds_probe, path))
            ready.set()
            finish.wait(BOUNDS_COHORT_WAIT_S)

        worker = threading.Thread(target=hold_ledger_pool)
        worker.start()
        if not ready.wait(BOUNDS_COHORT_WAIT_S):
            finish.set()
            worker.join()
            check_ledger_bounds("live worker starts", False, failures)
            return
        finish.wait(ledger_thread_pool_reaper.LEDGER_THREAD_REAP_INTERVAL_S * BOUNDS_TEST_CEILING)
        check_ledger_bounds("reaper preserves live worker handle", not handles[0]._ledger_released, failures)
        child_pid = os.fork()
        if not child_pid:
            clean_child = not ledger_connection._LEDGER_THREAD_POOL_REAPER.pools and ledger_connection._LEDGER_THREAD_POOL_REAPER.thread is None
            os._exit(0 if clean_child else 1)
        _, child_status = os.waitpid(child_pid, 0)
        check_ledger_bounds("fork resets live reaper ownership", os.waitstatus_to_exitcode(child_status) == 0, failures)
        finish.set()
        worker.join()
        with ledger_connection._LEDGER_READ_POOL_CONDITION:
            released = ledger_connection._LEDGER_READ_POOL_CONDITION.wait_for(
                lambda: handles[0]._ledger_released, timeout=BOUNDS_COHORT_WAIT_S)
        check_ledger_bounds("reaper releases handle after worker exits", released, failures)
        with ledger_connection._LEDGER_READ_POOL_CONDITION:
            stopped = ledger_connection._LEDGER_READ_POOL_CONDITION.wait_for(
                lambda: ledger_connection._LEDGER_THREAD_POOL_REAPER.thread is None, timeout=BOUNDS_COHORT_WAIT_S)
        check_ledger_bounds("reaper stops when worker pools are empty", stopped, failures)
        close_ledger_writers()


def check_callio_schema_rollup_audit_admission(failures):
    """A rollup audit cannot commit into callio's schema-read snapshot."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "audit-schema.sqlite"
        ledger = SpendLedger(path, owned_connection=config.open_ledger_connection(path))
        audit_started = threading.Event()
        audit_finished = threading.Event()
        audit_errors = []
        audit_results = []
        early_commit = []
        def persist_competing_audit():
            try:
                audit_started.set()
                audit_results.append(ledger_daily_rollup.rollup_fingerprint_audit(ledger, force=True))
            except Exception as exc:
                audit_errors.append(exc)
            finally:
                audit_finished.set()

        worker = threading.Thread(target=persist_competing_audit)

        class CallioMetadataInterleaveCursor:
            def __init__(self, cursor):
                self.cursor = cursor

            def fetchone(self):
                row = self.cursor.fetchone()
                worker.start()
                if not audit_started.wait(BOUNDS_COHORT_WAIT_S):
                    raise AssertionError("audit did not start")
                early_commit.append(audit_finished.wait(BOUNDS_AUDIT_INTERLEAVING_WAIT_S))
                return row

        class CallioMetadataInterleaveConnection:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, sql, *args):
                cursor = self.connection.execute(sql, *args)
                if sql == "SELECT 1 FROM sqlite_master WHERE type='table' AND name='call_io'":
                    return CallioMetadataInterleaveCursor(cursor)
                return cursor

            def __getattr__(self, name):
                return getattr(self.connection, name)

        def create_callio_with_audit_interleave(connection):
            callio._ensure_callio_schema(CallioMetadataInterleaveConnection(connection))

        try:
            with sqlite3.connect(path) as schema_connection:
                ledger_connection.ensure_ledger_schema(schema_connection, create_callio_with_audit_interleave)
        except sqlite3.OperationalError as exc:
            audit_errors.append(exc)
        finally:
            if worker.ident is not None:
                worker.join(BOUNDS_COHORT_WAIT_S)
            close_ledger_writers()
            ledger._conn.close()
        if early_commit != [False] or audit_errors:
            print(f"audit/schema interleaving: early_completion={early_commit!r}, errors={audit_errors!r}")
        check_ledger_bounds("callio schema and rollup audit serialize through writer admission",
                            early_commit == [False] and audit_finished.is_set() and audit_results == [True]
                            and not audit_errors, failures)


def check_callio_schema_external_writer_snapshot(failures):
    """Reserve the writer before callio reads metadata, even against raw writers."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "schema-external.sqlite"
        with sqlite3.connect(path) as setup:
            setup.execute("PRAGMA journal_mode=WAL")
            setup.execute("CREATE TABLE competing_write(value INTEGER)")
        attempted = threading.Event()
        outcomes = []
        errors = []

        def external_write():
            try:
                with sqlite3.connect(path, timeout=0) as external:
                    external.execute("INSERT INTO competing_write VALUES (1)")
                    external.commit()
                outcomes.append("committed")
            except sqlite3.OperationalError as exc:
                outcomes.append(exc.sqlite_errorcode)
            finally:
                attempted.set()

        worker = threading.Thread(target=external_write)

        class InterleavedMetadataCursor:
            def __init__(self, cursor):
                self.cursor = cursor

            def fetchone(self):
                row = self.cursor.fetchone()
                worker.start()
                if not attempted.wait(BOUNDS_COHORT_WAIT_S):
                    raise AssertionError("external writer did not finish")
                return row

        class InterleavedMetadataConnection:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, sql, *args):
                cursor = self.connection.execute(sql, *args)
                if sql == "SELECT 1 FROM sqlite_master WHERE type='table' AND name='call_io'":
                    return InterleavedMetadataCursor(cursor)
                return cursor

            def __getattr__(self, name):
                return getattr(self.connection, name)

        def interleaved_schema(connection):
            callio._ensure_callio_schema(InterleavedMetadataConnection(connection))

        try:
            with sqlite3.connect(path) as connection:
                ledger_connection.ensure_ledger_schema(connection, interleaved_schema)
        except sqlite3.OperationalError as exc:
            errors.append(exc)
        finally:
            if worker.ident is not None:
                worker.join(BOUNDS_COHORT_WAIT_S)
            close_ledger_writers()
        check_ledger_bounds("schema reserves SQLite writer before metadata read",
                            outcomes == [sqlite3.SQLITE_BUSY] and not errors, failures)
        if errors:
            print(f"external writer/schema errors: {errors!r}; outcomes: {outcomes!r}")


def check_owned_writer_constructor_preserves_transaction(failures):
    """Schema setup keeps a transaction already held on the admitted owner."""
    from spendguard.store.money_ledger import ledger_writer

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "owned-schema.sqlite"
        with ledger_writer.exclusive_ledger_writer_connection(path) as connection:
            connection.execute("CREATE TABLE pending_write(value INTEGER)")
            connection.execute("INSERT INTO pending_write VALUES (1)")
            ledger = SpendLedger(path, owned_connection=connection)
            preserved = connection.in_transaction and connection.execute(
                "SELECT value FROM pending_write").fetchone()[0] == 1
            connection.rollback()
            rolled_back = connection.execute("SELECT count(*) FROM pending_write").fetchone()[0] == 0
            check_ledger_bounds("owner transaction survives ledger constructor", preserved and rolled_back, failures)
        close_ledger_writers()


def check_constructor_waits_for_external_writer(failures):
    """A current schema remains constructible across independent write contention."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "external-writer.sqlite"
        with patch.object(ledger_connection, "LEDGER_BUSY_TIMEOUT_MS", BOUNDS_SHORT_BUSY_TIMEOUT_MS):
            SpendLedger(path)
            external = sqlite3.connect(path)
            external.execute("BEGIN IMMEDIATE")
            started = threading.Event()
            results = []

            def construct_contended_ledger():
                started.set()
                try:
                    SpendLedger(path)
                    results.append("constructed")
                except Exception as error:
                    results.append(error)

            worker = threading.Thread(target=construct_contended_ledger)
            worker.start()
            try:
                if not started.wait(BOUNDS_COHORT_WAIT_S):
                    raise AssertionError("constructor did not start")
                worker.join(BOUNDS_EXTERNAL_RELEASE_DELAY_S)
            finally:
                external.rollback()
                external.close()
                worker.join(BOUNDS_COHORT_WAIT_S)
                close_ledger_writers()
            check_ledger_bounds("constructor survives independent writer", results == ["constructed"], failures)
            if results != ["constructed"]:
                print(f"contended constructor: {results!r}")


def check_constructor_names_external_writer_timeout(failures):
    """A held SQLite writer expires as the existing ledger deadline type."""
    from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "held-writer.sqlite"
        SpendLedger(path)
        with sqlite3.connect(path) as external:
            external.execute("BEGIN IMMEDIATE")
            try:
                with patch.object(config, "LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S", BOUNDS_CONTENDED_DEADLINE_S):
                    try:
                        SpendLedger(path)
                        outcome = None
                    except Exception as error:
                        outcome = error
            finally:
                external.rollback()
                close_ledger_writers()
        check_ledger_bounds("constructor names independent writer deadline",
                            isinstance(outcome, LedgerQueryDeadline), failures)
        if not isinstance(outcome, LedgerQueryDeadline):
            print(f"contended constructor deadline: {outcome!r}")


def check_nested_writer_schema_snapshot(failures):
    """A nested owner transaction reserves the writer before its first read."""
    from spendguard.store.money_ledger import ledger_writer

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "nested-schema.sqlite"
        with sqlite3.connect(path) as setup:
            setup.execute("PRAGMA journal_mode=WAL")
            setup.execute("CREATE TABLE competing_write(value INTEGER)")
        attempted = threading.Event()
        outcomes = []
        errors = []

        def external_write():
            try:
                with sqlite3.connect(path, timeout=0) as external:
                    external.execute("INSERT INTO competing_write VALUES (1)")
                    external.commit()
                outcomes.append("committed")
            except sqlite3.OperationalError as exc:
                outcomes.append(exc.sqlite_errorcode)
            finally:
                attempted.set()

        worker = threading.Thread(target=external_write)

        def nested_schema_write():
            connection = ledger_writer.current_ledger_writer_connection(path)
            connection.execute("SELECT name FROM sqlite_master").fetchall()
            worker.start()
            if not attempted.wait(BOUNDS_COHORT_WAIT_S):
                raise AssertionError("external writer did not finish")
            ledger_connection.ensure_ledger_schema(connection, callio._ensure_callio_schema)

        try:
            ledger_writer.run_ledger_write(
                lambda: ledger_writer.run_ledger_write(nested_schema_write, path), path)
        except sqlite3.OperationalError as exc:
            errors.append(exc)
        finally:
            if worker.ident is not None:
                worker.join(BOUNDS_COHORT_WAIT_S)
            close_ledger_writers()
        check_ledger_bounds("nested writer reserves before reads and schema setup",
                            outcomes == [sqlite3.SQLITE_BUSY] and not errors, failures)
        if errors:
            print(f"nested writer/schema errors: {errors!r}; outcomes: {outcomes!r}")


if __name__ == "__main__":
    bounds_failures = []
    check_live_soft_limit_after_import(bounds_failures)
    check_thread_exit_ledger_descriptors(bounds_failures)
    check_ledger_reaper_live_owner_and_fork(bounds_failures)
    check_callio_schema_rollup_audit_admission(bounds_failures)
    check_callio_schema_external_writer_snapshot(bounds_failures)
    check_owned_writer_constructor_preserves_transaction(bounds_failures)
    check_constructor_waits_for_external_writer(bounds_failures)
    check_constructor_names_external_writer_timeout(bounds_failures)
    check_nested_writer_schema_snapshot(bounds_failures)
    run_ledger_bounds_checks(bounds_failures)
    print(f"ledger connection bounds: {len(bounds_failures)} failure(s)")
    sys.exit(1 if bounds_failures else 0)
