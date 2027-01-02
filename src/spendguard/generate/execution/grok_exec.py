"""SuperGrok subscription lane driven by the authenticated Grok CLI."""
import json
import os
import pathlib
import queue
import shutil
import subprocess
from ...manage.token_operations.process_group_reaper import run_owned_lane_subprocess
import tempfile
import threading
import time
from ...store.configuration.config import cli_resolver, lane_default_timeout_s

TIMEOUT_S = lane_default_timeout_s("grok")   # a default for callers that state no timeout, never a cap
GROK_HOME_ENV = "GROK_HOME"
GROK_HOME_DIRNAME = ".grok"
GROK_MODELS_CACHE_FILENAME = "models_cache.json"
from .lane_work_directories import GROK_WORK_DIRECTORY_PREFIX
GROK_USAGE_SOURCE = "grok_cli"
GROK_USAGE_UNKNOWN_SAMPLE_COUNT = 0
GROK_REASONING_FLAG = "--reasoning-effort"
GROK_REASONING_DEFAULT = "low"               # lane default: Grok's floor and the chosen ~12s standard (lane_registry declares the same)
GROK_STANDARD_REASONING_FLOOR = "minimal"    # the STANDARD ordinal floor (reasoning_equivalence STANDARD_LEVELS[0]); Grok has no spelling below 'low'
GROK_LEADER_DIRECTORY_PREFIX = "spendguard-grok-leaders-"
GROK_LEADER_SOCKET_FILENAME_TEMPLATE = "leader-{index}.sock"
GROK_LEADER_SOCKET_FLAG = "--leader-socket"
GROK_NON_AGENTIC_FLAGS = ("--disable-web-search", "--no-subagents", "--no-plan")
GROK_OUTPUT_FORMAT_FLAG = "--output-format"
GROK_AGENTIC_OUTPUT_FORMAT = "json"
GROK_PERMISSION_MODE_FLAG = "--permission-mode"
GROK_SANDBOX_FLAG = "--sandbox"
GROK_BUILTIN_TOOLS_FLAG = "--tools"
GROK_DISABLED_BUILTIN_TOOLS = ""


class _GrokLeaderSocketPool:
    """Reusable socket identities that grow when every warm leader is busy."""

    def __init__(self, capacity):
        self.capacity = capacity
        self._directory = pathlib.Path(tempfile.mkdtemp(prefix=GROK_LEADER_DIRECTORY_PREFIX))
        # The queue holds idle identities only; its size never limits active calls.
        self._available = queue.SimpleQueue()
        # A new identity needs a unique index even when several calls arrive together.
        self._lock = threading.Lock()
        self._socket_paths = list(
            self._directory / GROK_LEADER_SOCKET_FILENAME_TEMPLATE.format(index=index)
            for index in range(capacity)
        )
        for socket_path in self._socket_paths:
            self._available.put(socket_path)

    def acquire_grok_leader_socket(self):
        # Reusing a warm identity avoids a new leader when one is already idle.
        try:
            return self._available.get_nowait()
        except queue.Empty:
            with self._lock:
                # Keep overflow identities for the same shutdown cleanup as the warm set.
                socket_path = self._directory / GROK_LEADER_SOCKET_FILENAME_TEMPLATE.format(
                    index=len(self._socket_paths))
                self._socket_paths.append(socket_path)
                return socket_path

    def release_grok_leader_socket(self, socket_path):
        self._available.put(socket_path)

    def reap(self, deadline=None):
        executable = _bin()
        if executable:
            for socket_path in tuple(self._socket_paths):
                kill_timeout = TIMEOUT_S
                if deadline is not None:
                    from spendguard.store.configuration import remaining_package_exit_grace
                    kill_timeout = min(kill_timeout, remaining_package_exit_grace(deadline))
                    if kill_timeout <= 0:
                        break
                try:
                    subprocess.run(
                        [executable, GROK_LEADER_SOCKET_FLAG, str(socket_path), "leader", "kill"],
                        capture_output=True, text=True, timeout=kill_timeout, stdin=subprocess.DEVNULL,
                    )
                except Exception:
                    pass
        shutil.rmtree(self._directory, ignore_errors=True)


