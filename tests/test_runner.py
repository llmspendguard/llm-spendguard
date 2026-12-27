"""pytest entry point — runs every test_*.py script as an isolated subprocess.

The suite is written as standalone scripts (some self-isolate via os.execv); running each as a
subprocess with its own temp SPENDGUARD_HOME keeps them working under `pytest` without rewriting them,
and guarantees none touch the real ~/.spendguard. `pytest` from the repo root runs the whole suite.
"""
import os
import sys
import glob
import fcntl
import hashlib
import json
import time
import tempfile
import subprocess
import math
import pathlib
import shutil
import signal
import select
from datetime import datetime, timezone

import conftest

from _real_registry_guard import assert_no_home_fleet_registry
from _runner_script_verdict import runner_script_failed

import pytest

from _runner_budget_calibration import (
    MIN_RUNNER_SCALE,
    RUNNER_YARDSTICK_BASELINE_S,  # noqa: F401 - public calibration test seam
    RUNNER_YARDSTICK_ITERATIONS,  # noqa: F401 - public calibration test seam
    RunnerBudgetCalibrationError,
    measure_isolated_runner_budget_scale,
    runner_budget_cpu_yardstick,  # noqa: F401 - public calibration test seam
)

# Reference-machine seconds; runner compute calibration scales this tight budget.
FILE_BUDGET_S = 120
RUNNER_SUBPROCESS_TIMEOUT_S = 600
RUNNER_TIMEOUT_PIPE_COLLECTION_S = 5
RUNNER_WRITER_POLL_S = 0.01
RUNNER_ORDINARY_FILE_MULTIPLIER = 1.0
# Perf tier: unchanged full-ledger containment proof (120k+ rows). Coverage
# -n auto measured 176.465s versus 92.029s focused (1.918x contention).
# Controller CPU calibration precedes worker contention; retain a reviewed 2x
# workload multiplier, never an absolute seconds exception or global relaxation.
RECONCILE_CONTAINMENT_BUDGET_MULTIPLIER = 2.0
REVIEWED_FILE_BUDGET_MULTIPLIERS = {
    "test_reconcile_read_containment.py": RECONCILE_CONTAINMENT_BUDGET_MULTIPLIER,
}


def measure_runner_budget_scale():
    """Measure once on the controller before dispatching test workers."""
    yardstick_elapsed, measured_scale = measure_isolated_runner_budget_scale()
    print(f"runner calibration: yardstick={yardstick_elapsed:.6f}s scale={measured_scale:.3f} "
          f"effective_budget={FILE_BUDGET_S * measured_scale:.3f}s")
    return measured_scale

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
from scripts.test.chunked_suite import (  # noqa: E402
    CHUNKED_NODEID_TEMPLATE,
    GATE_RUNNER_TMPDIR_BASE_ENV,
    GATE_SHORT_TMPDIR_BASE,
    RUNNER_COMPRESSED_READ_AUDIT_NAME,
    _child_env,
    host_test_subprocess_slot,
    set_host_test_slot_environment,
    validate_gate_broker_socket_path_capacity,
    prepare_chunked_tiktoken_cache,
    GATE_TIKTOKEN_CACHE_ENV_NAME,
)

RUNNER_SCRATCH_HOME_PREFIX = "sg-pytest-"
RUNNER_SCRATCH_TMPDIR_PREFIX = "sg-pytest-tmp-"
RUNNER_SCRATCH_PREFIXES = (RUNNER_SCRATCH_HOME_PREFIX, RUNNER_SCRATCH_TMPDIR_PREFIX)
DELIBERATE_TEMP_LEAK_DIRECTORY_NAME = "deliberate-tempdir-leak"
SCRIPTS = sorted(
    f for f in glob.glob(os.path.join(HERE, "test_*.py"))
    if os.path.basename(f) != "test_runner.py"
)

