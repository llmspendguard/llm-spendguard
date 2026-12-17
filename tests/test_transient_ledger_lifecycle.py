"""Transient ledger handles must release accounting on every lifecycle path."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-transient-ledger-lifecycle-")
import gc
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.store.configuration import ledger_connection as ledger
from spendguard.store.configuration import ledger_transient_connection as transient

PIPE_READ_BYTES = 64


def exercise_transient_collection_releases_count():
    with tempfile.TemporaryDirectory() as directory:
        before = transient.count_transient_raw_ledger_connections()
        connection = transient.open_transient_raw_ledger_connection(Path(directory) / 'ledger.db')
        assert transient.count_transient_raw_ledger_connections() == before + 1
        del connection
        gc.collect()
        assert transient.count_transient_raw_ledger_connections() == before


def exercise_transient_setup_exception_closes():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'ledger.db'
        connection = transient.open_transient_raw_ledger_connection(path)
        connection.close()
        before = transient.count_transient_raw_ledger_connections()
        opened = []
        original_connect = sqlite3.connect

        def capture_transient_setup_connection(*args, **kwargs):
            opened.append(original_connect(*args, **kwargs))
            return opened[-1]

        with patch.object(transient.sqlite3, 'connect', side_effect=capture_transient_setup_connection), \
                patch.object(transient.weakref, 'finalize', side_effect=RuntimeError('injected setup failure')):
            try:
                ledger.open_ledger_maintenance_connection(path, read_only=False)
            except RuntimeError:
                pass
            else:
                raise AssertionError('injected failure was not raised')
        try:
            opened[0].execute('SELECT 1')
        except sqlite3.ProgrammingError:
            closed = True
        else:
            closed = False
        count = transient.count_transient_raw_ledger_connections()
        assert closed and count == before, f'failed setup: closed={closed}, count={count}, before={before}'


def exercise_transient_count_resets_after_fork():
    if not hasattr(os, 'fork'):
        print('[BLOCKED] fork unavailable')
        return
    with tempfile.TemporaryDirectory() as directory:
        connection = transient.open_transient_raw_ledger_connection(Path(directory) / 'ledger.db')
        read_fd, write_fd = os.pipe()
        child = os.fork()
        if child == 0:
            os.close(read_fd)
            connection.close()
            os.write(write_fd, str(transient.count_transient_raw_ledger_connections()).encode())
            os.close(write_fd)
            os._exit(0)
        os.close(write_fd)
        count = int(os.read(read_fd, PIPE_READ_BYTES))
        os.close(read_fd)
        _, status = os.waitpid(child, 0)
        connection.close()
        assert os.waitstatus_to_exitcode(status) == 0
        assert count == 0, count


def exercise_retrospective_ledger_metadata_is_counted():
    from spendguard.analyze.assurance.ledger_performance_benchmark import _open_retrospective_ledger_metadata_connection

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'retrospective.db'
        seed = transient.open_transient_raw_ledger_connection(path)
        seed.close()
        before = transient.count_transient_raw_ledger_connections(path)
        connection = _open_retrospective_ledger_metadata_connection(path)
        try:
            assert transient.count_transient_raw_ledger_connections(path) == before + 1
        finally:
            connection.close()
        assert transient.count_transient_raw_ledger_connections(path) == before


if __name__ == '__main__':
    failures = []
    for check in (exercise_transient_collection_releases_count, exercise_transient_setup_exception_closes,
                  exercise_transient_count_resets_after_fork, exercise_retrospective_ledger_metadata_is_counted):
        try:
            check()
        except Exception as error:
            print(f'[FAIL] {check.__name__}: {error}')
            failures.append(check.__name__)
        else:
            print(f'[OK] {check.__name__}')
    if failures:
        raise SystemExit(1)
