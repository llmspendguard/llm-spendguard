"""Kimi Code subscription lane — run spendguard's MOONSHOT (Kimi) meta prompts on the flat-fee Kimi Code plan, not
the metered Moonshot API. Mirrors subscription_exec (Claude Max) / codex_exec (ChatGPT) over the Kimi Code CLI.

  • `kimi -p <prompt> --output-format stream-json -m kimi-code/<model>` — one non-interactive run; the final
    assistant message is the text contract (stream-json cleanly separates role=assistant from meta/tool events);
  • MOONSHOT_API_KEY is STRIPPED from the child env — the CLI runs on the Kimi Code OAuth login (managed:kimi-code),
    so the call can never silently become a metered Moonshot API charge (the claude-code / codex lane guarantee);
  • accounting stays two-axis: $0 BILLED (kind='subscription', executor 'kimi-code'); plan VALUE tracked separately;
  • ALL plan models are supported — the -m alias is looked up LIVE from ~/.kimi-code/config.toml (k3, k3-256k,
    kimi-for-coding, kimi-for-coding-highspeed, and anything Moonshot adds), never a hardcoded list;
  • any failure — CLI missing, timeout, non-zero exit, empty output, plan window exhausted — returns {error} and the
    caller falls back to the metered Moonshot API: the lane can degrade, the advisor cannot break.

The CLI emits NO token usage, so tokens are ESTIMATED from character length (len//4) for the est-value axis ONLY (an
explicit proxy, marked at the call site), never a measured count — the same contract as codex's warm-daemon path.
$0 billed either way (a flat-fee plan served it). Prompt-mode only (no agent loop for meta work): a self-contained
meta prompt needs no tools, and the run happens in a throwaway CWD so an agentic step can never touch the repo.
"""
import functools
import json
import os
import pathlib
import shutil
import subprocess
from ...manage.token_operations.process_group_reaper import run_owned_lane_subprocess
import tempfile
import time
import urllib.parse
from ...store.configuration.config import cli_resolver, lane_default_timeout_s

TIMEOUT_S = lane_default_timeout_s("kimi-code")   # a default for callers that state no timeout, never a cap
_USAGE_TTL_S = 300
_usage_cache = {"at": 0.0, "val": None}
KIMI_CODE_HOME_ENV = "KIMI_CODE_HOME"
KIMI_CODE_HOME_DIRNAME = ".kimi-code"
KIMI_SERVER_DIRECTORY_NAME = "server"
KIMI_SERVER_INSTANCES_DIRECTORY_NAME = "instances"
KIMI_SERVER_TOKEN_FILENAME = "server.token"
KIMI_SERVER_INSTANCE_SUFFIX = ".json"
KIMI_SERVER_URL_SCHEME = "http"
KIMI_PROCESS_EXISTENCE_SIGNAL = 0
KIMI_STACK_OVERFLOW_DIAGNOSTIC = "RangeError: Maximum call stack size exceeded"
KIMI_REGEX_STACK_OVERFLOW_DIAGNOSTIC = "Invalid regular expression: Maximum call stack size exceeded"
from .lane_work_directories import KIMI_WORK_DIRECTORY_PREFIX


def usage():
    """Provider quota buckets from the configured Kimi CLI server, or unknown."""
    return usage_report()["buckets"]


def usage_report():
    """Documented CLI-server quota; missing local server configuration is a named gap."""
    from ... import config
    from ... import subscription_headroom_surfaces as surfaces
    settings = surfaces.subscription_surface_settings(
        "kimi_code", "SPENDGUARD_KIMI_USAGE_URL", config._cfg_get)
    settings, token, discovery_gap = discover_kimi_server_surface(settings)
    if discovery_gap:
        return {"buckets": None, "source": settings["source"], "reason": discovery_gap,
                "n": surfaces.SURFACE_UNKNOWN_SAMPLE_COUNT, "window": None,
                "uncertainty": "provider_data_unknown"}
    return surfaces.cached_subscription_surface_report(_usage_cache, _USAGE_TTL_S, lambda:
        surfaces.read_subscription_surface_report(settings, token, TIMEOUT_S,
                                                  surfaces.parse_kimi_subscription_surface,
                                                  config.ssl_context()))