_grok_leader_pool = None
_grok_leader_pool_stopped = False
_grok_leader_pool_lock = threading.Lock()

# After the exit stop reaped the pool, a late completion is REFUSED with a recorded reason: a
# leader spawned now is one no exit hook still reaps.
GROK_EXIT_STOPPED_REFUSAL = "grok leader pool stopped at package exit; the completion is refused, not run on an unreaped leader"


def stop_grok_leader_pool_at_exit(deadline=None):
    """Reap the leader pool inside the shared exit grace; later completions are refused."""
    global _grok_leader_pool_stopped
    with _grok_leader_pool_lock:
        _grok_leader_pool_stopped = True
        pool = _grok_leader_pool
    if pool is not None:
        pool.reap(deadline=deadline)


def _reset_grok_leader_pool_in_child():
    """The forked child builds — and reaps — its OWN pool; the inherited one is the parent's."""
    global _grok_leader_pool, _grok_leader_pool_stopped, _grok_leader_pool_lock
    _grok_leader_pool = None
    _grok_leader_pool_stopped = False
    _grok_leader_pool_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_grok_leader_pool_in_child)


def _warm_grok_leader_pool():
    """Create the process-wide warm helper pool; None after the exit stop."""
    global _grok_leader_pool, _grok_leader_pool_stopped
    if _grok_leader_pool is None or _grok_leader_pool_stopped:
        with _grok_leader_pool_lock:
            if _grok_leader_pool_stopped:
                return None
            if _grok_leader_pool is None:
                from ... import config
                pool = _GrokLeaderSocketPool(config.grok_warm_leader_pool_size())
                from spendguard.store.configuration import (
                    EXIT_PHASE_LEDGER_WORKERS, register_configured_package_exit_stop,
                )
                if not register_configured_package_exit_stop(
                        "grok_leader_pool_reap", EXIT_PHASE_LEDGER_WORKERS, stop_grok_leader_pool_at_exit):
                    _grok_leader_pool_stopped = True   # the exit stop already ran: hand out no pool
                    pool.reap()
                    return None
                _grok_leader_pool = pool
    return _grok_leader_pool


_bin = cli_resolver("grok", "SPENDGUARD_GROK_BIN")


def available() -> bool:
    return _bin() is not None


def _grok_models_cache_path():
    home = pathlib.Path(os.environ.get(GROK_HOME_ENV) or pathlib.Path.home() / GROK_HOME_DIRNAME)
    return home / GROK_MODELS_CACHE_FILENAME


