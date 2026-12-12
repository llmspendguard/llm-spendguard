"""Regression guards for sampled ledger descriptor bounds and raw maintenance."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-ledger-descriptor-ownership-")
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import spendguard  # noqa: F401 -- initialize ledger accessors before the lazy interface import
from spendguard.interface import mcp_fd_lifecycle as lifecycle
from spendguard.store.configuration import ledger_connection as ledger

SAMPLE_COUNT = 3
SOFT_LIMIT = 256


def exercise_sampled_ledger_invariant():
    path = Path(tempfile.gettempdir()) / 'spendguard-ledger-sample.db'
    process = SimpleNamespace(open_files=lambda: [SimpleNamespace(path=str(path), fd=i) for i in range(3)],
                              num_fds=lambda: 9)
    counts = {'live_managed_connections': 1, 'transient_raw_ledger_connections': 1,
              'ledger_connection_high_water': 2}
    with patch.object(lifecycle.psutil, 'Process', return_value=process), \
            patch.object(lifecycle, 'mcp_descriptor_policy', return_value=(SOFT_LIMIT, 0.75, 1)), \
            patch.object(lifecycle.config, '_cfg_get', side_effect=lambda section, key, default: (
                SAMPLE_COUNT if key == 'ledger_fd_samples' else 0)):
        assert lifecycle.attest_mcp_process_descriptors(os.getpid(), path, SOFT_LIMIT, lambda: counts)['fd_ok'] is True
        counts['transient_raw_ledger_connections'] = 0
        counts['ledger_connection_high_water'] = 1
        process.open_files = lambda: [SimpleNamespace(path=str(path), fd=i) for i in range(4)]
        assert lifecycle.attest_mcp_process_descriptors(os.getpid(), path, SOFT_LIMIT, lambda: counts)['fd_ok'] is False
        assert lifecycle.attest_mcp_process_descriptors(os.getpid(), path, SOFT_LIMIT, None)['fd_ok'] is None


def exercise_raw_ledger_admission_independence():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'ledger.db'
        connection = ledger.open_transient_raw_ledger_connection(path)
        try:
            before = ledger.report_ledger_connection_counts(path)
            other = ledger.open_ledger_maintenance_connection(path, read_only=False)
            try:
                after = ledger.report_ledger_connection_counts(path)
                assert after['live_managed_connections'] == before['live_managed_connections']
                assert after['transient_raw_ledger_connections'] == before['transient_raw_ledger_connections'] + 1
            finally:
                other.close()
        finally:
            connection.close()


def exercise_foreign_database_pool_does_not_mask_ledger_leak():
    with tempfile.TemporaryDirectory() as directory:
        ledger_path = Path(directory) / 'ledger.db'
        queue_path = Path(directory) / 'queue.db'
        queue = ledger.open_ledger_connection(queue_path)
        leaked = ledger.open_ledger_connection(ledger_path)
        try:
            counts = ledger.report_ledger_connection_counts(ledger_path)
            assert counts['live_managed_connections'] == 1, counts
            process = SimpleNamespace(open_files=lambda: [SimpleNamespace(path=str(ledger_path), fd=i)
                                                         for i in range(4)], num_fds=lambda: 9)
            with patch.object(lifecycle.psutil, 'Process', return_value=process), \
                    patch.object(lifecycle.config, '_cfg_get', side_effect=lambda section, key, default: (
                        SAMPLE_COUNT if key == 'ledger_fd_samples' else 0)):
                result = lifecycle.attest_mcp_process_descriptors(os.getpid(), ledger_path, SOFT_LIMIT, lambda: counts)
            assert result['fd_ok'] is False, result
        finally:
            leaked.close()
            queue.close()


if __name__ == '__main__':
    exercise_sampled_ledger_invariant()
    exercise_foreign_database_pool_does_not_mask_ledger_leak()
    exercise_raw_ledger_admission_independence()
    print('sampled ledger invariant guards passed')


def exercise_ledger_close_lock_footprint():
    """Explicit close uses existing locks; finalization acquires none."""
    import ast
    import inspect
    import textwrap

    connection_type = ledger._CountedLedgerConnection
    for method, expected in ((connection_type.close, {'_ledger_request_step_lock', 'lock'}),
                             (connection_type.__del__, set())):
        tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
        locks = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                 and (node.attr.endswith('_lock') or node.attr == 'lock')}
        assert locks == expected, locks
        calls = {node.func.attr for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Attribute)}
        assert 'Thread' not in calls
    assert 'serialize_ledger_descriptor_setup' not in inspect.getsource(ledger.recycle_idle_ledger_connections)
    from spendguard.store.configuration import ledger_transient_connection as transient

    class RejectNewLedgerAccountingLock:
        def __enter__(self):
            raise AssertionError('managed open/close took raw ledger accounting lock')

        def __exit__(self, *args):
            pass

    with tempfile.TemporaryDirectory() as directory:
        with patch.object(transient, '_RAW_LEDGER_COUNT_LOCK', RejectNewLedgerAccountingLock()):
            connection = ledger.open_ledger_connection(Path(directory) / 'footprint.db')
            connection.close()



def exercise_nested_raw_at_managed_ceiling():
    """Two simultaneous rollup-style raw opens remain possible at managed admission ceiling."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'ledger.db'
        with patch.object(ledger, 'require_ledger_home_alignment'), \
                patch.object(ledger, 'ledger_connection_limit', return_value=1):
            managed = ledger.open_ledger_connection(path)
            try:
                first = ledger.open_ledger_maintenance_connection(path, read_only=False, isolation_level='')
                try:
                    second = ledger.open_ledger_maintenance_connection(path, read_only=False, isolation_level='')
                    second.close()
                finally:
                    first.close()
            finally:
                managed.close()


if __name__ == '__main__':
    exercise_ledger_close_lock_footprint()
    exercise_nested_raw_at_managed_ceiling()
    print('ledger lock footprint and nested raw ceiling guards passed')