def discover_kimi_server_surface(settings, kimi_home=None, process_exists=None):
    """Resolve the live Kimi web server from its instance registry and persistent auth-token file.

    Kimi writes ``<KIMI_CODE_HOME>/server/instances/<server-id>.json`` with ``pid``, ``host``,
    ``port`` and timestamps, and ``<KIMI_CODE_HOME>/server.token`` with the bearer token.  No
    observed address is retained as a fallback: an absent/stale registry is honestly unknown.
    """
    home = pathlib.Path(kimi_home) if kimi_home is not None else pathlib.Path(
        os.environ.get(KIMI_CODE_HOME_ENV) or pathlib.Path.home() / KIMI_CODE_HOME_DIRNAME)
    instance_directory = home / KIMI_SERVER_DIRECTORY_NAME / KIMI_SERVER_INSTANCES_DIRECTORY_NAME
    try:
        instance_files = sorted(instance_directory.glob(f"*{KIMI_SERVER_INSTANCE_SUFFIX}"))
    except OSError:
        return settings, None, "kimi_address_not_discoverable"
    if not instance_files:
        return settings, None, "kimi_server_not_running"

    live_instances = []
    unreadable_live_address = False
    process_probe = process_exists or kimi_server_process_exists
    for instance_file in instance_files:
        try:
            instance = json.loads(instance_file.read_text())
            pid = instance["pid"]
            if isinstance(pid, bool) or not isinstance(pid, int) or not process_probe(pid):
                continue
            host = instance["host"]
            port = instance["port"]
            started_at = instance["startedAt"]
            if (not isinstance(host, str) or not host or isinstance(port, bool) or
                    not isinstance(port, int) or port <= 0 or not isinstance(started_at, (int, float))):
                unreadable_live_address = True
                continue
            live_instances.append((started_at, host, port))
        except (OSError, ValueError, KeyError, TypeError):
            unreadable_live_address = True
    if not live_instances:
        gap = "kimi_address_not_discoverable" if unreadable_live_address else "kimi_server_not_running"
        return settings, None, gap

    _, host, port = min(live_instances)
    token_path = home / KIMI_SERVER_TOKEN_FILENAME
    try:
        token = token_path.read_text().strip()
    except OSError:
        return settings, None, "kimi_auth_token_not_discoverable"
    if not token:
        return settings, None, "kimi_auth_token_not_discoverable"
    netloc_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    resolved = dict(settings)
    resolved["url"] = urllib.parse.urlunsplit(
        (KIMI_SERVER_URL_SCHEME, f"{netloc_host}:{port}", settings["path"], "", ""))
    return resolved, token, None


def kimi_server_process_exists(pid):
    """Whether the PID recorded by Kimi's live-instance registry still exists."""
    try:
        os.kill(pid, KIMI_PROCESS_EXISTENCE_SIGNAL)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


_bin = cli_resolver("kimi", "SPENDGUARD_KIMI_BIN")


def available() -> bool:
    return _bin() is not None


def _kimi_plan_aliases():
    """The plan's -m aliases from ~/.kimi-code/config.toml ([models."kimi-code/*"] keys — the EXACT form the CLI
    requires; a bare 'k3' or 'kimi-for-coding' is rejected 'not configured in config.toml'). Read LIVE so the lane
    covers EVERY model the plan serves today and anything Moonshot adds, with no hardcoded list. {} on any read gap."""
    try:
        import tomllib
        with open(os.path.expanduser("~/.kimi-code/config.toml"), "rb") as f:
            return dict(tomllib.load(f).get("models") or {})
    except Exception:
        return {}


def _kimi_default_model():
    """The plan's own default model id (config.toml top-level `default_model`, e.g. kimi-code/kimi-for-coding), read
    LIVE — never a hardcoded id, so a plan whose default changes is tracked with no code edit. None on any read gap.
    This is the model `kimi acp` answers on (it has no model flag), so the warm lane is only used when the REQUESTED
    model resolves to it — otherwise the recorded model would not match the model that ran."""
    try:
        import tomllib
        with open(os.path.expanduser("~/.kimi-code/config.toml"), "rb") as f:
            v = tomllib.load(f).get("default_model")
        return v if isinstance(v, str) and v else None
    except Exception:
        return None


def _daemon_enabled():
    """Use the WARM `kimi acp` server (kimi_daemon) instead of cold-starting `kimi -p` per call? Env
    SPENDGUARD_KIMI_DAEMON wins, else config advisor.kimi_daemon. Default ON so batch/comprehension fan-out pays the
    ACP startup once and subsequent turns are warm; either setting can opt out. A daemon failure falls through to the
    cold `-p` path, so enabling it changes LATENCY, never AVAILABILITY."""
    from ... import config
    v = os.getenv("SPENDGUARD_KIMI_DAEMON")
    if v is not None:
        return v.strip().lower() not in ("0", "false", "no", "off")
    return bool(config._cfg_get("advisor", "kimi_daemon", True))