RUNNER_DEPENDENCY_MAP_ENV = "SPENDGUARD_TEST_SHARD_DEPENDENCY_MAP"
RUNNER_SELECTION_ENV = "SPENDGUARD_TEST_SELECTION_FILE"
RUNNER_DEPENDENCY_STARTUP_MODULE = "spendguard_test_dependency_startup"
RUNNER_DEPENDENCY_RECORDER_PATH = pathlib.Path(REPO) / "scripts" / "test" / "test_dependency_recording.py"
RUNNER_DEPENDENCY_SOURCE_SCOPE_CACHE = {}
if os.environ.get(RUNNER_SELECTION_ENV):
    selection = json.loads(pathlib.Path(os.environ[RUNNER_SELECTION_ENV]).read_text())
    selected_paths = set(selection["tests"])
    available_paths = {os.path.relpath(path, REPO) for path in SCRIPTS}
    if not selected_paths <= available_paths or not selected_paths:
        raise RuntimeError("selection contains missing tests or is empty")
    SCRIPTS = [path for path in SCRIPTS if os.path.relpath(path, REPO) in selected_paths]

# Optional coverage: SPENDGUARD_COVERAGE=1 measures each subprocess-isolated script. After pytest:
# coverage combine && coverage report. We use coverage's distribution startup hook rather than `coverage run` so
# code imported DURING interpreter startup is counted too.
COVERAGE_ENABLED = "1"
COVERAGE = os.environ.get("SPENDGUARD_COVERAGE") == COVERAGE_ENABLED
RCFILE = os.path.join(REPO, ".coveragerc")
RUNNER_DURATION_DIRECTORY_ENV = "SPENDGUARD_GATE_DURATION_DIRECTORY"
RUNNER_DURATION_RECORD_SUFFIX = ".json"


def runner_has_verified_dependency_recorder(env):
    """Preserve coverage only when this process actually started the repository recorder."""
    recorder = sys.modules.get(RUNNER_DEPENDENCY_STARTUP_MODULE)
    coverage_module = sys.modules.get("coverage")
    active_coverage = coverage_module.Coverage.current() if coverage_module is not None else None
    if recorder is None or active_coverage is None:
        return False
    config_path = RUNNER_DEPENDENCY_RECORDER_PATH.with_name(recorder.DEPENDENCY_COVERAGE_CONFIG_NAME)
    return (
        pathlib.Path(recorder.__file__).resolve() == RUNNER_DEPENDENCY_RECORDER_PATH.resolve()
        and active_coverage.config.config_file is not None
        and pathlib.Path(active_coverage.config.config_file).resolve() == config_path.resolve()
        and env.get("COVERAGE_PROCESS_START") == str(config_path)
        and env.get(recorder.DEPENDENCY_COVERAGE_CONFIG_ENV) == str(config_path)
        and bool(env.get(recorder.DEPENDENCY_PROCESS_DIR_ENV))
        and bool(env.get(recorder.DEPENDENCY_COVERAGE_DATA_ENV))
    )


def write_runner_duration_record(script, seconds):
    """Publish one independent observation per test, safe across xdist workers."""
    directory = os.environ.get(RUNNER_DURATION_DIRECTORY_ENV)
    if not directory:
        return
    target_directory = pathlib.Path(directory)
    target_directory.mkdir(parents=True, exist_ok=True)
    name = os.path.basename(script)
    record = {"nodeid": CHUNKED_NODEID_TEMPLATE.format(name), "seconds": seconds,
              "observed_at": datetime.now(timezone.utc).isoformat()}
    with tempfile.NamedTemporaryFile(mode="w", dir=target_directory, delete=False) as stream:
        temporary_path = stream.name
        try:
            json.dump(record, stream)
            stream.write("\n")
        except BaseException:
            os.unlink(temporary_path)
            raise
    try:
        os.replace(temporary_path, target_directory / (name + RUNNER_DURATION_RECORD_SUFFIX))
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)


