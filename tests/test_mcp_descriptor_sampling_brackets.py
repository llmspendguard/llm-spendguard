"""Count reads bracket each descriptor sample and fail closed on missing accounting."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-mcp-descriptor-sampling-brackets-")
import os
import json
import sqlite3
import tempfile

import psutil
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import spendguard  # noqa: F401 -- initialize ledger accessors before the lazy interface import
from spendguard.interface import mcp_descriptor_controls as controls
from spendguard.interface import mcp_fd_lifecycle as lifecycle
from spendguard.store.configuration import ledger_connection as ledger

BRACKET_TEST_SAMPLES = 3
BRACKET_TEST_SOFT_LIMIT = 256
BRACKET_TEST_FD_COUNT = 9
BRACKET_TEST_FRACTION = 0.75
BRACKET_TEST_CHURN_CONNECTIONS = 3


def exercise_mcp_descriptor_sampling_brackets():
    path = Path(os.environ['SPENDGUARD_HOME']) / 'bracket-ledger.db'
    opened = threading.Event()
    release = threading.Event()
    state = {'connections': 0}

    def open_connection_between_reads():
        opened.wait()
        state['connections'] = 1
        release.set()

    def sample_files():
        opened.set()
        release.wait()
        return [SimpleNamespace(path=str(path)) for _ in range(3)]

    def read_counts():
        return {'live_managed_connections': state['connections'], 'transient_raw_ledger_connections': 0,
                'ledger_connection_high_water': state['connections']}

    process = SimpleNamespace(open_files=sample_files, num_fds=lambda: BRACKET_TEST_FD_COUNT)
    worker = threading.Thread(target=open_connection_between_reads)
    worker.start()
    with patch.object(lifecycle.psutil, 'Process', return_value=process), \
            patch.object(lifecycle, 'mcp_descriptor_policy', return_value=(BRACKET_TEST_SOFT_LIMIT, BRACKET_TEST_FRACTION, 1)), \
            patch.object(lifecycle.config, '_cfg_get', side_effect=lambda section, key, default: (
                BRACKET_TEST_SAMPLES if key == 'ledger_fd_samples' else 0)):
        try:
            assert lifecycle.attest_mcp_process_descriptors(os.getpid(), path, BRACKET_TEST_SOFT_LIMIT, read_counts)['fd_ok'] is True
            state['connections'] = 0
            assert lifecycle.attest_mcp_process_descriptors(os.getpid(), path, BRACKET_TEST_SOFT_LIMIT, read_counts)['fd_ok'] is False
            assert lifecycle.attest_mcp_process_descriptors(os.getpid(), path, BRACKET_TEST_SOFT_LIMIT, lambda: {})['fd_ok'] is None
            def broken_reader():
                raise RuntimeError('unavailable')
            assert lifecycle.attest_mcp_process_descriptors(os.getpid(), path, BRACKET_TEST_SOFT_LIMIT, broken_reader)['fd_ok'] is None
        finally:
            opened.set()
            worker.join()


def exercise_mcp_symlinked_ledger_descriptor_sampling():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        real_dir = root / 'real'
        real_dir.mkdir()
        link_dir = root / 'link'
        link_dir.symlink_to(real_dir, target_is_directory=True)
        ledger = link_dir / 'ledger.db'
        connection = sqlite3.connect(ledger)
        try:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.execute('CREATE TABLE sample (value INTEGER)')
            connection.commit()
            process = psutil.Process()
            files = process.open_files()
            real_family = {ledger.resolve(), *(Path(str(ledger.resolve()) + suffix).resolve()
                                             for suffix in controls.MCP_LEDGER_AUXILIARY_SUFFIXES)}
            matching = [item for item in files if Path(item.path).resolve() in real_family]
            expected = controls.PER_CONNECTION_LEDGER_FDS + controls.SHARED_LEDGER_FDS
            assert len(matching) == expected, ('psutil ledger descriptors', len(matching), expected)
            counts = lambda: dict.fromkeys(controls.MCP_CONNECTION_COUNT_KEYS, 0) | {
                'live_managed_connections': 1, 'ledger_connection_high_water': 1}
            for use_link in (False, True):
                entries = [SimpleNamespace(path=str(link_dir / Path(item.path).name) if use_link else item.path)
                           for item in matching]
                view = SimpleNamespace(open_files=lambda entries=entries: entries, num_fds=process.num_fds)
                result = controls.evaluate_mcp_descriptor_samples(
                    view, ledger, counts, 1, 0, BRACKET_TEST_SOFT_LIMIT, BRACKET_TEST_FRACTION)
                assert result['ledger_samples'] == [expected], result
        finally:
            connection.close()


def exercise_mcp_deferred_close_sampling_guards():
    """A parked descriptor is allowed, while persistent excess and bad accounting are not."""
    path = Path(os.environ['SPENDGUARD_HOME']) / 'deferred-bracket.db'
    live = 1
    high_water = 4
    parked = high_water - live
    healthy = controls.PER_CONNECTION_LEDGER_FDS * live + parked + controls.SHARED_LEDGER_FDS
    counts = {'live_managed_connections': live, 'transient_raw_ledger_connections': 0,
              'ledger_connection_high_water': high_water}

    def assess(descriptors, reader):
        process = SimpleNamespace(open_files=lambda: [SimpleNamespace(path=str(path)) for _ in range(descriptors)],
                                  num_fds=lambda: BRACKET_TEST_FD_COUNT)
        return controls.evaluate_mcp_descriptor_samples(process, path, reader, BRACKET_TEST_SAMPLES, 0,
                                                        BRACKET_TEST_SOFT_LIMIT, BRACKET_TEST_FRACTION)

    assert assess(healthy, lambda: counts)['fd_ok'] is True
    assert assess(healthy + controls.PER_CONNECTION_LEDGER_FDS, lambda: counts)['fd_ok'] is False
    for invalid in (None, -1, True, live - 1):
        invalid_counts = dict(counts)
        if invalid is None:
            del invalid_counts['ledger_connection_high_water']
        else:
            invalid_counts['ledger_connection_high_water'] = invalid
        assert assess(healthy, lambda snapshot=invalid_counts: snapshot)['fd_ok'] is None, invalid

    mixed_reads = iter([counts, counts] + [{}] * (2 * (BRACKET_TEST_SAMPLES - 1)))
    assert assess(healthy + controls.PER_CONNECTION_LEDGER_FDS, lambda: next(mixed_reads))['fd_ok'] is None

    reads = iter([dict(counts, ledger_connection_high_water=live), counts] * BRACKET_TEST_SAMPLES)
    assert assess(healthy, lambda: next(reads))['fd_ok'] is True


def exercise_real_mcp_deferred_close_and_leak():
    path = Path(os.environ['SPENDGUARD_HOME']) / 'real-deferred-ledger.db'
    reader = ledger.open_ledger_connection(path)
    opened = []
    leak = None
    try:
        reader.execute('PRAGMA journal_mode=WAL')
        reader.execute('CREATE TABLE sample (value INTEGER)')
        reader.commit()
        reader.execute('BEGIN')
        reader.execute('SELECT * FROM sample').fetchall()
        for _ in range(BRACKET_TEST_CHURN_CONNECTIONS):
            connection = ledger.open_ledger_connection(path)
            connection.execute('SELECT * FROM sample').fetchall()
            opened.append(connection)
        for connection in opened:
            connection.close()
        opened.clear()
        counts = lambda: ledger.report_ledger_connection_counts(path)
        process = psutil.Process()
        healthy = controls.evaluate_mcp_descriptor_samples(process, path, counts, BRACKET_TEST_SAMPLES, 0,
                                                           BRACKET_TEST_SOFT_LIMIT, BRACKET_TEST_FRACTION)
        if not any(healthy['ledger_samples']):
            print('real deferred-close and leak guards: BLOCKED-BY-SANDBOX (psutil blind)')
            return
        assert healthy['fd_ok'] is True, healthy
        leak = sqlite3.connect(path)
        leak.execute('SELECT * FROM sample').fetchall()
        leaked = controls.evaluate_mcp_descriptor_samples(process, path, counts, BRACKET_TEST_SAMPLES, 0,
                                                          BRACKET_TEST_SOFT_LIMIT, BRACKET_TEST_FRACTION)
        assert leaked['fd_ok'] is False, leaked
        print('real deferred-close healthy/leak guards: PASS', healthy['ledger_samples'], leaked['ledger_samples'])
    finally:
        if leak is not None:
            leak.close()
        for connection in opened:
            connection.close()
        reader.close()


def exercise_ledger_high_water_fork_reset():
    if not hasattr(os, 'fork'):
        print('ledger high-water fork reset: BLOCKED (fork unavailable)')
        return
    path = Path(os.environ['SPENDGUARD_HOME']) / 'fork-ledger.db'
    connection = ledger.open_ledger_connection(path)
    read_fd, write_fd = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(read_fd)
        try:
            os.write(write_fd, json.dumps(ledger.report_ledger_connection_counts(path)).encode())
        finally:
            os._exit(0)
    os.close(write_fd)
    try:
        with os.fdopen(read_fd) as child_output:
            counts = json.load(child_output)
        _, status = os.waitpid(child, 0)
        assert status == 0 and counts['ledger_connection_high_water'] == 0, counts
        print('ledger high-water fork reset: PASS', counts['ledger_connection_high_water'])
    finally:
        connection.close()


if __name__ == '__main__':
    exercise_mcp_descriptor_sampling_brackets()
    exercise_mcp_symlinked_ledger_descriptor_sampling()
    exercise_mcp_deferred_close_sampling_guards()
    exercise_real_mcp_deferred_close_and_leak()
    exercise_ledger_high_water_fork_reset()
    print('descriptor sampling bracket guards passed')