def _warm_model_eligible(model):
    """The warm ACP lane answers on the plan default_model (kimi acp has no model flag). It is SAFE for this call
    only when the requested model resolves to that default — i.e. the alias is unresolved (unknown/unpinned → the CLI
    uses its default on BOTH paths) or it equals the default. A specific OTHER plan model must take the cold `-p -m`
    path so the model that runs is the model that was requested (and recorded). None default → not eligible (can't
    prove equality → stay cold)."""
    default = _kimi_default_model()
    if default is None:
        return False
    alias = _kimi_model_alias(model)
    return alias is None or alias == default


def kimi_prompt_travels_as_argument(model):
    """A completion goes to the warm worker over its pipe when it can, and to a new process as an argument if not."""
    return not (_daemon_enabled() and _warm_model_eligible(model))


def kimi_prompt_command(executable, prompt, model):
    """Build the cold CLI command used both for execution and its argument-space ceiling."""
    command = [executable, "-p", prompt, "--output-format", "stream-json"]
    alias = _kimi_model_alias(model)
    if alias:
        command += ["-m", alias]
    return command


def _kimi_model_alias(model):
    """Requested model id → the Kimi Code CLI -m alias, by EXACT identity against the plan's DECLARED models (looked
    up live from config.toml): the alias key (kimi-code/k3), its bare `model` field (k3), or the requested id with a
    leading 'kimi-' provider prefix stripped (the catalog-known metered id kimi-k3 → the plan's bare model k3). Exact
    identity over a fixed candidate set is a LOOKUP, not a substring/meaning judgement — it can never silently
    resolve one model to another; an unknown or ambiguous id returns None → the CLI's own default_model, never a
    guessed model. Supports ALL plan models via their ids, and a model added to the plan works with no code change."""
    req = (model or "").split(":", 1)[-1].strip().lower()
    if not req:
        return None
    cands = {req}
    if req.startswith("kimi-"):
        cands.add(req[len("kimi-"):])                        # metered moonshot id → its plan bare-model form (kimi-k3 → k3)
    for k, rec in _kimi_plan_aliases().items():
        if k.lower() in cands or str((rec or {}).get("model", "")).lower() in cands:
            return k
    return None


def _kimi_assistant_text(stdout):
    """Parse the final Kimi assistant event through the CLI result contract."""
    from .subscription_cli_results import kimi_assistant_response_text
    return kimi_assistant_response_text(stdout)


LANE_SUPPORTS_FAILURE_CALLBACK = True


