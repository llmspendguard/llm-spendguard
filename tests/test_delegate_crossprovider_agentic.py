"""D15: registry capability must dispatch a tool-enabled CLI in the supplied workspace."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-delegate-crossprovider-agentic-")
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from spendguard import config, delegate_router, lane_registry

CROSSPROVIDER_AGENTIC_CASES = (
    ("gemini", "antigravity_exec", ("--mode", "auto")),
    # `kimi --help`: `-p, --prompt` runs one prompt non-interactively; prompt mode rejects --auto.
    ("kimi-code", "kimi_exec", ("-p", "--output-format", "stream-json")),
)
CROSSPROVIDER_OFFLINE_MODEL = "offline-model"
CROSSPROVIDER_OFFLINE_TASK = "Perform the supplied workspace task"
CROSSPROVIDER_EDIT_FILENAME = "delegate-output"
CROSSPROVIDER_OFFLINE_EXECUTABLE = "offline-agent"
CROSSPROVIDER_OFFLINE_RESULT = "completed"
KIMI_RUN_ENDED_RECORD = {"role": "meta", "type": "session.resume_hint", "session_id": "offline-session"}
CROSSPROVIDER_CREDENTIAL_SUFFIX = "-credential"


@pytest.mark.parametrize("plan,module_name,agent_flags", CROSSPROVIDER_AGENTIC_CASES)
def test_crossprovider_agentic_dispatch_edits_supplied_workspace(plan, module_name, agent_flags,
                                                               tmp_path, monkeypatch):
    module = importlib.import_module("spendguard." + module_name)
    workspace = tmp_path / plan
    workspace.mkdir()
    dispatched_commands = []

    def crossprovider_offline_transport(command, **kwargs):
        dispatched_commands.append(command)
        assert kwargs["cwd"] == str(workspace)
        assert all(flag in command for flag in agent_flags)
        if module_name == "kimi_exec":
            assert not {"--auto", "--yolo", "--plan"}.intersection(command)
        (Path(kwargs["cwd"]) / CROSSPROVIDER_EDIT_FILENAME).write_text(plan)
        payload = ({"status": "SUCCESS", "response": CROSSPROVIDER_OFFLINE_RESULT}
                   if module_name == "antigravity_exec" else
                   {"role": "assistant", "content": CROSSPROVIDER_OFFLINE_RESULT})
        stdout = json.dumps(payload)
        if module_name == "kimi_exec":
            stdout += "\n" + json.dumps(KIMI_RUN_ENDED_RECORD)
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(module, "_bin", lambda: CROSSPROVIDER_OFFLINE_EXECUTABLE)
    monkeypatch.setattr(module, "run_owned_lane_subprocess", crossprovider_offline_transport)
    monkeypatch.setattr(config, "lane_exec_env", lambda unused: {})
    monkeypatch.setattr(delegate_router, "_invoke_recoverable_delegate", lambda executor, **kwargs: executor())
    from spendguard import delegate_worktrees
    monkeypatch.setattr(delegate_worktrees, "run_isolated_delegate", lambda executor, cwd, **isolation_dependencies: executor(cwd))
    if module_name == "kimi_exec":
        monkeypatch.setattr(module, "_daemon_enabled", lambda: True)
        monkeypatch.setattr(module, "_warm_model_eligible", lambda unused: True)
        from spendguard import kimi_daemon
        monkeypatch.setattr(kimi_daemon, "run_warm", lambda *args, **kwargs: pytest.fail(
            "agentic work reached the neutral read-only warm daemon"))
    assert lane_registry.lane_spec(plan)["agentic"] is True
    execution = delegate_router._route_agentic(plan, CROSSPROVIDER_OFFLINE_TASK,
                                               CROSSPROVIDER_OFFLINE_MODEL, None, str(workspace))
    assert not execution.get("error"), execution
    assert dispatched_commands
    if module_name == "kimi_exec":
        assert not {"--auto", "--yolo", "--plan"}.intersection(dispatched_commands[0])
    assert (workspace / CROSSPROVIDER_EDIT_FILENAME).read_text() == plan


def test_kimi_agentic_prompt_runs_against_cli_compatible_stand_in(tmp_path, monkeypatch):
    from spendguard.generate.execution import kimi_exec
    executable = tmp_path / CROSSPROVIDER_OFFLINE_EXECUTABLE
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "arguments = sys.argv[1:]\n"
        "if '-p' in arguments and '--auto' in arguments:\n"
        "    print('error: Cannot combine --prompt with --auto.', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "if '-p' in arguments and ('--yolo' in arguments or '--plan' in arguments):\n"
        "    print('error: Cannot combine --prompt with a permission mode.', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "print(json.dumps({'role': 'assistant', 'content': os.getcwd()}))\n"
    )
    executable.chmod(executable.stat().st_mode | 0o111)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def run_kimi_stand_in(command, **kwargs):
        return subprocess.run(command, capture_output=True, timeout=kwargs["timeout"],
                              env=kwargs["env"], cwd=kwargs["cwd"], stdin=kwargs["stdin"])

    monkeypatch.setattr(kimi_exec, "_bin", lambda: str(executable))
    monkeypatch.setattr(kimi_exec, "run_owned_lane_subprocess", run_kimi_stand_in)
    monkeypatch.setattr(config, "lane_exec_env", lambda unused: os.environ.copy())
    completed = kimi_exec.run_prompt(CROSSPROVIDER_OFFLINE_TASK, agentic=True, cwd=str(workspace))
    assert completed.get("error") is None, completed
    assert completed["text"] == str(workspace)

    def force_kimi_cli_refusal(command, **kwargs):
        return run_kimi_stand_in([*command, "--auto"], **kwargs)

    monkeypatch.setattr(kimi_exec, "run_owned_lane_subprocess", force_kimi_cli_refusal)
    refused = kimi_exec.run_prompt(CROSSPROVIDER_OFFLINE_TASK, agentic=True, cwd=str(workspace))
    assert "Cannot combine --prompt with --auto" in refused["error"]
    assert refused["exit_status"] != 0


def test_kimi_non_agentic_command_remains_prompt_mode(tmp_path, monkeypatch):
    from spendguard.generate.execution import kimi_exec
    observed = []

    def capture_kimi_non_agentic_command(command, **kwargs):
        observed.append(command)
        return SimpleNamespace(returncode=0,
                               stdout=json.dumps({"role": "assistant", "content": CROSSPROVIDER_OFFLINE_RESULT}),
                               stderr="")

    monkeypatch.setattr(kimi_exec, "_bin", lambda: CROSSPROVIDER_OFFLINE_EXECUTABLE)
    monkeypatch.setattr(kimi_exec, "_daemon_enabled", lambda: False)
    monkeypatch.setattr(kimi_exec, "run_owned_lane_subprocess", capture_kimi_non_agentic_command)
    monkeypatch.setattr(config, "lane_exec_env", lambda unused: {})
    result = kimi_exec.run_prompt(CROSSPROVIDER_OFFLINE_TASK)
    assert result.get("error") is None, result
    assert observed == [[CROSSPROVIDER_OFFLINE_EXECUTABLE, "-p", CROSSPROVIDER_OFFLINE_TASK,
                         "--output-format", "stream-json"]]


def test_zai_http_completion_executor_never_dispatched_agentic(tmp_path, monkeypatch):
    # The zai provider gained an AGENTIC executor (the ZCode coding-plan CLI, zcode_exec) while its HTTP
    # executor (zai_exec) stays COMPLETION-ONLY. Dispatching the lane agentically must route to the CLI via
    # the row's `agentic_exec`, and must NEVER reach the completion-only HTTP executor. (The old form of this
    # test asserted the lane was not agentic at all; the augment makes it agentic through a DIFFERENT
    # executor, so the preserved invariant is: the HTTP executor is never the agentic dispatch target.)
    from spendguard import zai_exec
    from spendguard.generate.execution import zcode_exec
    plan = lane_registry.provider_lane_map()["zai"][0]
    spec = lane_registry.lane_spec(plan)
    assert spec["agentic"] is True
    assert spec["exec"] == "zai_exec"
    assert (spec.get("agentic_exec") or spec["exec"]) == "zcode_exec"

    monkeypatch.setattr(zai_exec, "run_prompt", lambda *args, **kwargs: pytest.fail(
        "agentic work reached the completion-only HTTP executor zai_exec"))

    workspace = tmp_path / plan
    workspace.mkdir()
    dispatched_commands = []

    def zcode_offline_transport(command, **kwargs):
        dispatched_commands.append(command)
        assert kwargs["cwd"] == str(workspace)
        (Path(kwargs["cwd"]) / CROSSPROVIDER_EDIT_FILENAME).write_text(plan)
        events = ({"type": "turn.completed", "turnId": "offline-turn", "payload": {"resultType": "success"}},
                  {"type": "result", "turnId": "offline-turn", "response": CROSSPROVIDER_OFFLINE_RESULT, "usage": {}})
        return SimpleNamespace(returncode=0, stdout="\n".join(map(json.dumps, events)), stderr="")

    monkeypatch.setattr(zcode_exec, "_bin", lambda: CROSSPROVIDER_OFFLINE_EXECUTABLE)
    monkeypatch.setattr(zcode_exec, "run_owned_lane_subprocess", zcode_offline_transport)
    monkeypatch.setattr(config, "lane_exec_env", lambda unused: {})
    monkeypatch.setattr(delegate_router, "_invoke_recoverable_delegate", lambda executor, **kwargs: executor())
    from spendguard import delegate_worktrees
    monkeypatch.setattr(delegate_worktrees, "run_isolated_delegate",
                        lambda executor, cwd, **isolation_dependencies: executor(cwd))

    execution = delegate_router._route_agentic(plan, CROSSPROVIDER_OFFLINE_TASK,
                                               CROSSPROVIDER_OFFLINE_MODEL, None, str(workspace))
    assert not execution.get("error"), execution
    assert dispatched_commands
    # `--json` prints only the final answer; the event stream also reports how the turn ended.
    assert all(flag in dispatched_commands[0] for flag in ("--mode", "--output-format", "stream-json"))
    assert (workspace / CROSSPROVIDER_EDIT_FILENAME).read_text() == plan


@pytest.mark.parametrize("plan,module_name,agent_flags", CROSSPROVIDER_AGENTIC_CASES)
def test_crossprovider_agentic_readiness_uses_cli_credentials(plan, module_name, agent_flags,
                                                           tmp_path, monkeypatch):
    module = importlib.import_module("spendguard." + module_name)
    credential = tmp_path / (plan + CROSSPROVIDER_CREDENTIAL_SUFFIX)
    credential.touch()
    monkeypatch.setitem(lane_registry.lane_spec(plan), "creds", (credential,))
    monkeypatch.setattr(module, "available", lambda: True)
    monkeypatch.setattr(delegate_router, "_configured_plan_models", lambda: {plan: CROSSPROVIDER_OFFLINE_MODEL})
    assert delegate_router.delegation_lanes_ready("agentic")["ready"] == [plan]
    credential.unlink()
    assert delegate_router.delegation_lanes_ready("agentic")["ready"] == []


@pytest.mark.parametrize("plan,module_name,agent_flags", CROSSPROVIDER_AGENTIC_CASES)
def test_crossprovider_agentic_missing_workspace_fails_closed(plan, module_name, agent_flags, monkeypatch):
    module = importlib.import_module("spendguard." + module_name)
    monkeypatch.setattr(module, "_bin", lambda: CROSSPROVIDER_OFFLINE_EXECUTABLE)
    monkeypatch.setattr(module, "run_owned_lane_subprocess", lambda *args, **kwargs: pytest.fail(
        "agentic execution without an explicit workspace must not spawn a child"))
    assert module.run_prompt(CROSSPROVIDER_OFFLINE_TASK, agentic=True)["error"]


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as crossprovider_test_root:
        for crossprovider_case in CROSSPROVIDER_AGENTIC_CASES:
            with pytest.MonkeyPatch.context() as crossprovider_patch:
                test_crossprovider_agentic_dispatch_edits_supplied_workspace(
                    *crossprovider_case, Path(crossprovider_test_root), crossprovider_patch)
            with pytest.MonkeyPatch.context() as crossprovider_patch:
                test_crossprovider_agentic_readiness_uses_cli_credentials(
                    *crossprovider_case, Path(crossprovider_test_root), crossprovider_patch)
            with pytest.MonkeyPatch.context() as crossprovider_patch:
                test_crossprovider_agentic_missing_workspace_fails_closed(*crossprovider_case, crossprovider_patch)
        with pytest.MonkeyPatch.context() as crossprovider_patch:
            test_zai_http_completion_executor_never_dispatched_agentic(
                Path(crossprovider_test_root), crossprovider_patch)
        with pytest.MonkeyPatch.context() as crossprovider_patch:
            test_kimi_agentic_prompt_runs_against_cli_compatible_stand_in(
                Path(crossprovider_test_root), crossprovider_patch)
        with pytest.MonkeyPatch.context() as crossprovider_patch:
            test_kimi_non_agentic_command_remains_prompt_mode(
                Path(crossprovider_test_root), crossprovider_patch)
    print("cross-provider agentic dispatch: 9 targeting cases passed")
