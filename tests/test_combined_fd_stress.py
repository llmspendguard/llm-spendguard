"""Combined descriptor pressure and worker-lifetime regression exercise."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-combined-fd-stress-")
import errno
import fcntl
import json
import os
import resource
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path
from unittest.mock import Mock, patch
from _runner_budget_calibration import effective_runner_budget_scale, scaled_test_hang_guard_seconds

from spendguard import config
from spendguard.ledger import SpendLedger
from spendguard.manage.token_operations import codex_daemon_broker as broker_module, dispatch
from spendguard.store.configuration import ledger_connection
from spendguard.ledger_writer import close_ledger_writers
from spendguard.store.money_ledger import ledger_writer
from spendguard.store.spend_search.ledger_read_contracts import LedgerQueryDeadline

STRESS_LIMITS = (256, 64)
STRESS_WORKERS = 8
STRESS_ROUNDS = 4
STRESS_WAIT_S = 10 * effective_runner_budget_scale()
STRESS_SAMPLE_S = 0.002
STRESS_SLOT_LIMIT = 2
STRESS_SQLITE_FDS_PER_CONNECTION = 3
STRESS_INFLIGHT_FDS_PER_WORKER = 3  # slot, client socket, accepted socket
STRESS_FIXED_OVERHEAD = 5  # listener, writer's SQLite triplet, descriptor enumeration
STRESS_KEY = "combined-fd-stress"
STRESS_LEDGER_INSERT_PREFIX = "INSERT INTO spend_events "
STRESS_EVENT = {"source": STRESS_KEY, "cost_basis": "unpriced"}


def combined_fd_count():
    limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    count = 0
    for descriptor in range(limit):
        try:
            fcntl.fcntl(descriptor, fcntl.F_GETFD)
            count += 1
        except OSError as error:
            if error.errno != errno.EBADF:
                raise
    return count


def combined_ensure_table(connection):
    connection.execute("CREATE TABLE IF NOT EXISTS combined_probe(value INTEGER)")


def combined_server(listener, stop):
    listener.settimeout(STRESS_SAMPLE_S * STRESS_WORKERS)
    while not stop.is_set():
        try:
            connection, _ = listener.accept()
        except TimeoutError:
            continue
        with connection:
            try:
                broker_module._receive_frame(connection)
                broker_module._send_frame(connection, {"version": broker_module._PROTOCOL_VERSION, "result": {"text": STRESS_KEY}})
            except (OSError, ValueError):
                if not stop.is_set():
                    raise


def combined_child(limit, mutate):
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < limit:
        raise RuntimeError(f"hard limit {hard} is below requested {limit}")
    resource.setrlimit(resource.RLIMIT_NOFILE, (limit, hard))
    if mutate:
        ledger_connection.ledger_connection_limit = lambda: limit
    root = Path(os.environ["SPENDGUARD_HOME"])
    path = root / 'combined.sqlite'
    ledger = SpendLedger(path)
    probe = config.fresh_ledger_conn(combined_ensure_table, path)
    probe.close()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    socket_path = root / 'broker.sock'
    listener.bind(str(socket_path))
    listener.listen(STRESS_WORKERS)
    stop = threading.Event()
    server = threading.Thread(target=combined_server, args=(listener, stop))
    server.start()
    baseline = combined_fd_count()
    peak = [baseline]
    sampling = threading.Event()
    def sample_combined_fds():
        while not sampling.wait(STRESS_SAMPLE_S):
            peak[0] = max(peak[0], combined_fd_count())
    sampler = threading.Thread(target=sample_combined_fds)
    sampler.start()
    retained = []
    errors = []
    round_counts = []
    held_count = None
    held_after = None
    local = Mock(CALL_TIMEOUT_S=STRESS_WAIT_S, STARTUP_TIMEOUT_S=STRESS_WAIT_S)
    broker = broker_module._CodexDaemonBroker(local)
    reaper = ledger_connection._LEDGER_THREAD_POOL_REAPER
    round_barrier = None
    round_barrier_lock = threading.Lock()
    round_barrier_arrivals = 0
    def retain_combined_pool(pool):
        retained.append(pool)
    def combined_worker():
        nonlocal round_barrier_arrivals
        try:
            ledger.record_event({**STRESS_EVENT, "dedup_key": uuid.uuid4().hex})
            connection = config.pooled_ledger_conn(STRESS_KEY, combined_ensure_table, path)
            connection.execute('SELECT COUNT(*) FROM combined_probe').fetchone()
            if round_barrier is not None:
                with round_barrier_lock:
                    participate = round_barrier_arrivals < round_barrier.parties
                    if participate:
                        round_barrier_arrivals += 1
                if participate:
                    # SQLite parks closed db fds while the WAL writer pins the inode; round 1 must reach the full peak.
                    round_barrier.wait(scaled_test_hang_guard_seconds())
            slot = dispatch._acquire_xp(STRESS_KEY, STRESS_SLOT_LIMIT, STRESS_WAIT_S)
            try:
                result = broker._call_owner({}, attempt_cap=1)
                if isinstance(result, dict) and result.get('error'):
                    errors.append('broker: ' + result['error'])
                elif not isinstance(result, dict):
                    raise AssertionError(f"broker returned no named outcome: {result}")
            finally:
                slot.release()
        except (config.LedgerConnectionLimitError, LedgerQueryDeadline, dispatch.DispatchTimeout) as exc:
            errors.append(type(exc).__name__ + ': ' + str(exc))
        except BaseException as exc:
            errors.append(exc)
    try:
        with patch.object(broker_module, '_socket_path', return_value=socket_path), patch.object(
            reaper, 'register_ledger_thread_pool', side_effect=retain_combined_pool if mutate else reaper.register_ledger_thread_pool
        ), patch.object(ledger_connection, 'ledger_read_pool_settings', side_effect=(
            lambda: (limit, STRESS_WAIT_S)) if mutate else ledger_connection.ledger_read_pool_settings):
            for _ in range(STRESS_ROUNDS):
                round_barrier = threading.Barrier(min(
                    STRESS_WORKERS, ledger_connection.ledger_read_pool_settings()[0],
                    config.ledger_connection_limit() - config.ledger_connection_count()))
                round_barrier_arrivals = 0
                workers = [threading.Thread(target=combined_worker) for _ in range(STRESS_WORKERS)]
                for worker in workers:
                    worker.start()
                for worker in workers:
                    worker.join(scaled_test_hang_guard_seconds())
                if any(worker.is_alive() for worker in workers):
                    raise AssertionError('worker did not complete')
                if not mutate:
                    with ledger_connection._LEDGER_READ_POOL_CONDITION:
                        assert ledger_connection._LEDGER_READ_POOL_CONDITION.wait_for(
                            lambda: not reaper.pools, timeout=scaled_test_hang_guard_seconds())
                round_counts.append(combined_fd_count())
            round_barrier = None
        if not mutate:
            socket_patch = patch.object(broker_module, '_socket_path', return_value=socket_path)
            socket_patch.start()
            holder = sqlite3.connect(path, timeout=STRESS_WAIT_S)
            holder.execute("BEGIN IMMEDIATE")
            attempted_insert = threading.Event()
            owner = ledger_writer._ledger_writer_registry[os.path.realpath(path)]
            def trace_combined_ledger_write(statement):
                if statement.startswith(STRESS_LEDGER_INSERT_PREFIX):
                    attempted_insert.set()
            owner.connection.set_trace_callback(trace_combined_ledger_write)
            arrivals = threading.Barrier(STRESS_WORKERS + 1)
            original_record = ledger.record_event
            def signal_held_record(*args, **kwargs):
                arrivals.wait(scaled_test_hang_guard_seconds())
                return original_record(*args, **kwargs)
            record_patch = patch.object(ledger, "record_event", side_effect=signal_held_record)
            record_patch.start()
            held_workers = [threading.Thread(target=combined_worker) for _ in range(STRESS_WORKERS)]
            try:
                for worker in held_workers:
                    worker.start()
                arrivals.wait(scaled_test_hang_guard_seconds())
                assert attempted_insert.wait(scaled_test_hang_guard_seconds()), "ledger writer never attempted the held SQLite write"
                assert all(worker.is_alive() for worker in held_workers), "ledger write completed while lock was held"
                held_count = combined_fd_count()
                held_bound = STRESS_SQLITE_FDS_PER_CONNECTION * config.ledger_connection_limit() + STRESS_INFLIGHT_FDS_PER_WORKER * STRESS_WORKERS + STRESS_FIXED_OVERHEAD
                assert held_count - baseline <= held_bound, (held_count, baseline, held_bound)
            finally:
                holder.rollback()
                holder.close()
                for worker in held_workers:
                    worker.join(scaled_test_hang_guard_seconds())
                owner.connection.set_trace_callback(None)
                record_patch.stop()
                socket_patch.stop()
            assert not any(worker.is_alive() for worker in held_workers)
            with ledger_connection._LEDGER_READ_POOL_CONDITION:
                assert ledger_connection._LEDGER_READ_POOL_CONDITION.wait_for(
                    lambda: not reaper.pools, timeout=scaled_test_hang_guard_seconds())
            held_after = combined_fd_count()
            assert held_after <= max(round_counts) + STRESS_SQLITE_FDS_PER_CONNECTION
        unexpected = [repr(error) for error in errors if not isinstance(error, str)]
        after = combined_fd_count()
        pool = config.ledger_connection_limit()
        bound = STRESS_SQLITE_FDS_PER_CONNECTION * pool + STRESS_INFLIGHT_FDS_PER_WORKER * STRESS_WORKERS + STRESS_FIXED_OVERHEAD
        result = {'limit': limit, 'mutation': mutate, 'baseline': baseline, 'peak': peak[0], 'after': after,
                  'rounds': round_counts, 'bound': bound, 'refusals': len(errors),
                  'held': held_count, 'held_after': held_after}
        print(json.dumps(result), flush=True)
        assert not unexpected, unexpected
        assert peak[0] - baseline <= bound, result
        assert max(round_counts) - min(round_counts) <= STRESS_SQLITE_FDS_PER_CONNECTION, result
        assert after - baseline <= STRESS_SQLITE_FDS_PER_CONNECTION * pool + STRESS_FIXED_OVERHEAD, result
    finally:
        sampling.set()
        sampler.join()
        stop.set()
        server.join(scaled_test_hang_guard_seconds())
        assert not server.is_alive()
        listener.close()
        for pool in retained:
            for connection, _ in pool.values():
                connection.close()
        close_ledger_writers()
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def run_combined_subprocess(limit, mutate):
    with tempfile.TemporaryDirectory() as home:
        env = dict(os.environ, SPENDGUARD_HOME=home, SPENDGUARD_TEST_ISOLATED='1',
                   SPENDGUARD_LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S=str(
                       config.LEDGER_EVIDENCE_PERSISTENCE_BUDGET_S * effective_runner_budget_scale()))
        return subprocess.run([sys.executable, __file__, str(limit), str(int(mutate))], env=env,
                              text=True, capture_output=True, timeout=STRESS_WAIT_S * STRESS_ROUNDS * STRESS_WORKERS)


if __name__ == '__main__':
    if len(sys.argv) > 1:
        combined_child(int(sys.argv[1]), bool(int(sys.argv[2])))
    else:
        for limit in STRESS_LIMITS:
            for mutate in (False, True):
                result = run_combined_subprocess(limit, mutate)
                print(result.stdout, end='')
                if mutate and result.stdout:
                    measured = json.loads(result.stdout.strip().splitlines()[-1])
                    assert max(measured['rounds']) - min(measured['rounds']) > STRESS_SQLITE_FDS_PER_CONNECTION, measured
                if (result.returncode != 0) != mutate:
                    print(result.stderr, file=sys.stderr)
                    raise SystemExit(f'combined stress unexpected exit: {result.returncode}')
        print('[OK] combined descriptor stress and retention mutation')
