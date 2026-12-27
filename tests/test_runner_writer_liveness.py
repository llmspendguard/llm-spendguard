"""Regressions for collecting records while detached coverage writers finish."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-runner-writer-liveness-")

import fcntl
import os
from pathlib import Path
import runpy
import signal
import threading
import time

import pytest
import test_runner as runner

from _runner_budget_calibration import runner_budget_scale_from_environment_or_measurement
from scripts.test.chunked_suite import (
    GATE_AMBIENT_TIKTOKEN_CACHE_DIRECTORY,
    GATE_TIKTOKEN_CACHE_DIRECTORY,
    prepare_chunked_tiktoken_cache,
)

# Every wait below follows the measured machine speed (no fixed cap): a busy host
# stretches the runner's subprocess and coverage-writer work the same way the
# yardstick is stretched. A dispatched run inherits the controller's scale from the
# environment; a standalone run measures it here, via the one shared helper.
WRITER_BUDGET_SCALE = runner_budget_scale_from_environment_or_measurement()
WRITER_WAIT_SECONDS = 10.0 * WRITER_BUDGET_SCALE
WRITER_POLL_SECONDS = 0.01
WRITER_COLLECTION_BOUND_SECONDS = 0.5


def await_runner_writer_condition(predicate):
    deadline = time.monotonic() + WRITER_WAIT_SECONDS
    while not predicate():
        if time.monotonic() >= deadline:
            pytest.fail("writer synchronization timed out")
        time.sleep(WRITER_POLL_SECONDS)


def configure_runner_writer_probe(tmp_path, monkeypatch, *, hold, recording=True):
    from scripts.test import test_dependency_recording as recorder
    prepare_chunked_tiktoken_cache(GATE_AMBIENT_TIKTOKEN_CACHE_DIRECTORY or GATE_TIKTOKEN_CACHE_DIRECTORY)
    monkeypatch.setattr(recorder, "DEPENDENCY_REPO_ROOT", tmp_path)
    ready = tmp_path / "writer.ready"
    release = tmp_path / "writer.release"
    pid_path = tmp_path / "writer.pid"
    lock_path = tmp_path / "writer.lock"
    marker = tmp_path / "writer_completed.py"
    marker.write_text("WRITER_COMPLETED = True\n")
    worker = tmp_path / "writer.py"
    worker.write_text(
        "import fcntl, os, pathlib, runpy, time\n"
        f"lock = open({str(lock_path)!r}, 'w'); fcntl.flock(lock, fcntl.LOCK_EX)\n"
        f"pathlib.Path({str(pid_path)!r}).write_text(str(os.getpid()))\n"
        f"pathlib.Path({str(ready)!r}).touch()\n"
        f"while not pathlib.Path({str(release)!r}).exists(): time.sleep({WRITER_POLL_SECONDS!r})\n"
        f"runpy.run_path({str(marker)!r})\n"
    )
    script = tmp_path / "launcher.py"
    script.write_text(
        "import pathlib, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, {str(worker)!r}], start_new_session=True, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"while not pathlib.Path({str(ready)!r}).exists(): time.sleep({WRITER_POLL_SECONDS!r})\n"
    )
    monkeypatch.setattr(runner, "REPO", str(tmp_path))
    monkeypatch.setattr(runner, "COVERAGE", True)
    monkeypatch.setattr(runner, "SCRIPTS", [str(script)])
    if recording:
        monkeypatch.setenv(runner.RUNNER_DEPENDENCY_MAP_ENV, str(tmp_path / "map"))
    else:
        monkeypatch.delenv(runner.RUNNER_DEPENDENCY_MAP_ENV, raising=False)
        config = tmp_path / "coverage.ini"
        config.write_text(f"[run]\nparallel = true\nbranch = true\nsource = {tmp_path}\n"
                          f"data_file = ${{{recorder.DEPENDENCY_COVERAGE_DATA_ENV}?}}\n")
        monkeypatch.setattr(runner, "RCFILE", str(config))
        monkeypatch.setenv("COVERAGE_PROCESS_START", str(config))
    if hold:
        monkeypatch.setattr(runner, "RUNNER_TIMEOUT_PIPE_COLLECTION_S", WRITER_COLLECTION_BOUND_SECONDS)
    return script, release, pid_path, marker


def stop_runner_writer(pid_path, lock_path):
    if not pid_path.exists():
        return
    try:
        os.kill(int(pid_path.read_text()), signal.SIGKILL)
    except ProcessLookupError:
        return
    def released():
        with lock_path.open("rb") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        return True
    await_runner_writer_condition(released)


@pytest.mark.parametrize("recording", [False, True])
def test_runner_waits_for_detached_coverage_writer(tmp_path, monkeypatch, recording):
    script, release, pid_path, marker = configure_runner_writer_probe(tmp_path, monkeypatch, hold=False, recording=recording)
    errors = []
    def execute():
        try:
            runner.test_script(str(script), WRITER_BUDGET_SCALE)
        except BaseException as error:
            errors.append(error)
    thread = threading.Thread(target=execute)
    thread.start()
    try:
        await_runner_writer_condition(pid_path.exists)
        # The writer's release is under test control; a finished runner here is premature.
        thread.join(timeout=WRITER_COLLECTION_BOUND_SECONDS)
        assert thread.is_alive(), "runner collected before the detached writer exited"
        release.touch()
        thread.join(timeout=WRITER_WAIT_SECONDS)
        assert not thread.is_alive()
        assert not errors, errors
        import coverage
        measured = set()
        for path in tmp_path.glob(".coverage.*"):
            data = coverage.CoverageData(basename=str(path))
            data.read()
            assert not data.measured_files() or data.has_arcs(), f"coverage partial lacks branch arcs: {path}"
            measured.update(data.measured_files())
        assert str(marker) in measured
    finally:
        release.touch()
        thread.join(timeout=WRITER_WAIT_SECONDS)
        if thread.is_alive():
            stop_runner_writer(pid_path, tmp_path / "writer.lock")


@pytest.mark.parametrize("recording", [False, True])
def test_runner_reports_surviving_coverage_writer(tmp_path, monkeypatch, capsys, recording):
    script, release, pid_path, _ = configure_runner_writer_probe(tmp_path, monkeypatch, hold=True, recording=recording)
    try:
        runner.test_script(str(script), WRITER_BUDGET_SCALE)
        output = capsys.readouterr().out.lower()
        assert script.name in output and pid_path.read_text() in output
        assert "writer" in output and "gap" in output and "1" in output
        assert not any(pid_path.read_text() in path.name for path in tmp_path.glob(".coverage.*")), (
            "coverage copied while its writer was alive")
    finally:
        stop_runner_writer(pid_path, tmp_path / "writer.lock")


@pytest.mark.parametrize("recording", [False, True])
def test_runner_reports_vanished_coverage_file(tmp_path, monkeypatch, capsys, recording):
    script, release, _, _ = configure_runner_writer_probe(tmp_path, monkeypatch, hold=False, recording=recording)
    release.touch()
    original_copy = runner.shutil.copyfile
    vanished = []
    def vanish_before_copy(source, destination, *args, **kwargs):
        vanished.append(Path(source).name)
        Path(source).unlink()
        return original_copy(source, destination, *args, **kwargs)
    monkeypatch.setattr(runner.shutil, "copyfile", vanish_before_copy)
    runner.test_script(str(script), WRITER_BUDGET_SCALE)
    output = capsys.readouterr().out.lower()
    assert vanished and all(name.lower() in output for name in vanished)
    assert "gap" in output and str(len(vanished)) in output


def test_runner_writer_nested_pytest_clears_shard_controls(tmp_path, monkeypatch):
    shard_index = runner.conftest.GATE_SHARD_INDEX_ENV
    dependency_map = runner.RUNNER_DEPENDENCY_MAP_ENV
    selection = runner.RUNNER_SELECTION_ENV
    monkeypatch.setenv(shard_index, str(runner.conftest.GATE_SHARD_FIRST_INDEX))
    monkeypatch.setenv(dependency_map, str(tmp_path / "dependency-map"))
    monkeypatch.setenv(selection, str(tmp_path / "selection"))
    observed = {}
    def capture_nested_pytest(arguments):
        observed.update({key: os.environ.get(key) for key in (shard_index, dependency_map, selection)})
        return 0
    monkeypatch.setattr(pytest, "main", capture_nested_pytest)
    with pytest.raises(SystemExit) as exited:
        runpy.run_path(__file__, run_name="__main__")
    assert exited.value.code == 0
    assert observed == {shard_index: None, dependency_map: None, selection: None}


if __name__ == "__main__":
    for control in (runner.conftest.GATE_SHARD_INDEX_ENV, runner.RUNNER_DEPENDENCY_MAP_ENV,
                    runner.RUNNER_SELECTION_ENV):
        os.environ.pop(control, None)
    writer_tests = (test_runner_waits_for_detached_coverage_writer,
                    test_runner_reports_surviving_coverage_writer,
                    test_runner_reports_vanished_coverage_file,
                    test_runner_writer_nested_pytest_clears_shard_controls)
    for writer_test in writer_tests:
        setattr(runner, writer_test.__name__, writer_test)
    raise SystemExit(pytest.main([f"{runner.__file__}::{writer_test.__name__}" for writer_test in writer_tests]))
