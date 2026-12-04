"""Count reads bracket each descriptor sample and fail closed on missing accounting."""
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.interface import mcp_fd_lifecycle as lifecycle

BRACKET_TEST_SAMPLES = 3
BRACKET_TEST_SOFT_LIMIT = 256
BRACKET_TEST_FD_COUNT = 9
BRACKET_TEST_FRACTION = 0.75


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
        return {'live_managed_connections': state['connections'], 'transient_raw_ledger_connections': 0}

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


if __name__ == '__main__':
    exercise_mcp_descriptor_sampling_brackets()
    print('descriptor sampling bracket guards passed')
