"""A slow child must not consume another child's timeout."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

import subprocess
import sys
import time
from unittest.mock import patch

import _missing_calls_table_intent_budget_proof_harness as harness
from _pytest_fixture_bridge import run_pytest_style

CHILD_BUDGET_SECONDS = 4.0
FIRST_CHILD_DELAY_SECONDS = 2.5
SECOND_CHILD_DELAY_SECONDS = 2.0
CHILD_BUDGET_DIVISOR = 2
CHILD_PROGRAM = """import json, os, sys, time
time.sleep(float(sys.argv[1]))
print('IDENTITY ' + json.dumps({'source': sys.argv[2], 'home': os.environ['SPENDGUARD_HOME']}))
print('RESULT ' + json.dumps({'state': sys.argv[3]}))
"""


def test_missing_calls_each_child_has_an_independent_timeout():
    original_run = subprocess.run
    delays = iter((FIRST_CHILD_DELAY_SECONDS, SECOND_CHILD_DELAY_SECONDS))

    def delayed_child(command, **kwargs):
        child_command = [sys.executable, '-c', CHILD_PROGRAM, str(next(delays)),
                         str(harness.MISSING_CALLS_SOURCE), command[3]]
        return original_run(child_command, **kwargs)

    with patch.object(harness, 'MISSING_CALLS_RUNNER_BUDGET', CHILD_BUDGET_SECONDS * CHILD_BUDGET_DIVISOR), \
            patch.object(harness, 'MISSING_CALLS_DEADLINE', time.monotonic() + CHILD_BUDGET_SECONDS, create=True), \
            patch.object(harness.subprocess, 'run', side_effect=delayed_child):
        assert harness.missing_calls_run('first', 'default')['state'] == 'first'
        assert harness.missing_calls_run('second', 'default')['state'] == 'second'


if __name__ == '__main__':
    sys.exit(run_pytest_style(globals()))