def run_prompt(prompt, system=None, model=None, timeout=TIMEOUT_S, reasoning=None, max_tokens=None,
               *, agentic=False, cwd=None, failure_callback=None):
    """→ {text, in_tok, out_tok, latency, error} from one headless plan-billed Kimi Code run. `system` is prepended
    to the prompt (kimi -p has no separate system slot). Protocol parameters reasoning/max_tokens remain accepted
    but not enforced: kimi -p exposes no effort/output-cap flag. Agentic mode does not change that guarantee.
    `model` is mapped to the matching plan alias and forwarded
    to `-m` (an unknown id → the CLI default; a bad alias makes kimi exit non-zero → the caller falls back to the
    metered API). Tokens are ESTIMATED (len//4) — the CLI emits no usage — for the est-value axis only; $0 billed."""
    from ... import execution_journal
    from . import execution_accessors
    from spendguard.manage.admission import SpendGateRefused
    kimi_exec_durable_dispatch_id = execution_journal.current_durable_execution_id()
    kimi_exec_delegate_process_runner = (execution_journal.run_durable_delegate_subprocess
                               if kimi_exec_durable_dispatch_id else run_owned_lane_subprocess)
    exe = _bin()
    if agentic and cwd is None:
        return {"error": "agentic Kimi execution requires an explicit workspace"}
    if not exe:
        return {"error": "kimi CLI not found"}
    full = (f"{system.strip()}\n\n{prompt}" if system else prompt)
    from .lane_health import refuse_uncarriable_lane_prompt
    if refusal := refuse_uncarriable_lane_prompt("kimi-code", full, model=model, as_argument=(
            agentic or kimi_prompt_travels_as_argument(model))):
        return refusal
    # ACP has a neutral workspace and cannot execute a delegated repo-editing job.
    if not agentic and not kimi_prompt_travels_as_argument(model):
        from ... import kimi_daemon
        from .subscription_cli_results import kimi_warm_prompt_result
        fan_admission = execution_accessors.bulk_fan_admission_context.get()
        standalone_clock = None
        admit_kimi_call = execution_accessors.admit_prepared_provider_call
        if fan_admission and len(fan_admission) > 2:
            task_deadlines = fan_admission[2]
        else:
            from spendguard.manage.routing import FanAdmissionClock
            effective_timeout = timeout if timeout and timeout > 0 else kimi_daemon._KimiAcpDaemon.CALL_TIMEOUT_S
            standalone_clock = FanAdmissionClock((0,), admission_bound=kimi_daemon._KimiAcpDaemon.STARTUP_TIMEOUT_S,
                                                  execution_bound=effective_timeout, monotonic=time.monotonic)
            task_deadlines = standalone_clock.task_deadlines(0)

            def admit_kimi_call(provider_request, *args):
                if not standalone_clock.record_fan_admission(0):
                    raise SpendGateRefused("kimi admission deadline expired")
                return execution_accessors.admit_prepared_provider_call(provider_request, *args)

        deadline_options = {"task_deadlines": task_deadlines}
        warm_result = kimi_warm_prompt_result(
            full, model, reasoning, timeout, kimi_exec_durable_dispatch_id,
            functools.partial(kimi_daemon.run_warm, kimi_cli_path=exe,
                              admit_prompt=admit_kimi_call, **deadline_options),
            execution_journal.append_durable_execution_evidence, task_deadlines=task_deadlines,
            failure_callback=failure_callback)
        if warm_result is not None:
            return warm_result
        if task_deadlines.execution_deadline is not None:
            timeout = max(0.0, task_deadlines.execution_deadline - time.monotonic())
            if timeout <= 0:
                return {"error": "kimi task deadline expired"}
    cmd = kimi_prompt_command(exe, full, model)
    from ... import config
    env = config.lane_exec_env(exe)   # strip EVERY provider's metered key and expose the CLI's co-located runtime; a
    #                                   kimi lane must never carry MOONSHOT_API_KEY (that would bill the metered API)
    t0 = time.monotonic()
    tmpdir = None
    try:
        if not agentic:
            tmpdir = tempfile.mkdtemp(prefix=KIMI_WORK_DIRECTORY_PREFIX)   # neutral CWD: kimi is an agentic CLI; a self-contained
        #                                                        meta prompt needs no repo, and a throwaway dir keeps an
        #                                                        agentic step from ever touching the caller's working tree
        try:
            r = kimi_exec_delegate_process_runner(cmd, admit_spawn=execution_accessors.admit_prepared_provider_call, capture_output=True, timeout=timeout, env=env,
                               cwd=cwd if agentic else tmpdir,
                               stdin=subprocess.DEVNULL)
        except SpendGateRefused:
            raise
        except subprocess.TimeoutExpired as timeout_error:
            if kimi_exec_durable_dispatch_id:
                raise
            from .subscription_cli_results import lane_timeout_failure_result
            return lane_timeout_failure_result(timeout_error, f"kimi lane timeout ({timeout}s)")
        except Exception as e:
            if kimi_exec_durable_dispatch_id:
                raise
            return {"error": str(e)}
        from .subscription_cli_results import (
            IN_TOK_SPENDGUARD_ESTIMATE, agent_turn_result, decode_lane_completed_output, kimi_agentic_turn,
        )
        r = decode_lane_completed_output(r)
        if r.returncode != 0:
            diagnostic_lines = {line.strip() for output in (r.stderr, r.stdout)
                                for line in (output or "").splitlines()}
            if diagnostic_lines.intersection((KIMI_STACK_OVERFLOW_DIAGNOSTIC,
                                              KIMI_REGEX_STACK_OVERFLOW_DIAGNOSTIC)):
                from spendguard.manage.token_operations import LANE_PROMPT_OVER_CARRYING_LIMIT
                return {"error": "kimi rejected the prompt at its program argument and environment limit",
                        "reason": LANE_PROMPT_OVER_CARRYING_LIMIT, "prompt_bytes": len(full.encode("utf-8")),
                        "carrying_limit_source": "kimi program stack overflow diagnostic",
                        "stderr": r.stderr, "stdout": r.stdout, "exit_status": r.returncode}
            return {"error": r.stderr or r.stdout or "kimi exited non-zero", "stderr": r.stderr,
                    "stdout": r.stdout, "exit_status": r.returncode}
        text = _kimi_assistant_text(r.stdout)
        result = {"text": text, "in_tok": len(full) // 4, "out_tok": len(text) // 4,   # est: the CLI returns no usage
                  "in_tok_basis": IN_TOK_SPENDGUARD_ESTIMATE,
                  "latency": time.monotonic() - t0, "error": None}
        if agentic:
            return agent_turn_result(result, *kimi_agentic_turn(r.stdout))
        return result if text.strip() else {"error": "kimi produced no assistant message", "stdout": r.stdout,
                                            "stderr": r.stderr, "exit_status": r.returncode}
    finally:
        if tmpdir:
            try:
                shutil.rmtree(tmpdir, ignore_errors=True)
            except Exception:
                pass
