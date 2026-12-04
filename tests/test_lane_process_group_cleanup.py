"""Lane timeouts must terminate descendants as well as their CLI leader."""
import os
from pathlib import Path
import subprocess
import time

import pytest

from spendguard import config
from spendguard.generate.execution import antigravity_exec, grok_exec, kimi_exec, subscription_exec, zcode_exec
from spendguard.manage.token_operations import execution_journal
from spendguard.manage.token_operations.process_group_reaper import run_owned_lane_subprocess


LANE_TIMEOUT_S = 0.2
CHILD_WAIT_S = 30
EXIT_DEADLINE_S = 3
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


def test_timeout_reaps_lane_child_group(tmp_path):
    marker = tmp_path / "child.pid"
    shell = os.environ.get("SHELL", "/bin/sh")
    script = 'sleep "$1" & echo "$!" > "$2"; wait'
    with pytest.raises(subprocess.TimeoutExpired):
        run_owned_lane_subprocess([shell, "-c", script, "lane", str(CHILD_WAIT_S), str(marker)],
                                  timeout=LANE_TIMEOUT_S)
    child_pid = int(marker.read_text())
    deadline = time.monotonic() + EXIT_DEADLINE_S
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(POLL_INTERVAL_S)
    else:
        # On Linux, an exited orphan can remain a zombie until init collects it.
        status = Path(f"/proc/{child_pid}/stat")
        assert status.exists() and status.read_text().split()[2] == "Z"


def test_durable_delegate_uses_owned_process_group(tmp_path, monkeypatch):
    paths = {name: tmp_path / name for name in ("stdout", "stderr")}
    for path in paths.values():
        path.touch()
    monkeypatch.setattr(execution_journal, "current_durable_execution_id", lambda: "execution")
    monkeypatch.setattr(execution_journal, "durable_execution_payload_paths", lambda _: paths)
    monkeypatch.setattr(execution_journal, "bind_durable_execution_child", lambda *_: None)
    monkeypatch.setattr(execution_journal, "persist_durable_execution_payload", lambda *_, **__: None)
    marker = tmp_path / "durable-child.pid"
    shell = os.environ.get("SHELL", "/bin/sh")
    with pytest.raises(subprocess.TimeoutExpired):
        execution_journal.run_durable_delegate_subprocess(
            [shell, "-c", 'sleep "$1" & echo "$!" > "$2"; wait', "lane", str(CHILD_WAIT_S), str(marker)],
            timeout=LANE_TIMEOUT_S)
    child_pid = int(marker.read_text())
    try:
        os.kill(child_pid, 0)
    except ProcessLookupError:
        return
    status = Path(f"/proc/{child_pid}/stat")
    assert status.exists() and status.read_text().split()[2] == "Z"


if __name__ == "__main__":
    import tempfile

    for lane_module in (kimi_exec, antigravity_exec, subscription_exec, zcode_exec, grok_exec):
        with pytest.MonkeyPatch.context() as patcher:
            test_lane_runner_uses_owned_process_group(lane_module, patcher)
    with tempfile.TemporaryDirectory() as directory:
        test_timeout_reaps_lane_child_group(Path(directory))
    with tempfile.TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as patcher:
        test_durable_delegate_uses_owned_process_group(Path(directory), patcher)
    print("OK test_lane_process_group_cleanup")