def run_runner_subprocess(cmd, env, slot_fds, timeout, budget_scale):
    """Run an isolated script and bound collection even when descendants retain pipes."""
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               env=env, cwd=REPO, pass_fds=slot_fds, start_new_session=True)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as initial_timeout:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            stdout, stderr = process.communicate(timeout=RUNNER_TIMEOUT_PIPE_COLLECTION_S * budget_scale)
        except subprocess.TimeoutExpired as termination_timeout:
            stdout, stderr = termination_timeout.output, termination_timeout.stderr
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            stdout, stderr = process.communicate(timeout=RUNNER_TIMEOUT_PIPE_COLLECTION_S * budget_scale)
        except subprocess.TimeoutExpired as collection_timeout:
            stdout, stderr = collection_timeout.output, collection_timeout.stderr
            process.stdout.close()
            process.stderr.close()
            process.poll()
        def timeout_text(value):
            return value.decode(errors="replace") if isinstance(value, bytes) else (value or "")
        raise AssertionError(
            f"{os.path.basename(cmd[-1])} timed out after {timeout}s\n"
            f"stdout:\n{timeout_text(stdout or initial_timeout.output)}\n"
            f"stderr:\n{timeout_text(stderr or initial_timeout.stderr)}"
        ) from initial_timeout
    return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr), process.pid


def await_runner_record_writers(directory, budget_scale):
    """Wait for writer-held locks and report any still held at the collection bound."""
    from scripts.test.test_dependency_recording import DEPENDENCY_WRITER_LIVENESS_PREFIX

    deadline = time.monotonic() + RUNNER_TIMEOUT_PIPE_COLLECTION_S * budget_scale
    while True:
        locked = []
        observed = set(directory.glob(DEPENDENCY_WRITER_LIVENESS_PREFIX + '*'))
        for path in sorted(observed):
            try:
                with path.open('rb') as stream:
                    try:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        locked.append(path)
            except FileNotFoundError:
                continue
        if (not locked and observed == set(directory.glob(DEPENDENCY_WRITER_LIVENESS_PREFIX + '*'))
                or time.monotonic() >= deadline):
            return locked
        time.sleep(min(RUNNER_WRITER_POLL_S, max(0, deadline - time.monotonic())))


