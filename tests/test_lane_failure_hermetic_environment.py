"""The lane decision suite cannot depend on the invoking user's environment."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-failure-hermetic-environment-")
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from unittest.mock import patch

from lane_failure_branch_trace import observe_lane_failure_traced
from lane_failure_categorical_model import cache_lane_failure_fixture_model_facts
from lane_failure_reference_text import LANE_REFERENCE_FILE, read_lane_failure_reference
from lane_failure_numeric_matrix import observe_lane_failure_numeric_matrix
from test_lane_failure_decision_grid import lane_failure_forbid_external_io, observe_lane_failure_cell


LANE_HERMETIC_SUITE = Path(__file__).parent / "fixtures" / LANE_REFERENCE_FILE
LANE_HERMETIC_KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "ZAI_API_KEY")
LANE_HERMETIC_EXECUTABLES = ("codex", "claude", "gemini", "zai", "agy", "kimi")
LANE_HERMETIC_DUMMY = "fixture-only"
LANE_HERMETIC_SOCKET_TARGET = ("fixture.invalid", 12345)
LANE_HERMETIC_PROCESS_ARGV = [LANE_HERMETIC_EXECUTABLES[0], "fixture-argument"]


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


def verify_lane_fixture_reports_all_attempts():
    target = LANE_HERMETIC_SOCKET_TARGET
    argv = LANE_HERMETIC_PROCESS_ARGV
    try:
        with lane_failure_forbid_external_io(cell={"failure": "fixture"}):
            for action in (lambda: socket.create_connection(target), lambda: subprocess.Popen(argv)):
                try:
                    action()
                except RuntimeError:
                    pass
    except RuntimeError as error:
        report = str(error)
        assert "cell={'failure': 'fixture'}" in report
        assert repr(target) in report and repr(argv) in report
        assert "family=" in report.splitlines()[0] and "stack=" in report.splitlines()[0]
        assert "verify_lane_fixture_reports_all_attempts" in report
    else:
        raise AssertionError("Swallowed external IO attempts were not reported")


def verify_lane_fixture_isolates_storm_transport():
    from spendguard.manage.token_operations import storm_route

    with patch.object(storm_route, "route", side_effect=AssertionError("live storm route reached")):
        result = observe_lane_failure_cell(guarded_entry=True, metered_only=True, caller_intent=True)
    assert result["type"] != "AssertionError", result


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
        suite = read_lane_failure_reference(LANE_HERMETIC_SUITE)
        with cache_lane_failure_fixture_model_facts():
            observations = {
                "rows": [observe_lane_failure_traced(row["cell"]) for row in suite["rows"]],
                "numeric": observe_lane_failure_numeric_matrix(observe_lane_failure_cell, suite["header"]["defaults"]),
            }
        Path(sys.argv[2]).write_text(json.dumps(observations, sort_keys=True), encoding="utf-8")
    else:
        verify_lane_fixture_rejects_external_io()
        verify_lane_fixture_reports_all_attempts()
        verify_lane_fixture_isolates_storm_transport()
        verify_lane_suite_contrasting_environments()
        print("PASS: lane suite hermetic across contrasting environments and rejects external IO")
