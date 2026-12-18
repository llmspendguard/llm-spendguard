"""Lane timeouts must terminate descendants as well as their CLI leader."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-process-group-cleanup-")
import os
import signal
from pathlib import Path
import subprocess
import sys
import time

import psutil

import pytest

from spendguard import config
from spendguard.generate.execution import antigravity_exec, grok_exec, kimi_exec, subscription_exec, zcode_exec
from spendguard.manage.token_operations import execution_journal
from spendguard.manage.token_operations import process_group_reaper
from spendguard.manage.token_operations.process_group_reaper import run_owned_lane_subprocess


LANE_TIMEOUT_S = 0.2
LANE_CHILD_PROGRAM = "import signal; signal.pause()"
LANE_CHILD_SHELL = '"$1" -c "$2" & echo "$!" > "$3"; wait'
READINESS_DEADLINE_S = 60
POLL_INTERVAL_S = 0.02


@pytest.mark.parametrize("lane", [kimi_exec, antigravity_exec, subscription_exec, zcode_exec, grok_exec])
def test_lane_runner_uses_owned_process_group(lane, monkeypatch):
    monkeypatch.setattr(lane, "_bin", lambda: "/nonexistent/lane")
    # The runner is mocked below, so no subscription CLI can be launched.
    monkeypatch.setattr(config, "lane_exec_env", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(execution_journal, "current_durable_execution_id", lambda: None)
    calls = []
    def runner(*args, **kwargs):
        calls.append(args)
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])
    monkeypatch.setattr(lane, "run_owned_lane_subprocess", runner)
    if lane is kimi_exec:
        monkeypatch.setattr(lane, "_daemon_enabled", lambda: False)
    lane.run_prompt("test", timeout=LANE_TIMEOUT_S)
    assert calls


def inject_timeout_after_lane_child_ready(monkeypatch, marker):
    original_spawn = process_group_reaper.spawn_recorded_lane_process

    def spawn_with_ready_timeout(*args, **kwargs):
        child = original_spawn(*args, **kwargs)
        def communicate_after_readiness(input=None, timeout=None):
            deadline = time.monotonic() + READINESS_DEADLINE_S
            while not marker.exists() or not marker.read_text().strip():
                assert child.poll() is None, "lane exited before reporting its child"
                assert time.monotonic() < deadline, "lane child readiness timed out"
                time.sleep(POLL_INTERVAL_S)
            raise subprocess.TimeoutExpired(child.args, timeout)
        child.communicate = communicate_after_readiness
        return child
    monkeypatch.setattr(process_group_reaper, "spawn_recorded_lane_process", spawn_with_ready_timeout)


def assert_lane_descendant_stopped(child_pid):
    try:
        psutil.Process(child_pid).wait(timeout=READINESS_DEADLINE_S)
    except psutil.NoSuchProcess:
        pass


def terminate_marked_lane_descendant(marker):
    if marker.exists():
        marked_pid = marker.read_text().strip()
        if marked_pid:
            try:
                os.kill(int(marked_pid), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_timeout_reaps_lane_child_group(tmp_path, monkeypatch):
    marker = tmp_path / "child.pid"
    inject_timeout_after_lane_child_ready(monkeypatch, marker)
    shell = os.environ.get("SHELL", "/bin/sh")
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            run_owned_lane_subprocess([shell, "-c", LANE_CHILD_SHELL, "lane", sys.executable, LANE_CHILD_PROGRAM, str(marker)],
                                      timeout=LANE_TIMEOUT_S)
        assert_lane_descendant_stopped(int(marker.read_text()))
    finally:
        terminate_marked_lane_descendant(marker)


def test_durable_delegate_uses_owned_process_group(tmp_path, monkeypatch):
    paths = {name: tmp_path / name for name in ("stdout", "stderr")}
    for path in paths.values():
        path.touch()
    monkeypatch.setattr(execution_journal, "current_durable_execution_id", lambda: "execution")
    monkeypatch.setattr(execution_journal, "durable_execution_payload_paths", lambda _: paths)
    monkeypatch.setattr(execution_journal, "bind_durable_execution_child", lambda *_: None)
    monkeypatch.setattr(execution_journal, "persist_durable_execution_payload", lambda *_, **__: None)
    marker = tmp_path / "durable-child.pid"
    inject_timeout_after_lane_child_ready(monkeypatch, marker)
    shell = os.environ.get("SHELL", "/bin/sh")
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            execution_journal.run_durable_delegate_subprocess(
                [shell, "-c", LANE_CHILD_SHELL, "lane", sys.executable, LANE_CHILD_PROGRAM, str(marker)],
                timeout=LANE_TIMEOUT_S)
        assert_lane_descendant_stopped(int(marker.read_text()))
    finally:
        terminate_marked_lane_descendant(marker)


if __name__ == "__main__":
    import tempfile

    for lane_module in (kimi_exec, antigravity_exec, subscription_exec, zcode_exec, grok_exec):
        with pytest.MonkeyPatch.context() as patcher:
            test_lane_runner_uses_owned_process_group(lane_module, patcher)
    with tempfile.TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as patcher:
        test_timeout_reaps_lane_child_group(Path(directory), patcher)
    with tempfile.TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as patcher:
        test_durable_delegate_uses_owned_process_group(Path(directory), patcher)
    print("OK test_lane_process_group_cleanup")