@pytest.mark.parametrize("script", SCRIPTS, ids=[os.path.basename(s) for s in SCRIPTS])
def test_script(script, runner_budget_scale):
    if not math.isfinite(runner_budget_scale) or runner_budget_scale < MIN_RUNNER_SCALE:
        raise RunnerBudgetCalibrationError(f"invalid runner scale: {runner_budget_scale!r}")
    scratch_home = tempfile.mkdtemp(prefix=RUNNER_SCRATCH_HOME_PREFIX, dir=GATE_SHORT_TMPDIR_BASE)
    scratch_tmpdir = None
    try:
        scratch_tmpdir = tempfile.mkdtemp(prefix=RUNNER_SCRATCH_TMPDIR_PREFIX, dir=GATE_SHORT_TMPDIR_BASE)
        validate_gate_broker_socket_path_capacity(scratch_home, scratch_tmpdir)
        env = _child_env(scratch_home, scratch_tmpdir, runner_budget_scale)
        inherited_coverage = env.get("COVERAGE_PROCESS_START")
        if (COVERAGE and inherited_coverage
                and pathlib.Path(inherited_coverage).resolve() != pathlib.Path(RCFILE).resolve()
                and not runner_has_verified_dependency_recorder(env)):
            raise RuntimeError(f"conflicting COVERAGE_PROCESS_START: {inherited_coverage}")
        # Only the pytest controller owns the shard output; nested pytest sessions
        # inside a test script must not attempt to initialize the same directory.
        env.pop(RUNNER_DEPENDENCY_MAP_ENV, None)
        audit_path = pathlib.Path(scratch_tmpdir) / RUNNER_COMPRESSED_READ_AUDIT_NAME
        map_output = os.environ.get(RUNNER_DEPENDENCY_MAP_ENV) if script in SCRIPTS else None
        record_dir = None
        if map_output:
            from scripts.test.test_dependency_recording import dependency_recording_environment
            test_key = os.path.relpath(script, REPO)
            record_dir = pathlib.Path(map_output + ".records") / hashlib.sha256(os.fsencode(test_key)).hexdigest()
            env = dependency_recording_environment(env, record_dir)
        if COVERAGE and not map_output and not runner_has_verified_dependency_recorder(env):
            from scripts.test.test_dependency_recording import dependency_recording_environment
            record_dir = pathlib.Path(scratch_tmpdir) / 'coverage-writers'
            env = dependency_recording_environment(env, record_dir)
            env["COVERAGE_PROCESS_START"] = RCFILE
        cmd = [sys.executable, script]
        with host_test_subprocess_slot(script) as (slot_fds, slot_name):
            set_host_test_slot_environment(env, slot_fds, slot_name)
            t0 = time.monotonic()
            r, process_pid = run_runner_subprocess(
                cmd, env, slot_fds, RUNNER_SUBPROCESS_TIMEOUT_S * runner_budget_scale, runner_budget_scale)
            took = time.monotonic() - t0
            if record_dir is not None:
                from scripts.test.test_dependency_recording import (
                    DEPENDENCY_WRITER_LIVENESS_PREFIX, dependency_add_reason, merge_dependency_process_records,
                )
                locked_writers = await_runner_record_writers(record_dir, runner_budget_scale)
                record = None
                if map_output:
                    if locked_writers:
                        record = {'paths': [], 'opened_paths': [], 'units': {}, 'complete': False,
                                  'reasons': [], 'reason_details': [], 'non_python_launches': 0}
                    else:
                        record = merge_dependency_process_records(
                            record_dir, process_pid, source_scope_cache=RUNNER_DEPENDENCY_SOURCE_SCOPE_CACHE)
                for writer in locked_writers:
                    pid = writer.name.removeprefix(DEPENDENCY_WRITER_LIVENESS_PREFIX).partition('-')[0]
                    message = (f"{os.path.basename(script)}: writer pid {pid} remains alive; "
                               f"writer gap count={len(locked_writers)}")
                    print(message)
                    if record is not None:
                        dependency_add_reason(record['reasons'], record['reason_details'], 'live writer', message,
                                              {'pid': pid, 'count': len(locked_writers)})
                        record['complete'] = False
                if COVERAGE:
                    for data_file in record_dir.glob(".coverage.*"):
                        if locked_writers:
                            print(f"{os.path.basename(script)}: coverage gap {data_file.name}: live writer")
                            continue
                        try:
                            shutil.copyfile(data_file, pathlib.Path(REPO) / data_file.name)
                        except FileNotFoundError:
                            message = f"{os.path.basename(script)}: vanished coverage gap {data_file.name} count=1"
                            print(message)
                            if record is not None:
                                dependency_add_reason(record['reasons'], record['reason_details'],
                                                      'vanished coverage file', message)
                                record['complete'] = False
                if record is not None:
                    (record_dir / "result.json").write_text(json.dumps({test_key: record}, sort_keys=True))
            write_runner_duration_record(script, took)
        compressed_read_violations = audit_path.read_text() if audit_path.exists() else ""
    finally:
        try:
            assert_no_home_fleet_registry(scratch_home)
        finally:
            shutil.rmtree(scratch_home, ignore_errors=True)
            if scratch_tmpdir is not None:
                shutil.rmtree(scratch_tmpdir, ignore_errors=True)
    out = r.stdout + r.stderr
    assert not compressed_read_violations, f"compressed reads outside accessor:\n{compressed_read_violations}"
    assert not runner_script_failed(r.returncode, r.stdout), (
        f"{os.path.basename(script)} "
        f"{'exited ' + str(r.returncode) if r.returncode else 'reported a failure'}\n{out}")
    # PER-FILE TIME BUDGET — the standing gate from incident #25: one file silently spent 213s on live
    # provider billing for weeks because slow ≠ red. Every run measures every file as a byproduct (no
    # separate profiler to remember to run); a hog now FAILS the suite the day it appears. Genuinely
    # heavy files receive the same measured compute scaling as every ordinary file.
    file_budget_multiplier = REVIEWED_FILE_BUDGET_MULTIPLIERS.get(
        os.path.basename(script), RUNNER_ORDINARY_FILE_MULTIPLIER)
    file_budget_s = FILE_BUDGET_S * runner_budget_scale * file_budget_multiplier
    print(f"file budget: {os.path.basename(script)} elapsed={took:.3f}s effective_budget={file_budget_s:.3f}s")
    assert took <= file_budget_s, (
        f"{os.path.basename(script)} took {took:.1f}s (> {file_budget_s}s budget) — a sleep, live network "
        f"call, or runaway loop is hiding in an 'offline' test. Profile it: time python {script}")