def _grok_model_records():
    """Read the CLI's live model cache; absent or malformed cache means no declared models."""
    try:
        document = json.loads(_grok_models_cache_path().read_text())
        models = document.get("models")
        return models if isinstance(models, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _grok_model_alias(model):
    """Exact requested-id lookup against the CLI cache; unknown ids fail closed."""
    requested = (model or "").split(":", 1)[-1].strip()
    if not requested:
        return None
    return requested if requested in _grok_model_records() else None


def usage():
    """The Grok CLI exposes no documented quota endpoint; availability remains non-blocking UNKNOWN."""
    return None


def grok_headroom_report():
    """Reader-wired UNKNOWN quota report without affecting lane servability."""
    return {"buckets": None, "source": GROK_USAGE_SOURCE, "reason": "grok_usage_endpoint_not_exposed",
            "n": GROK_USAGE_UNKNOWN_SAMPLE_COUNT, "window": None,
            "uncertainty": "provider_data_unknown"}


HEADROOM_REPORT_READER = grok_headroom_report


def _grok_effort(level):
    """Map a STANDARD ordinal reasoning level → the Grok CLI's own effort scale (like codex_exec._codex_effort).

    Grok ``-p`` accepts low|medium|high|xhigh and has NO spelling below ``low``, so the STANDARD floor
    ``minimal`` maps to Grok's floor ``low``; the rest pass through and the CLI validates them (a bad value
    fails fast). An omitted level uses the lane's ``low`` default (the ~12s standard). lane_registry declares
    the same default and level set for the surface/router, and the lane test asserts the two agree.
    """
    requested = (level or "").strip().lower()
    if not requested:
        return GROK_REASONING_DEFAULT
    return GROK_REASONING_DEFAULT if requested == GROK_STANDARD_REASONING_FLOOR else requested


def _begin_non_agentic_grok_completion(command):
    """Reserve a warm leader socket and a scratch directory for the lean non-agentic completion path.

    Returns ``(extended_command, completion_context)`` where the context carries the resources the caller
    releases in its ``finally`` block via :func:`_finish_grok_completion`; ``None`` when the exit stop
    already reaped the pool (the caller refuses the completion with the recorded reason).
    """
    leader_pool = _warm_grok_leader_pool()
    if leader_pool is None:
        return None
    leader_socket_path = leader_pool.acquire_grok_leader_socket()
    extended_command = command + [GROK_LEADER_SOCKET_FLAG, str(leader_socket_path), *GROK_NON_AGENTIC_FLAGS,
                                  GROK_BUILTIN_TOOLS_FLAG, GROK_DISABLED_BUILTIN_TOOLS]
    neutral_directory = tempfile.mkdtemp(prefix=GROK_WORK_DIRECTORY_PREFIX)
    return extended_command, {"leader_pool": leader_pool, "leader_socket_path": leader_socket_path,
                              "neutral_directory": neutral_directory}


def _finish_grok_completion(completion_context):
    """Release the warm leader socket and remove the scratch directory a non-agentic completion reserved."""
    if completion_context is None:
        return
    completion_context["leader_pool"].release_grok_leader_socket(completion_context["leader_socket_path"])
    shutil.rmtree(completion_context["neutral_directory"], ignore_errors=True)


def _grok_agentic_arguments():
    """Report the turn's outcome as JSON, and run tools unattended inside the declared sandbox."""
    from ...store.configuration import declared_setting_value
    return [GROK_OUTPUT_FORMAT_FLAG, GROK_AGENTIC_OUTPUT_FORMAT,
            GROK_PERMISSION_MODE_FLAG, declared_setting_value("delegate", "grok_permission_mode"),
            GROK_SANDBOX_FLAG, declared_setting_value("delegate", "grok_sandbox_profile")]


def _grok_run_result(completed, full_prompt, started_at, agentic):
    """Shape one zero-exit run; an agentic one also says how Grok reported the end of its turn."""
    from .subscription_cli_results import IN_TOK_SPENDGUARD_ESTIMATE, agent_turn_result, grok_agentic_turn
    if agentic:
        response_text, turn_status, turn_detail = grok_agentic_turn(completed.stdout, completed.stderr)
    else:
        response_text = completed.stdout.strip()
    result = {"text": response_text, "in_tok": len(full_prompt) // 4,
              "in_tok_basis": IN_TOK_SPENDGUARD_ESTIMATE,
              "out_tok": len(response_text) // 4, "latency": time.monotonic() - started_at,
              "error": None if agentic or response_text else "grok produced no response"}
    if agentic:
        return agent_turn_result(result, turn_status, turn_detail)
    return result if response_text else {"error": result["error"]}


LANE_SUPPORTS_SCHEMA_OPTION = True


def run_prompt(prompt, system=None, model=None, timeout=TIMEOUT_S, reasoning=None, max_tokens=None,
               *, agentic=False, cwd=None, schema=None):
    """Run one authenticated headless Grok CLI completion and return the subscription result contract.

    ``max_tokens`` is accepted for the shared lane-executor contract, but Grok ``-p`` exposes no output-cap flag.
    """
    from ... import execution_journal
    from . import execution_accessors
    from spendguard.manage.admission import SpendGateRefused
    if not agentic and _grok_leader_pool_stopped:
        return {"text": None, "error": GROK_EXIT_STOPPED_REFUSAL}
    durable_id = execution_journal.current_durable_execution_id()
    process_runner = (execution_journal.run_durable_delegate_subprocess if durable_id else run_owned_lane_subprocess)
    executable = _bin()
    if agentic and cwd is None:
        return {"error": "agentic Grok execution requires an explicit workspace"}
    if not executable:
        return {"error": "grok CLI not found"}
    full_prompt = f"{system.strip()}\n\n{prompt}" if system else prompt
    if schema is not None:
        from .schema import plan_cli_prompt_with_schema
        full_prompt = plan_cli_prompt_with_schema(full_prompt, schema)
    model_alias = _grok_model_alias(model)
    if model and not model_alias:
        return {"error": "requested model is not declared by the Grok CLI cache"}
    from .lane_health import refuse_uncarriable_lane_prompt
    if refusal := refuse_uncarriable_lane_prompt("grok", full_prompt, as_argument=True):
        return refusal
    command = [executable, "-p", full_prompt]
    if model_alias:
        command += ["-m", model_alias]
    command += [GROK_REASONING_FLAG, _grok_effort(reasoning)]   # _grok_effort always yields an effort (low default)
    schema_option_reason = None
    schema_option_index = None
    if schema is not None:
        from .schema import (installed_schema_option_fact, plan_cli_schema_text,
                             rejected_schema_option_diagnostic, PLAN_JSON_SCHEMA_OPTION)
        if installed_schema_option_fact(executable, PLAN_JSON_SCHEMA_OPTION):
            schema_option_index = len(command)
            command += [PLAN_JSON_SCHEMA_OPTION, plan_cli_schema_text(schema)]
        else:
            schema_option_reason = "installed Grok CLI lacks --json-schema; prompt and local check used"
    from ... import config
    if agentic:
        command += _grok_agentic_arguments()
    environment = config.lane_exec_env(executable)
    started_at = time.monotonic()
    completion_context = None
    run_directory = cwd
    if not agentic:
        begun = _begin_non_agentic_grok_completion(command)
        if begun is None:
            return {"text": None, "error": GROK_EXIT_STOPPED_REFUSAL}
        command, completion_context = begun
        run_directory = completion_context["neutral_directory"]
    from .subscription_cli_results import decode_lane_completed_output
    try:
        try:
            completed = decode_lane_completed_output(process_runner(
                command, admit_spawn=execution_accessors.admit_prepared_provider_call, capture_output=True, timeout=timeout,
                env=environment, stdin=subprocess.DEVNULL,
                                       cwd=run_directory))
            if schema_option_index is not None and rejected_schema_option_diagnostic(
                    executable, PLAN_JSON_SCHEMA_OPTION, completed):
                schema_option_reason = "installed Grok CLI rejected --json-schema; prompt and local check used"
                plain_command = command[:schema_option_index] + command[schema_option_index + 2:]
                completed = decode_lane_completed_output(process_runner(
                    plain_command, admit_spawn=execution_accessors.admit_prepared_provider_call,
                    capture_output=True, timeout=max(0, timeout - (time.monotonic() - started_at)),
                    env=environment, stdin=subprocess.DEVNULL, cwd=run_directory))
        except SpendGateRefused:
            raise
        except subprocess.TimeoutExpired:
            if durable_id:
                raise
            return {"error": f"grok lane timeout ({timeout}s)", "timed_out": True}
        except Exception as error:
            if durable_id:
                raise
            return {"error": str(error)}
        if completed.returncode != 0:
            return {"error": completed.stderr or completed.stdout or "grok exited non-zero",
                    "exit_status": completed.returncode}
        result = _grok_run_result(completed, full_prompt, started_at, agentic)
        if schema_option_reason:
            result["schema_fallback_reason"] = schema_option_reason
        return result
    finally:
        _finish_grok_completion(completion_context)
