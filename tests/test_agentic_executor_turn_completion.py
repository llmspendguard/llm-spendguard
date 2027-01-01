"""A delegated agentic job is done only when the vendor CLI itself reports that its agent completed the turn.

Every case runs a stand-in vendor CLI as a real child process through the real job worker, journal and executor.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-agentic-executor-turn-completion-")
import contextlib
import json
import io
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import uuid
from unittest.mock import patch

from spendguard.generate.execution import (antigravity_exec, codex_exec, grok_exec, kimi_exec,
                                           subscription_cli_results, zcode_exec)
from spendguard.manage.token_operations import (delegate_jobs, delegate_router, delegate_worktrees,
                                                 token_operations_accessors)
from spendguard.store.configuration import config
from spendguard.store.configuration.config_schema import SETTINGS
from spendguard.store.reference_data import lane_registry

AGENTIC_EXECUTOR_MODULES = {module.__name__.rsplit(".", 1)[-1]: module for module in (
    codex_exec, antigravity_exec, zcode_exec, kimi_exec, grok_exec)}
AGENT_TASK = "add the missing function and run its tests"
AGENT_PREAMBLE = "I'll start by reading the task file."
AGENT_ANSWER = "The function is added and its tests pass."
AGENT_REQUESTED_MODEL = "requested-model"
ZCODE_RAN_MODEL = "configured-model"
ZCODE_DENIAL_REASON = "No permission client configured for Bash"
GROK_REFUSAL_STDERR = "permission required: Edit calc.py was not run, as a headless run cannot ask for approval"
GROK_STOP_REASON_CANCELLED = "cancelled"
CODEX_TURN_FAILURE = "stream disconnected before completion"
ONE_SHOT_PROMPT = "one-shot question"
STAND_IN_CLI_SOURCE = '''#!{interpreter} -I
import json, pathlib, sys
here = pathlib.Path(__file__).resolve().parent
script = json.loads((here / "script.json").read_text(encoding="utf-8"))
if any(flag in sys.argv[1:] for flag in ("--help", "--version")) or sys.argv[-2:] == ["leader", "kill"]:
    sys.exit(0)
(here / "argv.json").write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
if "--output-last-message" in sys.argv:
    pathlib.Path(sys.argv[sys.argv.index("--output-last-message") + 1]).write_text(script["answer"], encoding="utf-8")
sys.stdout.write(script["stdout"])
sys.stderr.write(script["stderr"])
is_usage_question = "/usage" in sys.argv  # asked from the caller's own folder: only the job itself edits files
for name, content in ({{}} if is_usage_question else script.get("files", {{}})).items():
    pathlib.Path(name).write_text(content, encoding="utf-8")
sys.exit(script["exit_status"])
'''


def json_lines(*records):
    return "".join(json.dumps(record) + "\n" for record in records)


def stand_in_run(*records, stderr=""):
    """What a vendor CLI that exits 0 writes; every incomplete case here exits 0 on purpose."""
    return {"stdout": json_lines(*records), "stderr": stderr, "answer": AGENT_ANSWER, "exit_status": 0}


def grok_result(**fields):
    return {"type": "result", "subtype": "success", "is_error": False, "stopReason": "end_turn",
            "result": AGENT_ANSWER, "text": AGENT_ANSWER, **fields}


def zcode_events(*middle, result_type="success"):
    turn = {"turnId": "turn-main"}
    return (
        {"type": "session.updated", **turn, "payload": {
            "model": f"zai/{ZCODE_RAN_MODEL}", "iteration": 0,
            "modelRef": {"providerId": "zai", "modelId": ZCODE_RAN_MODEL}}},
        # A subagent shares the stream: its completed turn and its model are not the job's.
        {"type": "session.updated", "turnId": "turn-subagent", "payload": {
            "iteration": 0, "modelRef": {"providerId": "zai", "modelId": "subagent-model"}}},
        *middle,
        *(({"type": "turn.completed", **turn, "payload": {"resultType": result_type}},) if result_type else ()),
        {"type": "turn.completed", "turnId": "turn-subagent", "payload": {"resultType": "success"}},
        {"type": "result", **turn, "response": AGENT_ANSWER, "projection": {"status": "idle"},
         "usage": {"inputTokens": 11, "outputTokens": 7}})


KIMI_ANSWER = {"role": "assistant", "content": AGENT_ANSWER}
KIMI_RUN_ENDED = {"role": "meta", "type": "session.resume_hint", "session_id": "session"}
CODEX_STARTED = ({"type": "thread.started", "thread_id": "thread"}, {"type": "turn.started"})
# Per agentic plan: the CLI output for a completed turn, for one that says nothing about completion, and for each
# way that CLI reports an incomplete turn (the output, and a fact from it that the job's reason must carry).
STAND_IN_RUNS = {
    "codex": {
        "completed": stand_in_run(*CODEX_STARTED, {"type": "turn.completed", "usage": {}}),
        "silent": stand_in_run(*CODEX_STARTED),
        "incomplete": [(stand_in_run(*CODEX_STARTED, {"type": "turn.failed", "error": {"message": CODEX_TURN_FAILURE}}),
                        CODEX_TURN_FAILURE)]},
    "gemini": {
        "completed": stand_in_run({"status": "SUCCESS", "response": AGENT_ANSWER}),
        "silent": stand_in_run({"response": AGENT_ANSWER}),
        "advisory": (stand_in_run({"status": "SUCCESS", "response": AGENT_ANSWER,
                                   "denied_actions": [{"action": "run_command"}]}), "run_command"),
        "incomplete": [(stand_in_run({"status": "CANCELED", "response": AGENT_ANSWER}), "CANCELED")]},
    "zai-coding": {
        "completed": stand_in_run(*zcode_events(
            {"type": "permission.resolved", "turnId": "turn-main", "payload": {"decision": "allow"}})),
        "silent": stand_in_run(*zcode_events(result_type=None)),
        "advisory": (stand_in_run(*zcode_events({"type": "permission.resolved", "turnId": "turn-main", "payload": {
                         "decision": "deny", "reason": ZCODE_DENIAL_REASON}})), ZCODE_DENIAL_REASON),
        "incomplete": [(stand_in_run(*zcode_events(result_type="cancelled")), "cancelled")]},
    "kimi-code": {
        "completed": stand_in_run(KIMI_ANSWER, KIMI_RUN_ENDED),
        "silent": stand_in_run(KIMI_ANSWER),
        # Kimi reports every other turn result by exiting non-zero, so its only silent form is the one above.
        "incomplete": []},
    "grok": {
        "completed": stand_in_run(grok_result()),
        "silent": stand_in_run({"type": "result", "result": AGENT_ANSWER}),
        "incomplete": [
            (stand_in_run(grok_result(subtype="error", is_error=True, stopReason=GROK_STOP_REASON_CANCELLED,
                                      result=AGENT_PREAMBLE, text=AGENT_PREAMBLE), stderr=GROK_REFUSAL_STDERR),
             GROK_REFUSAL_STDERR),
            # Grok reports a token-limited turn as a success that did not end the turn.
            (stand_in_run(grok_result(stopReason="max_tokens")), "max_tokens")]},
}


def agentic_specs():
    return [spec for spec in lane_registry.LANES if spec.get("agentic")]


def agentic_module(spec):
    return AGENTIC_EXECUTOR_MODULES[spec.get("agentic_exec") or spec["exec"]]


@contextlib.contextmanager
def installed_stand_in(module, script):
    """Install a stand-in CLI and yield a reader of the arguments it was started with.

    The stand-in starts no tool servers, so codex's host-wide sweep for leftover ones is not run.
    """
    with tempfile.TemporaryDirectory() as directory:
        executable = Path(directory) / "stand-in-cli"
        executable.write_text(STAND_IN_CLI_SOURCE.format(interpreter=sys.executable), encoding="utf-8")
        executable.chmod(0o755)
        (Path(directory) / "script.json").write_text(json.dumps(script), encoding="utf-8")
        (Path(directory) / "config.toml").write_text("", encoding="utf-8")   # the stand-in's own Codex settings
        with patch.object(module, "_bin", lambda: str(executable)), \
                patch.object(token_operations_accessors, "resolve_codex_delegate_sandbox", lambda unused: {}), \
                patch.object(codex_exec, "_reap_captured_codex_stdio", lambda *unused: 0), \
                patch.object(config, "lane_exec_env", lambda unused: {**os.environ, "CODEX_HOME": directory}):
            arguments_file = Path(directory) / "argv.json"
            yield lambda: (json.loads(arguments_file.read_text(encoding="utf-8"))
                           if arguments_file.exists() else None)


def run_agentic_job(spec, script, *, isolate=False):
    """Run one job through the real worker; return its stored state, stored result, CLI arguments and decisions."""
    module = agentic_module(spec)
    plan = spec["lane"]
    decisions = []
    with installed_stand_in(module, script) as read_arguments, tempfile.TemporaryDirectory() as workspace, \
            contextlib.ExitStack() as patches:
        for owner, name, replacement in (
                (delegate_router, "_schedule_terminal_delegate_workspace_reclaim", lambda unused: None),
                (delegate_router, "_measured_claude_overage_ratio", lambda: None),
                (delegate_router.pricing, "realtime_cost", lambda *unused, **unused_options: 0),
                (delegate_router.guard, "record_decision", lambda **decision: decisions.append(decision)),
                (delegate_router.guard, "record_saving", lambda *unused: None)):
            patches.enter_context(patch.object(owner, name, replacement))
        if isolate:
            for arguments in (("init",), ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                         "commit", "--allow-empty", "-m", "Fixture")):
                subprocess.run(["git", *arguments], cwd=workspace, check=True, capture_output=True)
        else:
            patches.enter_context(patch.object(delegate_worktrees, "run_isolated_delegate",
                                               lambda executor, cwd, **unused: executor(cwd)))
        job_id = delegate_jobs.create_delegate_job(
            kind="agentic", task_fingerprint=uuid.uuid4().hex, cwd=workspace, provider=plan,
            intent="turn-completion", dirty_before=set())
        delegate_router._run_delegate_job_to_completion(
            job_id, plan, AGENT_TASK, None, None, workspace, set(), result={"status": "estimate"},
            classification={"kind": "agentic", "why": "fixture"},
            estimate={"plan": plan, "model": AGENT_REQUESTED_MODEL, "input_tokens": 1, "output_tokens": 1},
            intent="turn-completion")
        result = delegate_jobs.read_delegate_job_result(job_id)
        if isolate:
            from spendguard.interface import mcp_server
            collected_output = io.StringIO()
            with contextlib.redirect_stdout(collected_output):
                collected_code = delegate_router.delegate_cli(["--collect", job_id])
            assert collected_code == 0, result
            assert json.loads(collected_output.getvalue()) == result, result
            assert mcp_server._tool_delegate_result({"job_id": job_id}) == result, result
            assert mcp_server._tool_delegate_status({"job_id": job_id})["state"] == result["state"], result
        arguments = read_arguments()
        assert arguments is not None, f"{plan}: the stand-in CLI never ran: {result}"
        return delegate_jobs.read_delegate_job(job_id)["state"], result, arguments, decisions


def test_a_job_whose_cli_reports_no_completion_is_failed_for_every_agentic_executor():
    not_evaluated = []
    for spec in agentic_specs():
        runs = STAND_IN_RUNS.get(spec["lane"])
        if runs is None or (spec.get("agentic_exec") or spec["exec"]) not in AGENTIC_EXECUTOR_MODULES:
            not_evaluated.append(spec["lane"])
            continue
        executor = agentic_module(spec).__name__.rsplit(".", 1)[-1]
        state, result, _, _ = run_agentic_job(spec, runs["silent"])
        assert state == "failed", (executor, state, result)
        if spec["lane"] != "gemini":   # agy without its status is refused earlier, as an unsuccessful result
            assert executor in result["why"] and "did not report" in result["why"], result
        print(f"  [failed as required] {executor}: {result['why']}")
    for lane in not_evaluated:
        print(f"  [NOT EVALUATED] {lane}: no stand-in output declared in STAND_IN_RUNS")
    assert not not_evaluated, f"agentic executors this test cannot evaluate: {not_evaluated}"


def test_a_turn_the_vendor_reports_as_incomplete_is_failed_with_its_reason():
    for spec in agentic_specs():
        for script, reported_fact in STAND_IN_RUNS[spec["lane"]]["incomplete"]:
            state, result, _, _ = run_agentic_job(spec, script)
            assert state == "failed", (spec["lane"], reported_fact, result)
            assert reported_fact in result["why"], (spec["lane"], reported_fact, result)


def test_a_turn_the_vendor_reports_as_completed_is_done_with_its_answer():
    for spec in agentic_specs():
        state, result, _, _ = run_agentic_job(spec, STAND_IN_RUNS[spec["lane"]]["completed"])
        assert state == "done", (spec["lane"], result)
        assert result["execution"]["text"] == AGENT_ANSWER, (spec["lane"], result)


def test_completed_agent_advisory_denials_are_disclosed_without_rejecting_delivery():
    for spec in agentic_specs():
        advisory = STAND_IN_RUNS[spec["lane"]].get("advisory")
        if advisory:
            script, detail = advisory
            state, result, _, _ = run_agentic_job(spec, script)
            assert state == "done", result
            assert detail in result["execution"][lane_registry.AgentTurn.DETAIL_FIELD], result
            assert result["execution"]["text"] == AGENT_ANSWER, result


def test_grok_refused_for_permission_is_failed_and_never_done():
    script, refusal = STAND_IN_RUNS["grok"]["incomplete"][0]
    state, result, _, _ = run_agentic_job(lane_registry.lane_spec("grok"), script)
    assert state == "failed", result
    assert refusal in result["why"] and GROK_STOP_REASON_CANCELLED in result["why"], result


def test_grok_agentic_arguments_come_from_the_declared_settings_and_one_shot_ones_do_not():
    declared = {setting["key"]: setting["default"] for setting in SETTINGS if setting["section"] == "delegate"}
    completed = STAND_IN_RUNS["grok"]["completed"]
    configured = {"grok_permission_mode": "acceptEdits", "grok_sandbox_profile": "strict"}
    for settings in ({}, configured):
        with patched_delegate_settings(settings):
            _, _, arguments, _ = run_agentic_job(lane_registry.lane_spec("grok"), completed)
        for flag, key in (("--permission-mode", "grok_permission_mode"), ("--sandbox", "grok_sandbox_profile")):
            assert arguments[arguments.index(flag) + 1] == {**declared, **settings}[key], arguments
        assert arguments[arguments.index("--output-format") + 1] == "json", arguments
    with installed_stand_in(grok_exec, completed) as read_arguments:
        one_shot = grok_exec.run_prompt(ONE_SHOT_PROMPT)
        one_shot_arguments = read_arguments()
    assert one_shot["error"] is None and one_shot["text"] == completed["stdout"].strip(), one_shot
    assert not {"--permission-mode", "--always-approve", "--sandbox", "--output-format"} & set(one_shot_arguments)


def test_zcode_mode_comes_from_its_declared_setting():
    completed = STAND_IN_RUNS["zai-coding"]["completed"]
    for settings, mode in (({}, "build"), ({"zcode_mode": "edit"}, "edit")):
        with patched_delegate_settings(settings):
            _, _, arguments, _ = run_agentic_job(lane_registry.lane_spec("zai-coding"), completed)
        assert arguments[arguments.index("--mode") + 1] == mode, arguments


def test_zcode_job_records_the_model_that_ran():
    state, result, _, decisions = run_agentic_job(
        lane_registry.lane_spec("zai-coding"), STAND_IN_RUNS["zai-coding"]["completed"])
    assert state == "done", result
    assert result["receipt"]["model"] == ZCODE_RAN_MODEL, result["receipt"]
    assert AGENT_REQUESTED_MODEL in result["receipt"]["est_value_basis"], result["receipt"]
    assert [decision["chosen_model"] for decision in decisions] == [ZCODE_RAN_MODEL], decisions


def test_a_warm_codex_result_counts_as_completed_only_with_the_reported_status():
    for reported, status in (("completed", lane_registry.AgentTurn.COMPLETED),
                             (None, lane_registry.AgentTurn.NOT_REPORTED),
                             ("interrupted", lane_registry.AgentTurn.NOT_REPORTED)):
        assert subscription_cli_results.codex_warm_turn_completion(reported) == status, reported


@contextlib.contextmanager
def patched_delegate_settings(settings):
    from spendguard.store.configuration import config_store
    stored = config_store._cfg()
    with patch.object(config_store, "_cfg", lambda: {**stored, "delegate": {**stored.get("delegate", {}), **settings}}):
        yield


if __name__ == "__main__":
    test_a_job_whose_cli_reports_no_completion_is_failed_for_every_agentic_executor()
    test_a_turn_the_vendor_reports_as_incomplete_is_failed_with_its_reason()
    test_a_turn_the_vendor_reports_as_completed_is_done_with_its_answer()
    test_completed_agent_advisory_denials_are_disclosed_without_rejecting_delivery()
    test_grok_refused_for_permission_is_failed_and_never_done()
    test_grok_agentic_arguments_come_from_the_declared_settings_and_one_shot_ones_do_not()
    test_zcode_mode_comes_from_its_declared_setting()
    test_zcode_job_records_the_model_that_ran()
    test_a_warm_codex_result_counts_as_completed_only_with_the_reported_status()
    print("OK test_agentic_executor_turn_completion")
