"""Real subprocess pipes close on normal completion, timeout, and communication failure."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-subprocess-pipe-lifecycle-")
import errno
import os
import subprocess
import sys
from unittest.mock import patch

from spendguard import config
from spendguard.generate.execution import codex_exec
from spendguard.platform import host_scheduler_boundary

PIPE_TIMEOUT_SECONDS = 2
SUCCESS_PROGRAM = "pass"
BLOCKED_PIPE_PROGRAM = "import threading; threading.Event().wait()"


def assert_subprocess_pipes_closed(processes):
    """Inspect the actual pipe objects even when their descriptors were reused."""
    assert processes, "the subprocess was not started"
    for process in processes:
        for stream in (process.stdin, process.stdout, process.stderr):
            assert stream is None or stream.closed, "subprocess pipe remained open"


def exercise_subprocess_pipe_lifecycle(operation, outcome):
    processes = []
    original_popen = subprocess.Popen
    original_run = subprocess.run

    class PipeTrackedProcess(original_popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            processes.append(self)

        def communicate(self, *args, **kwargs):
            if outcome == "exception":
                raise RuntimeError("injected communication failure")
            if outcome == "timeout":
                raise subprocess.TimeoutExpired(self.args, kwargs.get("timeout"))
            return super().communicate(*args, **kwargs)

    def run_pipe_probe(_command, **kwargs):
        kwargs.pop("timeout", None)
        program = BLOCKED_PIPE_PROGRAM if outcome == "timeout" else SUCCESS_PROGRAM
        return original_run([sys.executable, "-c", program], timeout=PIPE_TIMEOUT_SECONDS, **kwargs)

    with patch.object(subprocess, "Popen", PipeTrackedProcess), patch.object(subprocess, "run", run_pipe_probe):
        if operation == "auth":
            with patch.object(codex_exec, "_bin", return_value=sys.executable), patch.object(
                config, "lane_exec_env", return_value=os.environ.copy()):
                result = codex_exec.auth_status(timeout=PIPE_TIMEOUT_SECONDS)
                assert result["authed"] is (True if outcome == "success" else None)
        else:
            with patch.object(host_scheduler_boundary, "host_scheduler_redirect", return_value=None):
                try:
                    host_scheduler_boundary.read_launchd_job_print(os.getuid(), "test", PIPE_TIMEOUT_SECONDS)
                    assert outcome == "success"
                except (subprocess.TimeoutExpired, RuntimeError):
                    assert outcome != "success"
    assert_subprocess_pipes_closed(processes)


def verify_pipe_lifecycle_guard_rejects_leak():
    process = subprocess.Popen([sys.executable, "-c", SUCCESS_PROGRAM], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    process.wait()
    try:
        try:
            assert_subprocess_pipes_closed([process])
        except AssertionError:
            print("PASS: mutation leaving Popen pipes open is detected")
        else:
            raise AssertionError("pipe leak mutation escaped detection")
    finally:
        process.stdout.close()
        process.stderr.close()


def verify_auth_pipe_emfile_attribution():
    with patch.object(codex_exec, "_bin", return_value=sys.executable), patch.object(
        config, "lane_exec_env", return_value=os.environ.copy()), patch.object(
        subprocess.os, "pipe", side_effect=OSError(errno.EMFILE, "descriptor limit")
    ):
        result = codex_exec.auth_status(timeout=PIPE_TIMEOUT_SECONDS)
    assert result["authed"] is None
    assert "pipe" in result.get("error", "").lower(), result


if __name__ == "__main__":
    for operation in ("auth", "scheduler"):
        for outcome in ("success", "timeout", "exception"):
            exercise_subprocess_pipe_lifecycle(operation, outcome)
            print(f"PASS: {operation} {outcome} closes subprocess pipes")
    verify_pipe_lifecycle_guard_rejects_leak()
    verify_auth_pipe_emfile_attribution()
    print("PASS: auth pipe EMFILE is attributed")
