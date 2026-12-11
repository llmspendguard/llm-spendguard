"""The lane decision suite cannot depend on the invoking user's environment."""
import gzip
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

from lane_failure_branch_trace import observe_lane_failure_traced
from lane_failure_categorical_model import cache_lane_failure_fixture_model_facts
from lane_failure_numeric_matrix import observe_lane_failure_numeric_matrix
from test_lane_failure_decision_grid import lane_failure_forbid_external_io, observe_lane_failure_cell


LANE_HERMETIC_SUITE = Path(__file__).parent / "fixtures" / "lane_failure_suite_observations.json.gz"
LANE_HERMETIC_KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "ZAI_API_KEY")
LANE_HERMETIC_EXECUTABLES = ("codex", "claude", "gemini", "zai", "agy", "kimi")
LANE_HERMETIC_DUMMY = "fixture-only"


def verify_lane_fixture_rejects_external_io():
    for action, expected in ((lambda: socket.socket(), "lane fixture forbids socket"),
                             (lambda: subprocess.Popen([LANE_HERMETIC_EXECUTABLES[0]]),
                              "lane fixture forbids process")):
        try:
            with lane_failure_forbid_external_io():
                action()
        except RuntimeError as error:
            assert expected in str(error), str(error)
        else:
            raise AssertionError(f"External IO was not refused: {expected}")


def verify_lane_suite_contrasting_environments():
    with tempfile.TemporaryDirectory(prefix="spendguard-lane-hermetic-") as directory:
        root = Path(directory)
        empty_home, populated_home, empty_path, populated_path = (
            root / name for name in ("empty-home", "populated-home", "empty-path", "populated-path")
        )
        for path in (empty_home, populated_home, empty_path, populated_path):
            path.mkdir()
        config = populated_home / ".spendguard"
        config.mkdir()
        (config / "config.json").write_text(json.dumps({"lane_recovery": {"attempts": 1}}), encoding="utf-8")
        for name in LANE_HERMETIC_EXECUTABLES:
            executable = populated_path / name
            executable.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            executable.chmod(0o700)
        common = {key: value for key, value in os.environ.items()
                  if key not in LANE_HERMETIC_KEYS and not key.startswith("SPENDGUARD_")}
        environments = (
            {**common, "HOME": str(empty_home), "SPENDGUARD_HOME": str(empty_home / ".spendguard"),
             "PATH": str(empty_path)},
            {**common, "HOME": str(populated_home), "SPENDGUARD_HOME": str(config), "PATH": str(populated_path),
             "SPENDGUARD_LANE_BACKOFF_S": "0", "SPENDGUARD_LANE_QUEUE_DEADLINE_S": "0",
             **dict.fromkeys(LANE_HERMETIC_KEYS, LANE_HERMETIC_DUMMY)},
        )
        results = []
        for index, environment in enumerate(environments):
            output = root / f"observations-{index}.json"
            completed = subprocess.run([sys.executable, __file__, "--observe", str(output)], env=environment,
                                       capture_output=True, text=True)
            assert completed.returncode == 0, completed.stderr
            results.append(json.loads(output.read_text(encoding="utf-8")))
        assert results[0] == results[1], "Lane suite outcomes differ across ambient environments"


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--observe":
        with gzip.open(LANE_HERMETIC_SUITE, "rt", encoding="utf-8") as stream:
            suite = json.load(stream)
        with cache_lane_failure_fixture_model_facts():
            observations = {
                "rows": [observe_lane_failure_traced(row["cell"]) for row in suite["rows"]],
                "numeric": observe_lane_failure_numeric_matrix(observe_lane_failure_cell, suite["header"]["defaults"]),
            }
        Path(sys.argv[2]).write_text(json.dumps(observations, sort_keys=True), encoding="utf-8")
    else:
        verify_lane_fixture_rejects_external_io()
        verify_lane_suite_contrasting_environments()
        print("PASS: lane suite hermetic across contrasting environments and rejects external IO")
