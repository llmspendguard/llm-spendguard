"""Queued proof scenarios each retain their own child timeout."""
import json
import pathlib
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-intent-cap-scenario-deadline-')
import _intent_cap_recording_off_proof_harness as harness


def test_queued_intent_cap_scenario_has_own_timeout():
    first_started = threading.Event()
    release_first = threading.Event()
    timeouts = []

    def run_child(command, *, env, text, capture_output, timeout):
        timeouts.append(timeout)
        if len(timeouts) == 1:
            first_started.set()
            assert release_first.wait(harness.CHILD_TIMEOUT_SECONDS)
        identity = {'source': str(harness.SPENDGUARD_SOURCE), 'home': str(pathlib.Path(env['SPENDGUARD_HOME']).resolve())}
        return subprocess.CompletedProcess(command, 0, 'IDENTITY ' + json.dumps(identity) + '\nRESULT {}\n', '')

    scenario = {'backend': 'sqlite', 'recording': False}
    with patch.object(harness, 'PROOF_CHILD_DEADLINE', 0, create=True), \
         patch.object(harness.subprocess, 'run', side_effect=run_child), \
         patch.object(harness, 'proof_content_locations', return_value=[]), \
         ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(harness.proof_run_scenario, scenario)
        first.add_done_callback(lambda completed: first_started.set())
        try:
            assert first_started.wait(harness.CHILD_TIMEOUT_SECONDS), 'first scenario did not start'
            if first.done():
                first.result()
            second = pool.submit(harness.proof_run_scenario, scenario)
        finally:
            release_first.set()
        first.result()
        second.result()
    assert timeouts == [harness.CHILD_TIMEOUT_SECONDS] * 2, timeouts


if __name__ == '__main__':
    test_queued_intent_cap_scenario_has_own_timeout()
