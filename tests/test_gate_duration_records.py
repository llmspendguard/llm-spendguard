"""Per-file CI timing evidence is complete and safe under parallel workers."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gate-duration-records-")

import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

import test_runner


def test_gate_duration_record_writes_nodeid_and_wall_seconds():
    with tempfile.TemporaryDirectory() as temporary:
        with patch.dict(os.environ, {test_runner.RUNNER_DURATION_DIRECTORY_ENV: temporary}):
            test_runner.write_runner_duration_record("example.py", 2.5)
        records = list(Path(temporary).glob("*.json"))
        assert len(records) == 1
        record = json.loads(records[0].read_text())
        assert record["nodeid"] == test_runner.CHUNKED_NODEID_TEMPLATE.format("example.py")
        assert record["seconds"] == 2.5
        assert record["observed_at"]


if __name__ == "__main__":
    test_gate_duration_record_writes_nodeid_and_wall_seconds()
