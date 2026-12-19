"""A shard publishes complete dependency records while collecting coverage."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-pytest-shard-dependencies-")

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import test_runner as shard_pytest_runner

PYTEST_SHARD_ROOT = Path(__file__).resolve().parent.parent
PYTEST_SHARD_SAMPLE = "tests/test_dependency_dynamic_code_scope.py"
PYTEST_SHARD_MAP_ENV = "SPENDGUARD_TEST_SHARD_DEPENDENCY_MAP"
PYTEST_SHARD_SELECTION_ENV = "SPENDGUARD_TEST_SELECTION_FILE"


def test_pytest_runner_without_recording_uses_run():
    """Unrecorded runs retain the subprocess boundary used by isolation tests."""
    result = SimpleNamespace(returncode=0, stdout="", stderr="")
    with patch.dict(os.environ, {PYTEST_SHARD_MAP_ENV: ""}), \
            patch.object(shard_pytest_runner.subprocess, "run", return_value=result) as run_child, \
            patch.object(shard_pytest_runner.subprocess, "Popen", side_effect=AssertionError("unexpected Popen")):
        shard_pytest_runner.test_script(__file__, shard_pytest_runner.MIN_RUNNER_SCALE)
    assert any(__file__ in call.args[0] for call in run_child.call_args_list)


def test_pytest_shard_records_selected_scripts_with_coverage():
    shard_index_env = shard_pytest_runner.conftest.GATE_SHARD_INDEX_ENV
    nonfirst_shard = str(shard_pytest_runner.conftest.GATE_SHARD_FIRST_INDEX + 1)
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {shard_index_env: nonfirst_shard}):
        root = Path(directory)
        selection = root / "selection.json"
        output = root / "dependency-map.json"
        selection.write_text(json.dumps({"tests": [PYTEST_SHARD_SAMPLE]}))
        env = os.environ.copy()
        env.pop(shard_index_env, None)
        env.update({PYTEST_SHARD_SELECTION_ENV: str(selection), PYTEST_SHARD_MAP_ENV: str(output),
                    "SPENDGUARD_COVERAGE": "1"})
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "tests/test_runner.py", "-n", "2"],
            cwd=PYTEST_SHARD_ROOT, env=env, capture_output=True, text=True, check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert output.exists(), "pytest shard did not publish its dependency map"
        records = json.loads(output.read_text())["tests"]
        assert set(records) == {PYTEST_SHARD_SAMPLE}
        assert records[PYTEST_SHARD_SAMPLE]["complete"]


if __name__ == "__main__":
    test_pytest_runner_without_recording_uses_run()
    test_pytest_shard_records_selected_scripts_with_coverage()
    print("pytest shard dependency recording: PASS")
