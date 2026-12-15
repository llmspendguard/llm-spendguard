"""Realtime records survive abrupt process death and concurrent writers."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-realtime-crash-durability-")
import json
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

EVENTS_PER_PROCESS = 7
WRITER_COUNT = 4


def exercise_realtime_process_durability():
    with tempfile.TemporaryDirectory() as directory:
        log = Path(directory) / "events.jsonl"
        code = '''
import os, signal, sys
from spendguard.generate.spend_capture import realtime_spend_recorder as recorder
recorder.RT_LOG = sys.argv[1]
recorder._budget_record = lambda *args, **kwargs: None
recorder._emit = lambda *args: None
for _ in range(int(sys.argv[2])):
    recorder._rt_record("test-provider", "test-model", 0.125)
os.kill(os.getpid(), signal.SIGKILL)
'''
        processes = [subprocess.Popen([sys.executable, '-c', code, str(log), str(EVENTS_PER_PROCESS)],
                                      env=os.environ.copy()) for _ in range(WRITER_COUNT)]
        for process in processes:
            assert process.wait() == -signal.SIGKILL
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        assert len(rows) == EVENTS_PER_PROCESS * WRITER_COUNT
        assert sum(row['calls'] for row in rows) == EVENTS_PER_PROCESS * WRITER_COUNT


if __name__ == '__main__':
    exercise_realtime_process_durability()
    print('Realtime SIGKILL and concurrent JSONL durability: PASS')
