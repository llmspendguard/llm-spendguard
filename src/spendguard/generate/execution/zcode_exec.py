"""Authenticated ZCode coding-plan CLI executor for the zai agentic lane."""

import json
import pathlib
import shutil
import subprocess
from ...manage.token_operations.process_group_reaper import run_owned_lane_subprocess
import tempfile
import time
from ...store.configuration.config import cli_resolver, lane_default_timeout_s


TIMEOUT_S = lane_default_timeout_s("zai-coding")   # a default for callers that state no timeout, never a cap
ZCODE_BIN_ENV = "SPENDGUARD_ZCODE_BIN"
ZCODE_CONFIG_PATH = pathlib.Path.home() / ".zcode" / "cli" / "config.json"
ZCODE_COMPLETION_MODE = "plan"
ZCODE_JSON_ARGUMENTS = ("--json",)
ZCODE_EVENT_STREAM_ARGUMENTS = ("--output-format", "stream-json")   # accepted by the CLI, absent from its --help
from .lane_work_directories import ZCODE_WORK_DIRECTORY_PREFIX
from .subscription_cli_results import vendor_input_token_basis


_bin = cli_resolver("zcode", ZCODE_BIN_ENV)


def available() -> bool:
    return _bin() is not None


def auth_status() -> dict:
    return {"authed": bool(_bin()) and ZCODE_CONFIG_PATH.exists()}


def _zcode_run_result(completed, started_at, agentic):
    """Shape one zero-exit run; an agentic one also says how ZCode reported the end of its turn and its model."""
    from .subscription_cli_results import agent_turn_result, zcode_agentic_turn
    try:
        if agentic:
            document, turn_status, turn_detail, served_model = zcode_agentic_turn(completed.stdout, completed.stderr)
        else:
            document = json.loads(completed.stdout)
        response_text = (document.get("response") or "").strip()
        usage = document.get("usage") or {}
        in_tok = int(usage.get("inputTokens") or 0)
        out_tok = int(usage.get("outputTokens") or 0)
    except (ValueError, TypeError, AttributeError):
        return {"error": "zcode produced no parseable response"}
    result = {"text": response_text, "in_tok": in_tok, "out_tok": out_tok,
              "in_tok_basis": vendor_input_token_basis(in_tok),
              "latency": time.monotonic() - started_at,
              "error": None if agentic or response_text else "zcode produced no parseable response"}
    if agentic:
        return agent_turn_result({**result, "served_model": served_model}, turn_status, turn_detail)
    return result if response_text else {"error": result["error"]}


def run_prompt(prompt, system=None, model=None, timeout=TIMEOUT_S, reasoning=None, max_tokens=None,
               *, agentic=False, cwd=None) -> dict:
    """Run a headless ZCode turn; its own settings file selects the model.

    The CLI has no model option, so ``model`` cannot be applied. An agentic result names the model that ran, from
    ZCode's own events, as ``served_model`` (None when ZCode did not name one).
    """
    from ... import config, execution_journal
    from ...store.configuration import declared_setting_value
    from . import execution_accessors
    from spendguard.manage.admission import SpendGateRefused
    durable_id = execution_journal.current_durable_execution_id()
    process_runner = execution_journal.run_durable_delegate_subprocess if durable_id else run_owned_lane_subprocess
    executable = _bin()
    if agentic and cwd is None:
        return {"error": "agentic ZCode execution requires an explicit workspace"}
    if not executable:
        return {"error": "zcode CLI not found"}

    full_prompt = f"{system.strip()}\n\n{prompt}" if system else prompt
    from .lane_health import refuse_uncarriable_lane_prompt
    if refusal := refuse_uncarriable_lane_prompt("zai-coding", full_prompt, as_argument=True):
        return refusal
    mode = declared_setting_value("delegate", "zcode_mode") if agentic else ZCODE_COMPLETION_MODE
    command = [executable, "--mode", mode, *(ZCODE_EVENT_STREAM_ARGUMENTS if agentic else ZCODE_JSON_ARGUMENTS),
               "--prompt", full_prompt]
    if cwd:
        command += ["--cwd", cwd]

    environment = config.lane_exec_env(executable)
    started_at = time.monotonic()
    neutral_directory = None
    run_directory = cwd
    if not agentic:
        neutral_directory = tempfile.mkdtemp(prefix=ZCODE_WORK_DIRECTORY_PREFIX)
        run_directory = neutral_directory
    from .subscription_cli_results import decode_lane_completed_output
    try:
        try:
            completed = decode_lane_completed_output(process_runner(
                command, admit_spawn=execution_accessors.admit_prepared_provider_call, capture_output=True, timeout=timeout,
                                       env=environment, stdin=subprocess.DEVNULL, cwd=run_directory))
        except SpendGateRefused:
            raise
        except subprocess.TimeoutExpired:
            if durable_id:
                raise
            return {"error": f"zcode lane timeout ({timeout}s)", "timed_out": True}
        except Exception as error:
            if durable_id:
                raise
            return {"error": str(error)}

        if completed.returncode != 0:
            return {"error": completed.stderr or completed.stdout or "zcode exited non-zero",
                    "exit_status": completed.returncode}
        return _zcode_run_result(completed, started_at, agentic)
    finally:
        if neutral_directory is not None:
            shutil.rmtree(neutral_directory, ignore_errors=True)
