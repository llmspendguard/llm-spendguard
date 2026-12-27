"""A slow child must not consume another child's timeout."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import subprocess
import sys
import socket
from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Queue
from unittest.mock import patch

import _missing_calls_table_intent_budget_proof_harness as harness
from _pytest_fixture_bridge import run_pytest_style
from _runner_budget_calibration import effective_runner_budget_scale

CHILD_HANG_GUARD_SECONDS = 30
CHILD_BUDGET_DIVISOR = 2
CHILD_PROGRAM = """import json, os, socket, sys
with socket.socket(fileno=int(sys.argv[1])) as control:
    control.sendall(b'R')
    assert control.recv(1) == b'G', 'parent never released child'
print('IDENTITY ' + json.dumps({'source': sys.argv[2], 'home': os.environ['SPENDGUARD_HOME']}))
print('RESULT ' + json.dumps({'state': sys.argv[3]}))
"""


def test_missing_calls_each_child_has_an_independent_timeout():
    """Each child receives its full timeout after the preceding child exits."""
    original_run = subprocess.run
    child_controls = Queue()
    observed_timeouts = []
    guard = CHILD_HANG_GUARD_SECONDS * effective_runner_budget_scale()

    def held_child(command, **kwargs):
        parent, child = socket.socketpair()
        observed_timeouts.append(kwargs['timeout'])
        child_command = [sys.executable, '-c', CHILD_PROGRAM, str(child.fileno()),
                         str(harness.MISSING_CALLS_SOURCE), command[3]]
        child_controls.put(parent)
        try:
            return original_run(child_command, pass_fds=(child.fileno(),), **kwargs)
        finally:
            child.close()
            parent.close()

    def run_both_children():
        first = harness.missing_calls_run('first', 'default')['state']
        second = harness.missing_calls_run('second', 'default')['state']
        return first, second

    with patch.object(harness, 'MISSING_CALLS_RUNNER_BUDGET', guard * CHILD_BUDGET_DIVISOR), \
            patch.object(harness.subprocess, 'run', side_effect=held_child), \
            ThreadPoolExecutor(max_workers=1) as pool:
        results = pool.submit(run_both_children)
        for expected in ('first', 'second'):
            if results.done():
                results.result()
            try:
                control = child_controls.get(timeout=guard)
            except Empty as error:
                if results.done():
                    results.result()
                raise AssertionError(f'{expected} child never started') from error
            control.settimeout(guard)
            try:
                assert observed_timeouts[-1] == guard, f'{expected} child inherited a reduced timeout'
                try:
                    ready = control.recv(1)
                except TimeoutError as error:
                    raise AssertionError(f'{expected} child did not reach its handshake') from error
                assert ready == b'R', f'{expected} child closed before its handshake'
                assert not results.done(), f'{expected} child completed before release'
            finally:
                try:
                    control.sendall(b'G')
                except OSError:
                    pass
        try:
            assert results.result(timeout=guard) == ('first', 'second')
        except TimeoutError as error:
            if results.done():
                raise
            raise AssertionError('children did not finish after both handshakes') from error
    assert observed_timeouts == [guard, guard], 'a prior child consumed the next child timeout'


if __name__ == '__main__':
    sys.exit(run_pytest_style(globals()))
