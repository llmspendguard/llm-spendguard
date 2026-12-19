"""A shard publishes complete dependency records while collecting coverage."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-pytest-shard-dependencies-")

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

PYTEST_SHARD_ROOT = Path(__file__).resolve().parent.parent
PYTEST_SHARD_SAMPLE = "tests/test_dependency_dynamic_code_scope.py"
PYTEST_SHARD_MAP_ENV = "SPENDGUARD_TEST_SHARD_DEPENDENCY_MAP"
PYTEST_SHARD_SELECTION_ENV = "SPENDGUARD_TEST_SELECTION_FILE"


def test_pytest_shard_records_selected_scripts_with_coverage():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        selection = root / "selection.json"
        output = root / "dependency-map.json"
        selection.write_text(json.dumps({"tests": [PYTEST_SHARD_SAMPLE]}))
        env = os.environ.copy()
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
    test_pytest_shard_records_selected_scripts_with_coverage()
    print("pytest shard dependency recording: PASS")