def test_runner_subprocess_scratch_has_no_net_growth(runner_budget_scale, monkeypatch):
    """A nested runner ignores the controller shard and removes its own scratch."""
    monkeypatch.setenv(conftest.GATE_SHARD_INDEX_ENV, str(conftest.GATE_SHARD_FIRST_INDEX - 1))
    owned_scratch = []
    original_mkdtemp = tempfile.mkdtemp

    def track_runner_scratch_mkdtemp(*args, **kwargs):
        path = original_mkdtemp(*args, **kwargs)
        if kwargs.get("prefix") in RUNNER_SCRATCH_PREFIXES:
            owned_scratch.append(path)
        return path

    monkeypatch.setattr(tempfile, "mkdtemp", track_runner_scratch_mkdtemp)
    test_script(__file__, runner_budget_scale)
    assert owned_scratch, "runner did not allocate scratch"
    survivors = [path for path in owned_scratch if pathlib.Path(path).exists()]
    assert not survivors, f"runner subprocess scratch survived result collection: {survivors!r}"


def test_session_temp_leak_guard_rejects_deliberate_directory(tmp_path):
    """Mutation proof: a surviving directory must make the session guard fail."""
    initial_entries = {entry.name for entry in tmp_path.iterdir()}
    deliberate_leak = tmp_path / DELIBERATE_TEMP_LEAK_DIRECTORY_NAME
    deliberate_leak.mkdir()
    try:
        with pytest.raises(pytest.fail.Exception, match="session leaked spendguard-owned temporary entries"):
            conftest.assert_no_new_owned_temp_entries(initial_entries, tmp_path)
    finally:
        deliberate_leak.rmdir()


