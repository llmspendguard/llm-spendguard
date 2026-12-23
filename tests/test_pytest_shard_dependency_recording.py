"""A shard publishes complete dependency records while collecting coverage."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-pytest-shard-dependencies-")

import json
import io
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import test_runner as shard_pytest_runner
from _runner_budget_calibration import runner_budget_scale_from_environment_or_measurement
from scripts.test import test_dependency_recording as shard_recording

PYTEST_SHARD_ROOT = Path(__file__).resolve().parent.parent
PYTEST_SHARD_SAMPLE = "tests/test_dependency_dynamic_code_scope.py"
PYTEST_SHARD_MAP_ENV = "SPENDGUARD_TEST_SHARD_DEPENDENCY_MAP"
PYTEST_SHARD_SELECTION_ENV = "SPENDGUARD_TEST_SELECTION_FILE"
PYTEST_SHARD_TIMEOUT_S = 2
PYTEST_SHARD_READINESS_POLL_S = 0.01
PYTEST_SHARD_NESTED_TIMEOUT_S = shard_pytest_runner.RUNNER_SUBPROCESS_TIMEOUT_S
PYTEST_SHARD_PIPE_COLLECTION_STRESS_SCALE = 4.0


def test_package_coverage_ignores_nonpackage_and_missing_sources():
    from coverage import Coverage

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package_file = root / "src" / "spendguard" / "gate.py"
        script_file = root / "scripts" / "gate.py"
        for source in (package_file, script_file):
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("value = 1\n")
        coverage = Coverage(config_file=str(PYTEST_SHARD_ROOT / ".coveragerc"), data_file=None)
        coverage.get_data().add_lines({str(package_file): {1}, str(script_file): {1}, str(root / "gone.md"): {1}})
        report = io.StringIO()
        coverage.report(file=report)
        assert str(package_file) in report.getvalue()
        assert str(script_file) not in report.getvalue()
        workflow = (PYTEST_SHARD_ROOT / ".github" / "workflows" / "ci.yml").read_text()
        core_command = next(line.strip() for line in workflow.splitlines()
                            if line.strip().startswith("coverage report --fail-under=78"))
        core_include = next(arg.partition("=")[2] for arg in shlex.split(core_command)
                            if arg.startswith("--include="))
        core_report = io.StringIO()
        coverage.report(file=core_report, include=core_include.split(","))
        assert str(package_file) in core_report.getvalue()
        assert str(script_file) not in core_report.getvalue()


def test_pytest_runner_without_recording_uses_subprocess_boundary():
    """Unrecorded runs retain the subprocess boundary used by isolation tests."""
    result = SimpleNamespace(returncode=0, stdout="", stderr="")
    with patch.dict(os.environ, {PYTEST_SHARD_MAP_ENV: ""}), \
            patch.object(shard_pytest_runner, "run_runner_subprocess", return_value=(result, os.getpid())) as run_child:
        shard_pytest_runner.test_script(__file__, shard_pytest_runner.MIN_RUNNER_SCALE)
    assert any(__file__ in call.args[0] for call in run_child.call_args_list)


def test_pytest_worker_reuses_source_scopes_between_recorded_scripts():
    child = MagicMock(pid=os.getpid(), returncode=0)
    child.communicate.return_value = ("", "")
    with tempfile.TemporaryDirectory() as directory, \
            patch.dict(os.environ, {PYTEST_SHARD_MAP_ENV: str(Path(directory) / "map.json")}), \
            patch.object(shard_pytest_runner, "SCRIPTS", [__file__]), \
            patch.object(shard_pytest_runner.subprocess, "Popen", return_value=child), \
            patch.object(shard_recording, "merge_dependency_process_records", return_value={}) as merge:
        shard_pytest_runner.test_script(__file__, shard_pytest_runner.MIN_RUNNER_SCALE)
        shard_pytest_runner.test_script(__file__, shard_pytest_runner.MIN_RUNNER_SCALE)
    first, second = merge.call_args_list
    cache = first.kwargs["source_scope_cache"]
    assert isinstance(cache, dict)
    assert second.kwargs["source_scope_cache"] is cache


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
            timeout=PYTEST_SHARD_NESTED_TIMEOUT_S * runner_budget_scale_from_environment_or_measurement(),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert output.exists(), "pytest shard did not publish its dependency map"
        records = json.loads(output.read_text())["tests"]
        assert set(records) == {PYTEST_SHARD_SAMPLE}
        assert records[PYTEST_SHARD_SAMPLE]["complete"]


@pytest.mark.parametrize("recording", [False, True])
def test_recording_timeout_reaps_descendant_holding_pipes(recording):
    budget_scale = runner_budget_scale_from_environment_or_measurement()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        script = root / "child.py"
        marker = root / "descendant-started"
        reaped_marker = root / "descendant-reaped"
        descendant = (
            "import json, os, pathlib, signal\n"
            "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
            f"marker = pathlib.Path({str(marker)!r})\n"
            "temporary = marker.with_suffix('.tmp')\n"
            "temporary.write_text(json.dumps([os.getpid(), os.getpgrp()]))\n"
            "temporary.replace(marker)\n"
            "signal.pause()\n"
        )
        script.write_text(
            "import pathlib, signal, subprocess, sys\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"subprocess.Popen([sys.executable, '-c', {descendant!r}]).wait()\n"
            f"pathlib.Path({str(reaped_marker)!r}).touch()\n"
            "signal.pause()\n"
        )
        real_communicate = subprocess.Popen.communicate
        readiness_observed = False
        escalation_requested = False
        owned_process = None

        def communicate_after_shard_descendant_ready(process, *args, **kwargs):
            nonlocal readiness_observed, escalation_requested, owned_process
            if isinstance(process.args, list) and process.args[-1] == str(script):
                owned_process = process
                if not readiness_observed:
                    deadline = time.monotonic() + PYTEST_SHARD_NESTED_TIMEOUT_S * budget_scale
                    while not marker.exists():
                        assert process.poll() is None, "runner exited before descendant became ready"
                        assert time.monotonic() < deadline, f"descendant not ready: returncode={process.poll()}"
                        time.sleep(PYTEST_SHARD_READINESS_POLL_S)
                    readiness_observed = True
                elif not escalation_requested:
                    deadline = time.monotonic() + PYTEST_SHARD_NESTED_TIMEOUT_S * budget_scale
                    while not reaped_marker.exists():
                        assert process.poll() is None, "runner exited before reaping the descendant"
                        assert time.monotonic() < deadline, f"descendant not reaped: returncode={process.poll()}"
                        time.sleep(PYTEST_SHARD_READINESS_POLL_S)
                    escalation_requested = True
                    raise subprocess.TimeoutExpired(process.args, kwargs["timeout"])
            return real_communicate(process, *args, **kwargs)

        env = {PYTEST_SHARD_MAP_ENV: str(root / "map.json") if recording else ""}
        try:
            with patch.dict(os.environ, env), \
                    patch.object(shard_pytest_runner, "SCRIPTS", [str(script)]), \
                    patch.object(shard_pytest_runner, "RUNNER_SUBPROCESS_TIMEOUT_S", PYTEST_SHARD_TIMEOUT_S), \
                    patch.object(subprocess.Popen, "communicate", communicate_after_shard_descendant_ready), \
                    patch.object(shard_pytest_runner.os, "killpg", wraps=os.killpg) as kill_group:
                with pytest.raises(AssertionError, match="timed out"):
                    shard_pytest_runner.test_script(str(script), budget_scale)
        finally:
            if owned_process is not None and owned_process.poll() is None:
                try:
                    os.killpg(owned_process.pid, shard_pytest_runner.signal.SIGKILL)
                except ProcessLookupError:
                    pass
                owned_process.communicate(timeout=PYTEST_SHARD_TIMEOUT_S * budget_scale)
        descendant_pid, descendant_group = json.loads(marker.read_text())
        assert descendant_pid != descendant_group
        assert [entry.args[1] for entry in kill_group.call_args_list] == [
            shard_pytest_runner.signal.SIGTERM, shard_pytest_runner.signal.SIGKILL]
        assert all(entry.args[0] == descendant_group for entry in kill_group.call_args_list)
        try:
            os.killpg(descendant_group, 0)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Some sandboxes deny group probes after exit. These are the only two group members:
            # the child reaped the descendant and communicate reaped the group leader.
            for pid in (descendant_pid, descendant_group):
                with pytest.raises(ProcessLookupError):
                    os.getpgid(pid)
        else:
            pytest.fail("the descendant process group survived the timeout")


def test_recording_timeout_bounds_pipe_collection():
    child = MagicMock(pid=os.getpid())
    child.communicate.side_effect = subprocess.TimeoutExpired("child", PYTEST_SHARD_TIMEOUT_S)
    with tempfile.TemporaryDirectory() as directory, \
            patch.dict(os.environ, {PYTEST_SHARD_MAP_ENV: str(Path(directory) / "map.json")}), \
            patch.object(shard_pytest_runner, "SCRIPTS", [__file__]), \
            patch.object(shard_pytest_runner, "_child_env", return_value=os.environ.copy()), \
            patch.object(shard_pytest_runner.subprocess, "Popen", return_value=child), \
            patch.object(shard_pytest_runner.os, "killpg"):
        with pytest.raises(AssertionError, match="timed out"):
            shard_pytest_runner.test_script(__file__, PYTEST_SHARD_PIPE_COLLECTION_STRESS_SCALE)
    assert child.communicate.call_args_list[-1].kwargs["timeout"] == (
        shard_pytest_runner.RUNNER_TIMEOUT_PIPE_COLLECTION_S * PYTEST_SHARD_PIPE_COLLECTION_STRESS_SCALE)
    child.stdout.close.assert_called_once()
    child.stderr.close.assert_called_once()


if __name__ == "__main__":
    test_package_coverage_ignores_nonpackage_and_missing_sources()
    test_pytest_runner_without_recording_uses_subprocess_boundary()
    test_pytest_worker_reuses_source_scopes_between_recorded_scripts()
    test_pytest_shard_records_selected_scripts_with_coverage()
    for recording in (False, True):
        test_recording_timeout_reaps_descendant_holding_pipes(recording)
    test_recording_timeout_bounds_pipe_collection()
    print("pytest shard dependency recording: PASS")