@pytest.mark.parametrize("recording", [False, True])
@pytest.mark.parametrize("detached", [False, True])
def test_runner_timeout_bounds_pipe_holding_descendant(tmp_path, recording, detached, runner_budget_scale, request):
    """A descendant retaining both pipes cannot prevent a bounded timeout report."""
    # Reference-machine seconds for the nested runner's own timeout: the child driver
    # stretches it by the measured machine speed itself, never a fixed scale.
    budget = 0.5
    watchdog = FILE_BUDGET_S * runner_budget_scale
    readiness_poll_interval = 0.01
    probe = tmp_path / "timeout_probe.py"
    pid_file = tmp_path / "probe.pid"
    ready_file = tmp_path / "probe.ready"
    descendant_pid_file = tmp_path / "descendant.pid"
    group_signal_file = tmp_path / "group-signals"
    pipe_check_file = tmp_path / "descendant-pipes"
    release_fifo = tmp_path / "release.fifo"
    release_fifo_path = str(release_fifo)
    cache_directory = tmp_path / "tiktoken-cache"
    inherited_cache = os.environ.get(GATE_TIKTOKEN_CACHE_ENV_NAME)
    if inherited_cache and pathlib.Path(inherited_cache).is_dir():
        shutil.copytree(inherited_cache, cache_directory)
    prepare_chunked_tiktoken_cache(cache_directory)
    os.mkfifo(release_fifo)
    os.mkfifo(pipe_check_file)
    # Opening both ends here lets the child block on read without a startup race.
    release_reader = os.open(release_fifo, os.O_RDONLY | os.O_NONBLOCK)
    release_writer = os.open(release_fifo, os.O_WRONLY | os.O_NONBLOCK)
    child = None
    stack_reader = None

    def cleanup_timeout_probe_resources():
        os.close(release_writer)
        os.close(release_reader)
        if stack_reader is not None:
            os.close(stack_reader)
        if child is not None and child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
        if descendant_pid_file.exists():
            try:
                os.kill(int(descendant_pid_file.read_text().split()[0]), signal.SIGKILL)
            except ProcessLookupError:
                pass

    request.addfinalizer(cleanup_timeout_probe_resources)
    descendant = (
        "import os, pathlib, stat\n"
        f"with open({release_fifo_path!r}, 'rb', buffering=0) as release:\n"
        f"    pathlib.Path({str(descendant_pid_file)!r}).write_text(f'{{os.getpid()}} {{os.getpgrp()}}')\n"
        "    if release.read(1):\n"
        "        pipes = (stat.S_ISFIFO(os.fstat(1).st_mode), stat.S_ISFIFO(os.fstat(2).st_mode))\n"
        f"        with open({str(pipe_check_file)!r}, 'w') as result: result.write(repr(pipes))\n"
    )
    probe.write_text(
        "import os, pathlib, signal, subprocess, sys, time\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(f'{{os.getpid()}} {{os.getpgrp()}}')\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"subprocess.Popen([sys.executable, '-c', {descendant!r}], start_new_session={detached!r})\n"
        f"while not pathlib.Path({str(descendant_pid_file)!r}).exists(): time.sleep({readiness_poll_interval})\n"
        "print('timeout stdout marker', flush=True)\n"
        "print('timeout stderr marker', file=sys.stderr, flush=True)\n"
        f"pathlib.Path({str(ready_file)!r}).touch()\n"
        "signal.pause()\n"
    )
    driver = (
        "import faulthandler, os, pathlib, signal, subprocess, sys, time\n"
        "def dump_timeout_driver_stack(signum, frame):\n"
        "    faulthandler.dump_traceback(file=sys.stderr, all_threads=True)\n"
        "    os.write(int(sys.argv[8]), b'x')\n"
        "signal.signal(signal.SIGUSR1, dump_timeout_driver_stack)\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import test_runner as runner\n"
        "from _runner_budget_calibration import runner_budget_scale_from_environment_or_measurement\n"
        "original_communicate = subprocess.Popen.communicate\n"
        "original_killpg = os.killpg\n"
        "def record_timeout_group_signal(group, sent_signal):\n"
        "    original_killpg(group, sent_signal)\n"
        "    with open(sys.argv[9], 'a') as record: record.write(f'{group} {sent_signal}\\n')\n"
        "os.killpg = record_timeout_group_signal\n"
        "def communicate_after_probe_ready(process, *args, **kwargs):\n"
        "    if isinstance(process.args, list) and process.args[-1] == sys.argv[2]:\n"
        "        while not pathlib.Path(sys.argv[6]).exists():\n"
        "            time.sleep(float(sys.argv[7]))\n"
        "    return original_communicate(process, *args, **kwargs)\n"
        "subprocess.Popen.communicate = communicate_after_probe_ready\n"
        "runner.RUNNER_SUBPROCESS_TIMEOUT_S = float(sys.argv[3])\n"
        "runner.RUNNER_TIMEOUT_PIPE_COLLECTION_S = float(sys.argv[3])\n"
        "runner.SCRIPTS.append(sys.argv[2])\n"
        "os.environ.pop(runner.RUNNER_DEPENDENCY_MAP_ENV, None)\n"
        "if sys.argv[4] == '1': os.environ[runner.RUNNER_DEPENDENCY_MAP_ENV] = sys.argv[5]\n"
        "runner.test_script(sys.argv[2], runner_budget_scale_from_environment_or_measurement())\n"
    )
    # Reserve or inherit admission before starting the watchdog, and pass its lock
    # through the driver so its nested runner does not compete for another slot.
    with host_test_subprocess_slot(str(probe)) as (slot_fds, slot_name):
        driver_env = os.environ.copy()
        # The driver is a nested runner child: give it the runner's scratch base like
        # _child_env does, or it re-derives scratch paths from this session's longer
        # TMPDIR and the broker socket capacity check kills it before the timeout path.
        driver_env[GATE_RUNNER_TMPDIR_BASE_ENV] = GATE_SHORT_TMPDIR_BASE
        driver_env[GATE_TIKTOKEN_CACHE_ENV_NAME] = str(cache_directory)
        set_host_test_slot_environment(driver_env, slot_fds, slot_name)
        stack_reader, stack_writer = os.pipe()
        child = subprocess.Popen(
            [sys.executable, "-c", driver, HERE, str(probe), str(budget), str(int(recording)), str(tmp_path / "map"),
             str(ready_file), str(readiness_poll_interval), str(stack_writer), str(group_signal_file)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=driver_env, start_new_session=True,
            pass_fds=(*slot_fds, stack_writer),
        )
        os.close(stack_writer)
        try:
            stdout, stderr = child.communicate(timeout=watchdog)
        except subprocess.TimeoutExpired as expired:
            try:
                os.kill(child.pid, signal.SIGUSR1)
            except ProcessLookupError:
                pass
            stack_arrived = bool(select.select([stack_reader], [], [], watchdog)[0]) and os.read(stack_reader, 1) == b"x"
            if pid_file.exists():
                try:
                    os.killpg(int(pid_file.read_text().split()[1]), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if descendant_pid_file.exists():
                try:
                    os.kill(int(descendant_pid_file.read_text().split()[0]), signal.SIGKILL)
                except ProcessLookupError:
                    pass
            stdout, stderr = child.communicate(timeout=watchdog)
            pytest.fail(f"runner watchdog expired after {watchdog}s: ready={ready_file.exists()}, "
                        f"probe_pid={pid_file.read_text() if pid_file.exists() else None}, "
                        f"returncode={child.returncode}, partial_stdout={expired.output!r}, "
                        f"partial_stderr={expired.stderr!r}, stack_arrived={stack_arrived}, "
                        f"stdout={stdout!r}, stderr={stderr!r}")
        assert child.returncode != 0
        diagnostic = stdout + stderr
        assert "timed out" in diagnostic
        assert "timeout stdout marker" in diagnostic
        assert "timeout stderr marker" in diagnostic
        descendant_pid, descendant_group = map(int, descendant_pid_file.read_text().split())
        if detached:
            os.kill(descendant_pid, 0)
            pipe_reader = os.open(pipe_check_file, os.O_RDWR | os.O_NONBLOCK)
            os.write(release_writer, b"x")
            try:
                assert select.select([pipe_reader], [], [], watchdog)[0], "descendant did not inspect its pipes"
                assert os.read(pipe_reader, len("(True, True)")) == b"(True, True)"
            finally:
                os.close(pipe_reader)
        else:
            assert descendant_group == int(pid_file.read_text().split()[1])
            assert group_signal_file.read_text().splitlines() == [
                f"{descendant_group} {signal.SIGTERM}", f"{descendant_group} {signal.SIGKILL}",
            ]


@pytest.mark.parametrize("recording", [False, True])
def test_runner_rejects_conflicting_inherited_coverage_config(tmp_path, monkeypatch, recording):
    """An inherited foreign configuration must not silently change measured coverage."""
    monkeypatch.setattr(sys.modules[__name__], "COVERAGE", True)
    monkeypatch.setattr(sys.modules[__name__], "run_runner_subprocess",
                        lambda *args: pytest.fail("conflicting coverage reached subprocess"))
    monkeypatch.setenv("COVERAGE_PROCESS_START", str(tmp_path / "foreign-coverage.ini"))
    if recording:
        monkeypatch.setenv(RUNNER_DEPENDENCY_MAP_ENV, str(tmp_path / "dependency-map"))
    else:
        monkeypatch.delenv(RUNNER_DEPENDENCY_MAP_ENV, raising=False)
    with pytest.raises(RuntimeError, match="conflicting COVERAGE_PROCESS_START"):
        test_script(SCRIPTS[0], MIN_RUNNER_SCALE)


def test_runner_rejects_recorder_with_wrong_active_coverage_config(tmp_path, monkeypatch):
    """Matching environment metadata cannot authenticate an unrelated active tracer."""
    import coverage
    from scripts.test import test_dependency_recording as recorder

    recorded_env = recorder.dependency_recording_environment(os.environ, tmp_path / "records")
    foreign_config = tmp_path / "foreign.ini"
    foreign_config.write_text("[run]\n")
    foreign_tracer = coverage.Coverage(config_file=str(foreign_config))
    monkeypatch.setattr(coverage.Coverage, "current", lambda: foreign_tracer)
    monkeypatch.setitem(sys.modules, RUNNER_DEPENDENCY_STARTUP_MODULE, recorder)
    assert not runner_has_verified_dependency_recorder(recorded_env)


if __name__ == "__main__":
    # This nested pytest executes the complete standalone timeout contract, not
    # a partition of the outer controller's collection.
    os.environ.pop(conftest.GATE_SHARD_INDEX_ENV, None)
    raise SystemExit(pytest.main([f"{__file__}::{test_runner_timeout_bounds_pipe_holding_descendant.__name__}"]))
