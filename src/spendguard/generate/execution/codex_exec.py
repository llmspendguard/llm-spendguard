"""Codex subscription lane — run spendguard's OPENAI-model meta prompts on the ChatGPT plan (Pro/Plus),
mirroring subscription_exec (the Anthropic/Max lane) over the Codex CLI.

  • `codex exec <prompt> --json --output-last-message <file>` — one non-interactive run: the final
    agent message lands in the file (the text contract), the JSONL event stream on stdout carries
    token usage when the CLI version emits it;
  • OPENAI_API_KEY is STRIPPED from the child env — the CLI runs on the ChatGPT plan login, so the
    call can never silently become a metered API charge (exactly the claude-code lane's guarantee);
  • accounting stays two-axis: $0 BILLED (kind='subscription', executor 'codex'); plan VALUE is
    counted by the existing codex est-value pipeline from the session logs;
  • any failure — CLI missing, timeout, non-zero exit, empty output, plan window exhausted — returns
    {error} and the caller falls back (pool → API): the lane can degrade, the advisor cannot break.

LIVE-VERIFY PENDING: the Codex CLI is not installed on the dev machine, so this lane is verified
structurally (offline stubs encode the documented `codex exec` interface); the defensive parse +
fallback mean an interface mismatch degrades to the API path rather than erroring. Usage extraction
matches FIELD NAMES anywhere in the event stream (mechanical extraction, tolerant of event-schema
drift across CLI versions) — absent usage records 0 tokens, never a guess.

TWO PATHS, TWO USAGE CONTRACTS (so the "never a guess" line is not read too broadly): the EXEC path
(`codex exec --json`) carries real usage in the event stream → measured, or 0 when absent, never guessed. The
WARM-DAEMON path (`codex mcp-server`) returns the answer TEXT but NO token usage, so it ESTIMATES tokens from
character length (len//4) for the est-value axis ONLY — an explicit proxy, marked at the call site, never a
measured count. $0 billed either way (a flat-fee plan served it).

Doctrine note: prompt-mode ONLY, same as the claude-code lane — no tools, no agent loop for meta work.
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
import logging
import threading
import contextlib
from ...store.configuration.config import cli_resolver, lane_default_timeout_s
from pathlib import Path
from ...execution_journal import (
    _protect_durable_execution_io,
    capture_execution_codex_thread as capture_execution_codex_thread,
    hold_execution_codex_session as hold_execution_codex_session,
    reap_execution_codex_sessions as reap_execution_codex_sessions,
    settle_execution_codex_session as settle_execution_codex_session,
)

CODEX_MCP_SCAN_INTERVAL_S = 0.05
CODEX_MCP_EXIT_WAIT_S = 1.0
CODEX_ORPHAN_PARENT_PID = 1
from ...store.configuration.codex_mcp_configuration import (
    CODEX_CONFIG_FILENAME as CODEX_CONFIG_FILENAME, CODEX_DEFAULT_HOME as CODEX_DEFAULT_HOME, parse_codex_mcp_entry,
    read_codex_mcp_configuration, resolve_codex_configuration_home,
)
CODEX_DELEGATE_MCP_ALLOWLIST_KEY = "codex_delegate_mcp_allowlist"
CODEX_MCP_SERVER_DISABLED_OVERRIDE = 'mcp_servers.{server}={{{transport}={value},enabled=false}}'
CODEX_PLUGIN_CACHE_PARTS = ("plugins", "cache")
CODEX_PLUGIN_MCP_FILENAME = ".mcp.json"
CODEX_MCP_DEFAULT_URL_PORTS = {"http": 80, "https": 443}
from .execution_accessors import CODEX_APP_SERVER_RATE_LIMITS_METHOD, CODEX_POOL_WORKER_PREFIX
from .lane_health import _codex_auth_failure
from .subscription_cli_results import agent_turn_result, codex_agentic_turn, codex_warm_turn_completion
from ...store.reference_data import AgentTurn
from .lane_work_directories import CODEX_EXEC_WORK_DIRECTORY_PREFIX
CODEX_USAGE_UNKNOWN_SAMPLE_COUNT = 0
CODEX_DELEGATE_OUTPUT_FILENAME = "delegate-final.txt"
CODEX_CONFIG_OVERRIDE_FLAG = "--config"
CODEX_DELEGATE_READ_ONLY_APPROVAL_MODE = "auto"
CODEX_MCP_TOOL_APPROVAL_OVERRIDE_TEMPLATE = 'mcp_servers.{server}.tools.{tool}.approval_mode="{mode}"'
CODEX_DELEGATE_REQUIRED_MCP_READ_ONLY_TOOLS = {
    "symgrep": ("search", "indexed_roots"),
    "7thsense": ("find", "ask", "index_queue_status", "profile"),
    "honestreview": ("warm_daemon_metadata",),
    "spendguard": (),
}
CODEX_DELEGATE_REQUIRED_MCP_SERVERS = tuple(CODEX_DELEGATE_REQUIRED_MCP_READ_ONLY_TOOLS)
CODEX_POOL_DIRECTORY = "codex-daemon-workers"
CODEX_POOL_AUTH_FILENAME = "auth.json"
CODEX_POOL_CONFIG_FILENAME = "config.toml"
CODEX_POOL_PRIVATE_FILE_MODE = 0o600
CODEX_POOL_PRIVATE_DIRECTORY_MODE = 0o700
CODEX_POOL_CREDENTIAL_STORE_KEY = "cli_auth_credentials_store"
CODEX_POOL_CREDENTIAL_STORE_VALUE = "file"


def _codex_stdio_reap_policy(env, cwd=None):
    """Read transport boundaries from the same config home as the child. Fail closed."""
    from urllib.parse import urlparse
    servers, _ = read_codex_mcp_configuration(env)
    signatures, ports = [], set()
    launch_cwd = cwd or os.getcwd()
    search_path = os.pathsep.join(os.path.join(launch_cwd, entry) if not os.path.isabs(entry) else entry
                                 for entry in env.get("PATH", os.defpath).split(os.pathsep))
    for server in servers.values():
        if server.transport == "http":
            url = urlparse(server.url)
            ports.add(url.port or CODEX_MCP_DEFAULT_URL_PORTS[url.scheme])
        else:
            command, *args = server.argv
            if os.path.dirname(command) and not os.path.isabs(command):
                command = os.path.join(launch_cwd, command)
            executable = shutil.which(command, path=search_path) or command
            signatures.append((os.path.realpath(executable), tuple(args)))
    return signatures, ports


def _captured_codex_stdio_is_reapable(proc, birth, policy):
    """Verify captured identity and protect configured network transports.

    The create_time recycle guard needs no psutil-version stamp: `birth` was read by THIS same
    process earlier in the same sweep, so the stamping and comparing psutil are identical and the
    cross-version create_time skew that owner_liveness.classify_recorded_owner_liveness guards
    against cannot arise here.
    """
    import psutil
    signatures, ports = policy
    try:
        argv = proc.cmdline()
    except SystemError:
        # psutil on macOS can fail while reading an exiting process's procargs.
        return False
    if proc.create_time() != birth or not argv:
        return False
    from ...manage.token_operations.mcp_launcher_identity import configured_mcp_argv_matches
    if not any(configured_mcp_argv_matches((exe, *args), argv)
               for exe, args in signatures):
        return False
    sockets = proc.net_connections(kind="inet")
    if any(conn.status == psutil.CONN_LISTEN or
           (conn.laddr and conn.laddr.port in ports) for conn in sockets):
        return False
    return proc.create_time() == birth


def _reap_captured_codex_stdio(captured, policy):
    """Reap captured identities only through the shared owner/peer and group safety checks."""
    import psutil
    from ...manage.token_operations.mcp_orphan_inventory import scan_configured_mcp_orphans

    signatures, _ports = policy
    commands = {str(index): [exe, *args] for index, (exe, args) in enumerate(signatures)}

    def captured_identity_is_current(pid):
        if pid not in captured:
            return False
        try:
            return _captured_codex_stdio_is_reapable(psutil.Process(pid), captured[pid], policy)
        except psutil.Error:
            return False

    candidates = scan_configured_mcp_orphans(
        execute=True, command_reader=lambda: commands, candidate_guard=captured_identity_is_current)
    reaped = sum(candidate["killed"] for candidate in candidates)
    logging.getLogger(__name__).info("cold codex MCP cleanup: captured=%d reaped=%d", len(captured), reaped)
    return reaped


@_protect_durable_execution_io
def _run_cold_codex_with_reaper(cmd, timeout, env, cwd):
    """Observe only this Popen's descendants; cleanup cannot alter the run result.

    Polling never guesses attribution: descendants missed before reparenting are
    deliberately left alone. There is no global signature-based sweep.
    """
    import psutil
    from ... import config, execution_journal
    child_environment = {**env, config.CODEX_LEASE_ACTIVE_ENV: "1"}
    dispatch_id = execution_journal.current_durable_execution_id()
    captured = {}
    stop = threading.Event()
    logger = logging.getLogger(__name__)
    try:
        policy = _codex_stdio_reap_policy(child_environment, cwd=cwd)
    except Exception:
        logger.exception("cold codex MCP cleanup: config unavailable; failures=1")
        raise
    with contextlib.ExitStack() as evidence_streams:
        paths = execution_journal.durable_execution_payload_paths(dispatch_id) if dispatch_id else None
        stdout_target = evidence_streams.enter_context(paths["stdout"].open("ab")) if paths else subprocess.PIPE
        stderr_target = evidence_streams.enter_context(paths["stderr"].open("ab")) if paths else subprocess.PIPE
        spawn_started = time.monotonic()
        from ...manage.token_operations.process_group_reaper import spawn_recorded_lane_process
        # A cold Codex run may launch a tree of tools and tests, so measure it with agent jobs.
        child = evidence_streams.enter_context(spawn_recorded_lane_process(
            cmd, lane=os.path.basename(cmd[0]), kind="agent", workdir=cwd,
            stdout=stdout_target, stderr=stderr_target, text=True,
            admit_spawn=_execution_accessors.admit_prepared_provider_call,
            env=child_environment, stdin=subprocess.DEVNULL, cwd=cwd, start_new_session=True))
        spawn_ms = (time.monotonic() - spawn_started) * 1000
        if dispatch_id:
            from ...manage.token_operations.delegate_phase_evidence import write_delegate_process_phase_evidence
            write_delegate_process_phase_evidence(paths["stdout"], {"spawn_ms": spawn_ms, "startup_scope": "cold job"})
            execution_journal.bind_durable_execution_child(dispatch_id, child.pid)
        def _capture_cold_codex_descendants(root):
            try:
                while not stop.is_set():
                    try:
                        descendants = list(root.children(recursive=True))
                    except (psutil.NoSuchProcess, psutil.AccessDenied) as root_error:
                        if root_error.pid == root.pid and not root.is_running():
                            logger.debug("cold codex MCP descendant capture: root exited")
                            return
                        raise
                    for descendant in descendants:
                        try:
                            captured[descendant.pid] = descendant.create_time()
                        except psutil.NoSuchProcess:
                            if descendant.is_running():
                                raise
                    stop.wait(CODEX_MCP_SCAN_INTERVAL_S)
            except Exception:
                logger.error("cold codex MCP descendant capture stopped", exc_info=True)

        tracker = None
        try:
            # Construct before communicate can reap the root, preventing PID-reuse attribution.
            root = psutil.Process(child.pid)
            tracker = threading.Thread(target=_capture_cold_codex_descendants, args=(root,), daemon=True)
            tracker.start()
        except Exception:
            tracker = None
            logger.warning("cold codex MCP capture unavailable", exc_info=True)
        try:
            stdout, stderr = child.communicate(timeout=timeout)
            if paths:
                write_delegate_process_phase_evidence(paths["stdout"], {"spawn_ms": spawn_ms,
                    "completion_ms": (time.monotonic() - spawn_started) * 1000, "startup_scope": "cold job"})
                for evidence in (stdout_target, stderr_target):
                    evidence.flush()
                    os.fsync(evidence.fileno())
                execution_journal.persist_durable_execution_payload(dispatch_id, exit_code=child.returncode)
                stdout = paths["stdout"].read_text(encoding="utf-8")
                stderr = paths["stderr"].read_text(encoding="utf-8")
            return subprocess.CompletedProcess(cmd, child.returncode, stdout, stderr)
        except subprocess.TimeoutExpired as error:
            child.kill()
            # Don't drain inherited pipes before cleanup: an orphan may hold stderr open.
            child.wait()
            if dispatch_id:
                execution_journal.persist_durable_execution_payload(dispatch_id, exit_code=child.returncode)
                stdout_target.flush()
                error.output = paths["stdout"].read_text(encoding="utf-8")
            raise
        finally:
            try:
                stop.set()
                if tracker is not None:
                    tracker.join()
                if child.poll() is not None:
                    _reap_captured_codex_stdio(captured, policy)
            except Exception:
                logger.exception("cold codex MCP cleanup failed: failures=1")
                raise

TIMEOUT_S = lane_default_timeout_s("codex")   # a default for callers that state no timeout, never a cap
CODEX_EXEC_SUBCOMMAND = "exec"
CODEX_EXEC_RESUME_SUBCOMMAND = "resume"
CODEX_SANDBOX_FLAG = "--sandbox"
CODEX_JSON_FLAG = "--json"
CODEX_OUTPUT_LAST_MESSAGE_FLAG = "--output-last-message"
CODEX_SKIP_REPOSITORY_CHECK_FLAG = "--skip-git-repo-check"
CODEX_MODEL_FLAG = "--model"
CODEX_AGENTIC_APPROVAL_FLAG = "--approve-for-me"
_USAGE_TTL_S = 300            # the codex rate-limit log is re-read at most this often (shared cache adds reset-boundary)
_AUTH_RECHECK_BACKOFF_S = 0.75  # a non-zero `codex login status` is confirmed once (transient vs real logout) before False
_TOKEN_EXPIRY_MARGIN_S = 120    # a token within this of its own exp is not treated as still-valid (leave room to refresh)
_ABSENT_CONFIRM_TRIES = 3       # a momentarily-ABSENT auth.json (non-atomic refresh rewrite) is confirmed over this many
#                                 short reads before it is called a real logout — an absent flicker is NOT 'logged out'


def _codex_delegate_read_only_tool_approval_arguments():
    """Build per-invocation auto-approval overrides solely from the delegated MCP SSOT."""
    from ... import config
    allowed = config._cfg_get("advisor", CODEX_DELEGATE_MCP_ALLOWLIST_KEY, [])
    arguments = []
    for server, tools in CODEX_DELEGATE_REQUIRED_MCP_READ_ONLY_TOOLS.items():
        if server not in allowed:
            continue
        for tool in tools:
            override = CODEX_MCP_TOOL_APPROVAL_OVERRIDE_TEMPLATE.format(
                server=server, tool=tool, mode=CODEX_DELEGATE_READ_ONLY_APPROVAL_MODE)
            arguments.extend((CODEX_CONFIG_OVERRIDE_FLAG, override))
    return arguments


def _validate_codex_exec_approval_boundary(command):
    """Reject the Codex CLI flag pair that the CLI itself defines as mutually exclusive."""
    if CODEX_AGENTIC_APPROVAL_FLAG in command and CODEX_SANDBOX_FLAG in command:
        raise ValueError(
            f"codex {CODEX_EXEC_SUBCOMMAND} cannot combine {CODEX_AGENTIC_APPROVAL_FLAG} "
            f"with {CODEX_SANDBOX_FLAG}"
        )
    return command


def _token_unexpired(now=None, margin=None):
    """Authoritative STRUCTURAL check: is the Codex plan token on disk present and not past its own expiry? Reads
    ${CODEX_HOME:-~/.codex}/auth.json and decodes the access_token JWT's `exp` claim — PARSING a fixed-format field
    (the exp integer), never a judgement about prose. Returns True when a token is present AND exp is more than
    `margin` seconds in the future; False when present but within `margin` of (or past) exp; None when it cannot be
    determined (home/file/field absent or unparseable) so a can't-read is NEVER mistaken for a logout.

    `margin` defaults to _TOKEN_EXPIRY_MARGIN_S — headroom for 'is this token safe to RELY ON for a call that may run a
    while'. For the LOGOUT decision pass margin=0: a token whose exp is still in the FUTURE means LOGGED IN (a refresh
    is merely imminent), NOT logged out. The default margin reported a valid near-exp token as False, which fired the
    'codex lane LOGGED OUT' banner in the ~2min window before every hourly token refresh — the recurring false toast.
    The token's own exp is the DEFINITIVE 'am I logged in' signal, beating a `codex login status` subprocess that races
    the refresh. $0, never raises."""
    import base64
    try:
        home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
        with open(os.path.join(home, "auth.json")) as fh:
            tok = ((json.load(fh).get("tokens") or {}).get("access_token")) or ""
        parts = tok.split(".")
        if len(parts) < 2:
            return None
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        if not exp:
            return None
        _m = _TOKEN_EXPIRY_MARGIN_S if margin is None else margin
        # The token expiration claim is an absolute wall-clock instant.
        return (float(exp) - (now if now is not None else time.time())) > _m
    except Exception:
        return None
_usage_cache = {"at": 0.0, "val": None}


_bin = cli_resolver("codex", "SPENDGUARD_CODEX_BIN")


def available() -> bool:
    return _bin() is not None


def auth_status(timeout=20):
    """DEFINITIVE plan-login state from the CLI's OWN status command → {"authed": True|False|None}. `codex login
    status` EXITS 0 when signed in and non-zero when not — a STRUCTURAL signal (the process exit code), read
    directly, never a regex on its printed prose. True/False from returncode when the CLI answers; None when it
    can't be determined (CLI absent, timeout) so a can't-check is NEVER mistaken for a positive logout.

    A SINGLE non-zero exit is a TRANSIENT under process contention (many codex spawns racing on the auth/refresh
    file), NOT a logout — so a non-zero is CONFIRMED by one re-check before being reported False: a real logout
    stays non-zero on both attempts, a transient recovers on the second. Without this, one flapping status call
    fired a persistent 'logged out (re-login)' banner while the 10-day token was in fact valid, and the banner then
    re-notified every 30 min until a successful call cleared it. Run on the plan LOGIN env (metered keys stripped)
    so it reflects the auth the lane's run_prompt uses. $0. Never raises."""
    try:
        exe = _bin()                               # INSIDE the try: _bin() "fails LOUD" (raises) on a pinned
        if not exe:                                # SPENDGUARD_CODEX_BIN that points at a missing binary — that must
            return {"authed": None}                # become an honest {"authed": None}, never propagate (docstring: Never raises)
        from ... import config
        env = config.lane_exec_env(exe)
        r = subprocess.run([exe, "login", "status"], capture_output=True, text=True, timeout=timeout, env=env)
        if r.returncode == 0:
            return {"authed": True}
        # A non-zero `codex login status` is NOT authoritative — it races the periodic OAuth token refresh that
        # rewrites ~/.codex/auth.json. The TOKEN on disk decides: a VALID token is authed (the hourly false-toast fix),
        # a present-and-EXPIRED token is a real logout. margin=0: the LOGOUT decision uses the token's ACTUAL exp — a
        # token still valid but within the refresh margin is LOGGED IN (a refresh is imminent), not logged out. Using
        # the default margin here is what fired the banner in the ~2min window before every hourly refresh.
        tok = _token_unexpired(margin=0)
        if tok is True:
            return {"authed": True}
        if tok is False:
            return {"authed": False}
        # Token UNREADABLE (a non-atomic auth.json rewrite in flight, or process contention): ONE confirming re-check —
        # a transient non-zero status recovers to 0 here (the legitimate recovery path).
        time.sleep(_AUTH_RECHECK_BACKOFF_S)
        r2 = subprocess.run([exe, "login", "status"], capture_output=True, text=True, timeout=timeout, env=env)
        if r2.returncode == 0:
            return {"authed": True}
        # BOTH the status AND the re-check are non-zero. The token file may be MID-REFRESH: the codex CLI rewrites
        # ~/.codex/auth.json on its periodic token refresh, and under heavy concurrent codex use (many lane calls /
        # delegations at once) that rewrite window is hit often, leaving auth.json momentarily UNREADABLE *or* ABSENT
        # (a non-atomic unlink+write). NEITHER is a confirmed logout — the earlier fix caught 'unreadable' but an
        # ABSENT flicker still escalated to False and fired the toast (measured 2026-10-09: hourly + under-load false
        # 'codex lane LOGGED OUT' while the token was valid for ~8 more days). CONFIRM over a short bounded window: a
        # VALID token that (re)appears → authed; a PRESENT + genuinely EXPIRED token → real logout; a file that stays
        # ABSENT across the WHOLE window → real logout (a user `codex logout`). A file that merely flickered
        # absent/unreadable mid-rewrite → INCONCLUSIVE (None), which never fires the 'logged out' toast.
        import os as _os
        _home = _os.environ.get("CODEX_HOME") or _os.path.expanduser("~/.codex")
        _path = _os.path.join(_home, "auth.json")
        _ever_present = False
        for _ in range(_ABSENT_CONFIRM_TRIES):
            t = _token_unexpired(margin=0)
            if t is True:
                return {"authed": True}                   # a valid token (re)appeared → authed (the refresh completed)
            if t is False:
                return {"authed": False}                  # present + genuinely expired → real logout
            try:
                if _os.path.exists(_path):
                    _ever_present = True                  # there but unreadable this instant → a rewrite in flight
            except Exception:
                _ever_present = True
            time.sleep(_AUTH_RECHECK_BACKOFF_S)
        # Across the whole confirm window: never a readable token. ABSENT every check → confirmed logout; otherwise the
        # file was present-but-unreadable (a refresh rewrite) → inconclusive (None), never a false toast.
        return {"authed": False if not _ever_present else None}
    except Exception as exc:
        return _codex_auth_failure(exc)


def _codex_thread_from_events(stdout):
    """Extract the documented thread.started event without interpreting prose."""
    from ...execution_journal import parse_execution_codex_thread
    return parse_execution_codex_thread(stdout)


def _usage_from_events(stdout):
    from ...manage.token_operations import token_operations_accessors
    return token_operations_accessors.resolve_codex_event_stream_usage(stdout)


def _plugin_disable_flags():
    """`codex exec` COLD-STARTS every call, and the dominant cost is loading the user's enabled plugins / MCP servers
    (MEASURED 2026-08-19: a real one-shot went from >75s to **5s** with them off). A headless completion needs none
    of them, so disable each ENABLED plugin for THIS invocation — read live from ~/.codex/config.toml so it adapts to
    whatever the user has (no hardcoded plugin names). NB: a single `-c 'plugins={}'` does NOT work — the per-plugin
    `[plugins."x@y"]` tables win — so each must be turned off by name. Best-effort → [] on any parse problem."""
    try:
        _, d = read_codex_mcp_configuration()
    except (OSError, ValueError):
        return []
    flags = []
    for name, rec in (d.get("plugins") or {}).items():
        if isinstance(rec, dict) and rec.get("enabled"):
            flags += ["-c", f'plugins."{name}".enabled=false']
    return flags


def _mcp_disable_flags(*, pool_worker=False):
    """Disable all pool MCP servers; preserve HTTP and the allowlist for delegate sessions."""
    from ... import config
    allowlist = [] if pool_worker else config._cfg_get("advisor", CODEX_DELEGATE_MCP_ALLOWLIST_KEY, [])
    if not isinstance(allowlist, list) or any(not isinstance(name, str) for name in allowlist):
        raise ValueError(f"advisor.{CODEX_DELEGATE_MCP_ALLOWLIST_KEY} must be a list of server names")
    home = resolve_codex_configuration_home()
    try:
        servers, codex_config = read_codex_mcp_configuration()
    except FileNotFoundError:
        return []
    plugins = codex_config.get("plugins", {})
    if not isinstance(plugins, dict):
        raise ValueError("Codex plugins must be a table")
    for plugin_id, plugin in plugins.items():
        if not isinstance(plugin, dict) or not plugin.get("enabled"):
            continue
        plugin_name, separator, marketplace = plugin_id.rpartition("@")
        if not separator or not plugin_name or not marketplace or any(
                part in (".", "..") or "/" in part or "\\" in part for part in (plugin_name, marketplace)):
            raise ValueError(f"Invalid Codex plugin identifier: {plugin_id!r}")
        plugin_root = Path(home).joinpath(*CODEX_PLUGIN_CACHE_PARTS, marketplace, plugin_name)
        if not plugin_root.is_dir():
            continue
        for manifest in sorted(plugin_root.glob(f"*/{CODEX_PLUGIN_MCP_FILENAME}")):
            with manifest.open(encoding="utf-8") as stream:
                plugin_servers = json.load(stream).get("mcpServers", {})
            if not isinstance(plugin_servers, dict):
                raise ValueError(f"Codex plugin MCP servers must be a table: {manifest}")
            for name, server in plugin_servers.items():
                if name not in servers:
                    servers[name] = parse_codex_mcp_entry(name, server)
    flags = []
    for name, server in servers.items():
        if pool_worker or (name not in allowlist and server.transport == "stdio"):
            if "." in name:
                raise ValueError(f"Codex cannot safely override MCP server name containing a dot: {name!r}")
            transport = "command" if server.transport == "stdio" else "url"
            value = server.argv[0] if server.transport == "stdio" else server.url
            flags.extend(("-c", CODEX_MCP_SERVER_DISABLED_OVERRIDE.format(
                server=name, transport=transport, value=json.dumps(value))))
    return flags


def _daemon_enabled():
    """Use the WARM `codex mcp-server` (codex_daemon) instead of cold-starting `codex exec` per call? Env
    SPENDGUARD_CODEX_DAEMON wins, else config advisor.codex_daemon. Default ON so agentic delegation pays the daemon
    startup once and subsequent turns are warm. Disabling it refuses execution: cold processes cannot honor
    the broker's global worker cap."""
    from ... import config
    v = os.getenv("SPENDGUARD_CODEX_DAEMON")
    if v is not None:
        return v.strip().lower() not in ("0", "false", "no", "off")
    return bool(config._cfg_get("advisor", "codex_daemon", True))


def _codex_effort(level):
    """Map a STANDARD ordinal reasoning level → the Codex plan model's OWN scale. The Codex model accepts
    none|low|medium|high|xhigh|max and has NO 'minimal' (that is the OpenAI *API* scale — MEASURED 2026-08-19:
    sending 'minimal' is a hard 400 "not supported with the ... model. Supported values are: none, low, medium,
    high, xhigh, max"). So 'minimal' → 'none' (its floor); the rest pass through and codex validates them (a bad
    value fails fast → the lane degrades to API). Empty → None (leave codex's own default)."""
    lv = (level or "").strip().lower()
    if not lv:
        return None
    return "none" if lv == "minimal" else lv


# ── codex QUOTA: authenticated app-server control surface (no model turn, no metered call) ──────────────
def _codex_home():
    """Codex's state dir: $CODEX_HOME, else the documented default ~/.codex. Not hardcoded to one path — an override
    or a relocated home still resolves (and _plugin_disable_flags already reads config.toml from the same home)."""
    return os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")


class CodexHostHomeMutationRefused(RuntimeError):
    """A temporary spendguard home cannot mutate the host Codex home."""


def require_codex_host_home_mutation_alignment(destination):
    """Protect the default Codex home when a test or alternate install redirects spendguard."""
    from ...platform.host_scheduler_boundary import canonical_spendguard_home
    host_codex_home = Path(CODEX_DEFAULT_HOME).expanduser().resolve()
    target = Path(destination).expanduser().resolve()
    if (target.is_relative_to(host_codex_home)
            and not canonical_spendguard_home()):
        raise CodexHostHomeMutationRefused("Codex host home mutation refused: non-canonical spendguard home")


def _codex_pool_file_store_toml(source_text):
    """Set the root credential-store assignment using TOML parsing, preserving all other config evidence."""
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib
    parsed = tomllib.loads(source_text)
    assignment = (f"{CODEX_POOL_CREDENTIAL_STORE_KEY} = "
                  f"{json.dumps(CODEX_POOL_CREDENTIAL_STORE_VALUE)}\n")
    if CODEX_POOL_CREDENTIAL_STORE_KEY not in parsed:
        return assignment + source_text
    # A complete parsed prefix identifies the assignment's syntactic span, including multiline values;
    # no keyword/regex approximation can silently rewrite an unrelated table or comment.
    prefix = ""
    previous_complete_end = 0
    for source_line in source_text.splitlines(keepends=True):
        prefix += source_line
        try:
            partial = tomllib.loads(prefix)
        except tomllib.TOMLDecodeError:
            continue
        if CODEX_POOL_CREDENTIAL_STORE_KEY in partial:
            result = source_text[:previous_complete_end] + assignment + source_text[len(prefix):]
            assert tomllib.loads(result)[CODEX_POOL_CREDENTIAL_STORE_KEY] == CODEX_POOL_CREDENTIAL_STORE_VALUE
            return result
        previous_complete_end = len(prefix)
    raise ValueError("could not locate parsed Codex credential-store assignment")


def codex_daemon_worker_home(index):
    """Prepare an isolated worker home only when requested; shared mode leaves the environment untouched."""
    from ... import config
    if not config.codex_daemon_pool_settings()["isolate_homes"]:
        return None
    configured_root = os.getenv("SPENDGUARD_CODEX_DAEMON_POOL_HOME_ROOT")
    if configured_root is None:
        configured_root = config._cfg_get("advisor", "codex_daemon_pool_home_root", None)
    root = Path(configured_root).expanduser() if configured_root else config.HOME / CODEX_POOL_DIRECTORY
    if not root.is_absolute():
        root = config.HOME / root
    worker_home = (root / f"{CODEX_POOL_WORKER_PREFIX}{index}").resolve()
    require_codex_host_home_mutation_alignment(worker_home)
    worker_home.mkdir(parents=True, exist_ok=True, mode=CODEX_POOL_PRIVATE_DIRECTORY_MODE)
    worker_home.chmod(CODEX_POOL_PRIVATE_DIRECTORY_MODE)
    source_home = Path(_codex_home()).expanduser().resolve()
    payloads = {
        CODEX_POOL_AUTH_FILENAME: (source_home / CODEX_POOL_AUTH_FILENAME).read_bytes(),
        CODEX_POOL_CONFIG_FILENAME: _codex_pool_file_store_toml(
            (source_home / CODEX_POOL_CONFIG_FILENAME).read_text()).encode(),
    }
    for filename, payload in payloads.items():
        descriptor, temporary_name = tempfile.mkstemp(dir=worker_home, prefix=filename)
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as output:
                os.fchmod(output.fileno(), CODEX_POOL_PRIVATE_FILE_MODE)
                output.write(payload)
            os.replace(temporary_path, worker_home / filename)
        finally:
            temporary_path.unlink(missing_ok=True)
    return worker_home


def gc_shell_snapshots(max_age_days=7, apply=False):
    """Prune codex CLI's shell-snapshot residue. codex writes ONE .sh per `codex exec` into
    <codex_home>/shell_snapshots, and spendguard's codex lane drives that heavily — measured 2026-09-15, 7.2GB /
    38,739 files. A snapshot restores an interactive shell's environment; spendguard's one-shot `codex exec` calls
    never reuse theirs, and no active session touches one older than a day, so pruning by AGE is safe. DRY-RUN by
    default (reports what it WOULD remove); deletes only with apply=True; NEVER touches a recent (possibly in-use)
    snapshot. It deletes in codex's OWN dir, so it is opt-in: the caller (the CLI `spendguard codex-gc`, dry-run
    first) or a scheduled job runs it — spendguard never prunes it silently on the hot path.

    Honest reporting (never masks a failure as a clean sweep): a directory listing that fails sets `error`; a
    per-file stat/unlink failure is COUNTED in `skipped`, so `deleted` vs `skipped` is truthful. Returns a summary
    dict {dir, examined, stale, bytes, deleted, skipped, apply, cutoff_days, error}."""
    out = {"dir": None, "examined": 0, "stale": 0, "bytes": 0, "deleted": 0, "skipped": 0, "apply": bool(apply),
           "cutoff_days": max_age_days, "error": None}
    d = os.path.join(_codex_home(), "shell_snapshots")
    out["dir"] = d
    if apply:
        require_codex_host_home_mutation_alignment(d)
    if not os.path.isdir(d):
        return out                                        # no dir → genuinely nothing to do (error stays None)
    try:
        names = os.listdir(d)
    except OSError as e:                                  # a real scan failure is surfaced, not a false 'empty, clean'
        out["error"] = f"{type(e).__name__}: {str(e)[:80]}"
        return out
    # File modification times are wall-clock instants.
    # This cutoff is compared with file modification times.
    cutoff = time.time() - max(0.0, float(max_age_days)) * 86400.0
    for name in names:
        p = os.path.join(d, name)
        try:
            if not os.path.isfile(p):
                continue
            st = os.stat(p)
        except OSError:
            out["skipped"] += 1                           # could not stat → COUNTED, never silently ignored
            continue
        out["examined"] += 1
        if st.st_mtime >= cutoff:
            continue                                      # recent — an active session may still hold it; leave it
        out["stale"] += 1
        out["bytes"] += int(st.st_size)
        if apply:
            try:
                os.unlink(p)
                out["deleted"] += 1
            except OSError:
                out["skipped"] += 1                       # stale but could not delete (perms/locked) → COUNTED
    return out


def _parse_rate_limits(obj):
    """Parse the installed app-server GetAccountRateLimitsResponse schema into quota buckets."""
    response = obj or {}
    snapshots = response.get("rateLimitsByLimitId")
    snapshot_rows = (list(snapshots.items()) if isinstance(snapshots, dict) and snapshots
                     else [(None, response.get("rateLimits"))])
    out = []
    for limit_id, snapshot in snapshot_rows:
        if not isinstance(snapshot, dict):
            continue
        label = snapshot.get("limitName") or snapshot.get("limitId") or limit_id
        for window_name in ("primary", "secondary"):
            window = snapshot.get(window_name)
            if not isinstance(window, dict) or window.get("usedPercent") is None:
                continue
            used_percent = float(window["usedPercent"])
            if not 0 <= used_percent <= 100:
                continue
            duration = window.get("windowDurationMins")
            bucket_prefix = str(label) if label is not None else "default"
            bucket_suffix = f" ({int(duration)}m window)" if duration is not None else ""
            out.append({"bucket": f"{bucket_prefix}:{window_name}{bucket_suffix}",
                        "remaining_pct": max(0, 100 - int(round(used_percent))),
                        "reset_ts": (float(window["resetsAt"]) if window.get("resetsAt") is not None else None)})
    return out or None


def _codex_usage_report_uncached():
    """Query the authenticated running Codex app-server and return a complete headroom report."""
    report = {"buckets": None, "source": CODEX_APP_SERVER_RATE_LIMITS_METHOD, "reason": None,
              "n": CODEX_USAGE_UNKNOWN_SAMPLE_COUNT, "window": None, "uncertainty": "provider_data_unknown"}
    try:
        from ...manage.token_operations import token_operations_accessors
        response = token_operations_accessors.resolve_read_rate_limits(
            timeout=token_operations_accessors.resolve_RATE_LIMITS_READ_TIMEOUT_S())
        if not isinstance(response, dict) or response.get("error"):
            report["reason"] = "codex_warm_pool_rate_limits_unavailable"
            return report
        payload = response.get("rate_limits")
        if not isinstance(payload, dict):
            report["reason"] = "codex_warm_pool_rate_limits_response_malformed"
            return report
        report["buckets"] = _parse_rate_limits(payload)
        if not report["buckets"]:
            report["reason"] = "codex_rate_limits_windows_missing"
            return report
        report["uncertainty"] = ("provider_reported_reset_unknown" if any(
            bucket["reset_ts"] is None for bucket in report["buckets"]) else "provider_reported")
    except Exception:
        report["reason"] = "codex_warm_pool_rate_limits_request_failed"
    return report


def codex_headroom_report():
    """Cached structured report from Codex's authenticated account/rateLimits/read control method."""
    from ... import subscription_headroom_surfaces as surfaces
    return surfaces.cached_subscription_surface_report(_usage_cache, _USAGE_TTL_S, _codex_usage_report_uncached)


HEADROOM_REPORT_READER = codex_headroom_report


def usage():
    """Codex plan quota buckets, or None when the control surface cannot establish headroom."""
    return codex_headroom_report()["buckets"]


def _codex_error_status(err_text):
    """The HTTP status code codex reported in a failed turn's error payload, as an int, or None when absent. codex's
    app-server wraps the provider error as JSON carrying a numeric `"status"` (MEASURED 2026-10-07: a model the plan
    does not serve returns `{"type":"error","status":400,"error":{"type":"invalid_request_error", ...}}`). This pulls
    that known-shape integer out — FIELD PARSING on a documented payload, not a judgement about the message's meaning —
    so the shared vendor_call._classify status taxonomy (400/401/403/413/414 → PAYLOAD_REJECTED, NON-retryable) applies
    to a codex lane error exactly as to a metered 4xx: a deterministic bad request (e.g. an unsupported model) is not
    retried, while a transient transport failure carries NO status and stays correctly retryable. None on no match."""
    import re as _re
    m = _re.search(r'"status"\s*:\s*(\d{3})', err_text or "")   # the documented numeric field, not the prose message
    return int(m.group(1)) if m else None


def _codex_provider_error_envelopes(payload):
    """Walk structured envelopes, including a JSON-encoded pool message."""
    if not isinstance(payload, dict):
        return
    yield payload
    for field, value in payload.items():
        if field == "message" and isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, TypeError):
                continue
        yield from _codex_provider_error_envelopes(value)


def _codex_structured_http_status(payload):
    """Read the provider's protocol status fields without interpreting error prose."""
    for envelope in _codex_provider_error_envelopes(payload):
        for field in ("httpStatusCode", "status"):
            value = envelope.get(field)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def _codex_structured_error_code(payload):
    """Extract a provider error-envelope code without interpreting its prose."""
    for envelope in _codex_provider_error_envelopes(payload):
        value = envelope.get("code")
        if isinstance(value, str) and value:
            return value
    return None


LANE_SUPPORTS_SCHEMA_OPTION = True


def _codex_program_input_limit(payload):
    """Parse the app-server's declared character limit from a structured refusal."""
    for envelope in _codex_provider_error_envelopes(payload):
        if envelope.get("input_error_code") != "input_too_large":
            continue
        maximum = envelope.get("max_chars")
        actual = envelope.get("actual_chars")
        if (isinstance(maximum, int) and not isinstance(maximum, bool) and maximum > 0
                and isinstance(actual, int) and not isinstance(actual, bool)):
            return maximum, actual
    return None


def _record_codex_program_input_limit(payload):
    refusal = _codex_program_input_limit(payload)
    if refusal is None:
        return None
    from .lane_health import codex_installed_program_version, record_codex_program_refusal
    version = codex_installed_program_version()
    return record_codex_program_refusal(refusal[0], refusal[1], version)


def run_prompt(prompt, system=None, model=None, timeout=TIMEOUT_S, reasoning=None, max_tokens=None,
               sandbox="read-only", cwd=None, recycle_on_timeout=None, delegate_context=False,
               schema=None):
    """→ {text, in_tok, out_tok, latency, error} from one headless plan-billed Codex run. `system` is
    prepended to the prompt (codex exec has no separate system slot for one-shot prompt mode). `model` IS
    forwarded to `codex -m` when given (e.g. gpt-5.5), so the recorded model is the one that actually ran —
    and an id the plan does not serve (MEASURED: gpt-5.6 is rejected 400 "not supported ... with a ChatGPT
    account") makes codex exit non-zero, so adapters cools the lane and falls back to the metered API: the
    lane degrades, it never silently answers on a different model than the caller asked for.
    `--skip-git-repo-check` because a headless one-shot is not an interactive session that needs the
    working-tree guard, and honestreview may run it from any directory (measured: /tmp tripped the guard).
    `sandbox` defaults to the historical read-only behavior; callers deliberately delegating an agentic repository
    task may pass workspace-write. Any other value is refused before the CLI is touched."""
    if sandbox is not None and sandbox not in ("read-only", "workspace-write", "danger-full-access"):
        return {"error": f"unsupported codex sandbox {sandbox!r}"}
    if sandbox != "read-only" and cwd is None:
        return {"error": "writable codex execution requires an explicit trusted cwd (target repo path)"}
    from .lane_health import refuse_uncarriable_lane_prompt
    refusal = refuse_uncarriable_lane_prompt("codex", prompt, system, model=model,
                                            as_argument=sandbox != "read-only" and delegate_context)
    if refusal:
        return refusal
    neutral_cwd = None
    try:
        if sandbox == "read-only":
            neutral_cwd = tempfile.mkdtemp(prefix=CODEX_EXEC_WORK_DIRECTORY_PREFIX)
            from ...store.configuration import record_workspace_project_origin
            record_workspace_project_origin(neutral_cwd, cwd or os.getcwd())
            resolved_cwd = neutral_cwd
        else:
            resolved_cwd = os.path.abspath(os.path.expanduser(os.fspath(cwd)))
        return _run_prompt_in_cwd(prompt, system=system, model=model, timeout=timeout, reasoning=reasoning,
                                  max_tokens=max_tokens, sandbox=sandbox, cwd=resolved_cwd,
                                  recycle_on_timeout=recycle_on_timeout, delegate_context=delegate_context,
                                  schema=schema)
    finally:
        if neutral_cwd:
            shutil.rmtree(neutral_cwd, ignore_errors=True)


def run_cold_prompt(prompt, model=None, thread=None, reasoning=None, sandbox="read-only", cwd=None,
                    timeout=None, recycle_on_timeout=None, schema=None):
    """Run one tracked cold Codex request with the warm broker's argument and result contract."""
    del recycle_on_timeout
    if sandbox not in ("read-only", "workspace-write"):
        return {"error": f"unsupported codex sandbox {sandbox!r}"}
    executable = _bin()
    if not executable:
        return {"error": "codex CLI unavailable for cold reentrancy diversion"}
    if schema is not None:
        from .schema import plan_cli_prompt_with_schema
        prompt = plan_cli_prompt_with_schema(prompt, schema)
    from .lane_health import refuse_uncarriable_lane_prompt
    if refusal := refuse_uncarriable_lane_prompt("codex", prompt, as_argument=True):
        return refusal
    from ... import config
    environment = config.lane_exec_env(executable)
    resolved_timeout = TIMEOUT_S if timeout is None else timeout
    neutral_cwd = None
    leased_thread = thread
    if leased_thread:
        from ...execution_journal import hold_execution_codex_session as register_codex_session_lease
        register_codex_session_lease(leased_thread, os.getpid())
    try:
        if cwd is None:
            neutral_cwd = tempfile.mkdtemp(prefix=CODEX_EXEC_WORK_DIRECTORY_PREFIX)
            from ...store.configuration import record_workspace_project_origin
            record_workspace_project_origin(neutral_cwd, cwd or os.getcwd())
            resolved_cwd = neutral_cwd
        else:
            resolved_cwd = os.path.abspath(os.path.expanduser(os.fspath(cwd)))
        with tempfile.TemporaryDirectory(prefix=CODEX_EXEC_WORK_DIRECTORY_PREFIX) as output_directory:
            output_path = os.path.join(output_directory, CODEX_DELEGATE_OUTPUT_FILENAME)
            command = [executable, CODEX_EXEC_SUBCOMMAND, CODEX_JSON_FLAG,
                       CODEX_OUTPUT_LAST_MESSAGE_FLAG, output_path, CODEX_SANDBOX_FLAG, sandbox,
                       CODEX_SKIP_REPOSITORY_CHECK_FLAG, *_plugin_disable_flags(), *_mcp_disable_flags()]
            if model:
                command.extend((CODEX_MODEL_FLAG, model))
            schema_option_index = None
            schema_option_reason = None
            if schema is not None:
                from .schema import (CODEX_OUTPUT_SCHEMA_OPTION, installed_schema_option_fact,
                                     plan_cli_schema_text, rejected_schema_option_diagnostic)
                if installed_schema_option_fact(executable, CODEX_OUTPUT_SCHEMA_OPTION):
                    schema_path = os.path.join(output_directory, "output-schema.json")
                    with open(schema_path, "w", encoding="utf-8") as schema_stream:
                        schema_stream.write(plan_cli_schema_text(schema))
                    schema_option_index = len(command)
                    command.extend((CODEX_OUTPUT_SCHEMA_OPTION, schema_path))
                else:
                    schema_option_reason = "installed Codex CLI lacks --output-schema; prompt and local check used"
            effort = _codex_effort(reasoning)
            if effort:
                command.extend((CODEX_CONFIG_OVERRIDE_FLAG, f'model_reasoning_effort="{effort}"'))
            if thread:
                command.extend((CODEX_EXEC_RESUME_SUBCOMMAND, thread))
            command.append(prompt)
            started_at = time.monotonic()
            try:
                completed = _run_cold_codex_with_reaper(command, resolved_timeout, environment, resolved_cwd)
                if schema_option_index is not None and rejected_schema_option_diagnostic(
                        executable, CODEX_OUTPUT_SCHEMA_OPTION, completed):
                    schema_option_reason = "installed Codex CLI rejected --output-schema; prompt and local check used"
                    plain_command = command[:schema_option_index] + command[schema_option_index + 2:]
                    completed = _run_cold_codex_with_reaper(
                        plain_command, max(0, resolved_timeout - (time.monotonic() - started_at)),
                        environment, resolved_cwd)
            except subprocess.TimeoutExpired as error:
                return {"error": f"cold codex execution timed out after {resolved_timeout} seconds",
                        "thread": _codex_thread_from_events(error.output) or thread,
                        "timed_out": True, "latency": time.monotonic() - started_at}
            thread = _codex_thread_from_events(completed.stdout) or thread
            if completed.returncode != 0:
                return {"error": completed.stderr.strip() or
                        f"cold codex execution exited {completed.returncode}", "thread": thread,
                        "exit_status": completed.returncode, "timed_out": False,
                        "latency": time.monotonic() - started_at}
            try:
                with open(output_path, encoding="utf-8") as output_stream:
                    answer = output_stream.read()
            except OSError as error:
                return {"error": f"cold codex execution produced no final-message file: {error}", "thread": thread}
            if not answer:
                return {"error": "cold codex execution produced an empty final message", "thread": thread}
            return {"text": answer, "thread": thread, "error": None,
                    "latency": round(time.monotonic() - started_at, 2), "effort": effort,
                    **({"schema_fallback_reason": schema_option_reason} if schema_option_reason else {})}
    finally:
        if leased_thread:
            from ...execution_journal import settle_execution_codex_session as settle_codex_session_lease
            settle_codex_session_lease(leased_thread, os.getpid(), release=True)
        if neutral_cwd:
            shutil.rmtree(neutral_cwd, ignore_errors=True)


def _run_prompt_in_cwd(prompt, system=None, model=None, timeout=TIMEOUT_S, reasoning=None, max_tokens=None,
                       sandbox="read-only", cwd=None, recycle_on_timeout=None, delegate_context=False,
                       schema=None):
    """Execute after ``run_prompt`` has resolved and, when needed, owned the task working directory."""
    _eff = _codex_effort(reasoning)   # the effort ACTUALLY applied on this lane (Codex's own scale: 'minimal'→'none').
    #                                   Reported on the result so the ledger records what RAN, not the requested tier —
    #                                   letting a caller VERIFY the lane matched its metered fallback's applied reasoning.
    # Workspace delegates use the CLI's reviewed approval mode.
    if sandbox == "workspace-write" and delegate_context:
        return _run_agentic_codex_exec(prompt, system=system, model=model, timeout=timeout,
                                       reasoning=reasoning, cwd=cwd)
    # The broker is the sole admission point for read-only/meta work. Failure must never start an uncounted cold process.
    if _daemon_enabled():
        from ... import execution_journal
        from ...manage.token_operations import token_operations_accessors
        from .schema import codex_warm_output_schema_fact, rejected_codex_warm_output_schema_diagnostic
        _full = (f"{system.strip()}\n\n{prompt}" if system else prompt)
        if schema is not None:
            from .schema import plan_cli_prompt_with_schema
            _full = plan_cli_prompt_with_schema(_full, schema)
        _t0 = time.monotonic()
        from . import execution_accessors
        admission = execution_accessors.bulk_fan_admission_context.get()
        admission_options = ({"admission_deadline": admission[0], "admission_callback": admission[1],
                              "task_deadlines": admission[2]}
                             if admission is not None else {})
        executable = _bin()
        send_schema = schema is not None and codex_warm_output_schema_fact(executable)
        schema_option_reason = ("installed Codex app-server rejected outputSchema; prompt and local check used"
                                if schema is not None and not send_schema else None)
        try:
            _r = token_operations_accessors.resolve_run_warm(
                _full, model=model, reasoning=reasoning, sandbox=sandbox, cwd=cwd,
                timeout=timeout, recycle_on_timeout=recycle_on_timeout,
                **({"output_schema": schema} if send_schema else {}),
                **admission_options)
            if send_schema and rejected_codex_warm_output_schema_diagnostic(executable, _r):
                schema_option_reason = "installed Codex app-server rejected outputSchema; prompt and local check used"
                _r = token_operations_accessors.resolve_run_warm(
                    _full, model=model, reasoning=reasoning, sandbox=sandbox, cwd=cwd,
                    timeout=max(0, (TIMEOUT_S if timeout is None else timeout) - (time.monotonic() - _t0)),
                    recycle_on_timeout=recycle_on_timeout, **admission_options)
        except execution_journal.DurableExecutionPersistenceError:
            raise
        except Exception as _e:
            _r = {"error": f"codex daemon raised: {_e}"}
        if _r.get("text") and not _r.get("error"):
            if sandbox != "read-only" and not (
                    _r.get("thread") and _r.get("turn") and _r.get("process_pid")):
                return {"error": "codex execution start unconfirmed: broker supplied no thread/turn/process evidence",
                        "thread": _r.get("thread")}
            _txt = _r["text"]
            from .subscription_cli_results import IN_TOK_SPENDGUARD_ESTIMATE
            return {"text": _txt, "in_tok": len(_full) // 4, "out_tok": len(_txt) // 4,   # est: the tool returns no usage
                    "in_tok_basis": IN_TOK_SPENDGUARD_ESTIMATE,
                    "execution_started": bool(_r.get("thread") and _r.get("turn") and _r.get("process_pid")),
                    AgentTurn.COMPLETION_FIELD: codex_warm_turn_completion(_r.get("turn_status")),
                    "thread": _r.get("thread"), "turn": _r.get("turn"), "process_pid": _r.get("process_pid"),
                    "latency": round(time.monotonic() - _t0, 2), "effort": _eff, "error": None,
                    "sandbox": _r.get("sandbox"), "sandbox_policy": _r.get("sandbox_policy"),
                    **({"schema_fallback_reason": schema_option_reason} if schema_option_reason else {})}
        _derr = _r.get("error") or "codex warm admission returned no final message"
        provider_error = _r.get("provider_error")
        program_refusal = _record_codex_program_input_limit(provider_error)
        structured_status = _codex_structured_http_status(provider_error)
        return {**(program_refusal or {}), "error": (program_refusal or {}).get("error", _derr),
                "thread": _r.get("thread"), "status_code": structured_status if structured_status is not None
                else _codex_error_status(_derr), "error_code": _codex_structured_error_code(provider_error),
                "provider_error": provider_error, "retry_after_s": _r.get("retry_after_s"), "timed_out": _r.get("timed_out"),
                "reason": (program_refusal or {}).get("reason", _r.get("reason")), "sandbox": _r.get("sandbox"),
                "sandbox_policy": _r.get("sandbox_policy")}
    return {"error": "codex broker admission disabled; uncounted cold execution refused"}


def _run_agentic_codex_exec(prompt, system=None, model=None, timeout=TIMEOUT_S, reasoning=None, cwd=None):
    try:
        from ...manage.token_operations import token_operations_accessors
        sandbox = token_operations_accessors.resolve_codex_delegate_sandbox(cwd)
    except (OSError, RuntimeError, ValueError) as error:
        return {"error": f"codex effective sandbox configuration unavailable: {error}"}
    result = _run_agentic_codex_exec_inner(prompt, system=system, model=model, timeout=timeout,
                                           reasoning=reasoning, cwd=cwd)
    return {**result, **sandbox}


def _run_agentic_codex_exec_inner(prompt, system=None, model=None, timeout=TIMEOUT_S, reasoning=None, cwd=None):
    """Run a workspace task through cold ``codex exec`` with reviewed approvals."""
    executable = _bin()
    if not executable:
        return {"error": "codex CLI unavailable for delegated workspace execution"}
    from ... import config
    environment = config.lane_exec_env(executable)
    from ... import execution_journal
    dispatch_id = execution_journal.current_durable_execution_id()
    if dispatch_id is None:
        dispatch_id = execution_journal.begin_durable_execution({"provider": "codex", "cwd": os.fspath(cwd)})
        with execution_journal.durable_execution_scope(dispatch_id):
            try:
                result = _run_agentic_codex_exec_inner(prompt, system=system, model=model, timeout=timeout,
                                                reasoning=reasoning, cwd=cwd)
                execution_journal.terminalize_durable_execution(
                    dispatch_id, "failure" if result.get("error") else "success", envelope=result)
                return result
            except BaseException:
                execution_journal.terminalize_durable_execution(dispatch_id, "failure")
                raise
    complete_prompt = f"{system.strip()}\n\n{prompt}" if system else prompt
    from .lane_health import refuse_uncarriable_lane_prompt
    if refusal := refuse_uncarriable_lane_prompt("codex", complete_prompt, as_argument=True):
        return refusal
    started_at = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=CODEX_EXEC_WORK_DIRECTORY_PREFIX) as output_directory:
        output_path = os.fspath(execution_journal.durable_execution_payload_paths(dispatch_id)["result"])
        # codex-cli >=0.160: `--approve-for-me` runs in (and implies) the workspace-write sandbox and REJECTS a
        # co-passed `--sandbox` ("cannot be used with '--approve-for-me'"). Older codex accepted the explicit flag
        # redundantly; the approval flag alone is the version-robust spelling of "agentic workspace-write + auto-review".
        command = [
            executable, CODEX_EXEC_SUBCOMMAND, "--json", "--output-last-message", output_path,
            CODEX_AGENTIC_APPROVAL_FLAG,
            "--cd", os.fspath(cwd), "--skip-git-repo-check",
        ]
        command.extend(_codex_delegate_read_only_tool_approval_arguments())
        command.extend(_mcp_disable_flags())
        if model:
            command.extend(["--model", model])
        effort = _codex_effort(reasoning)
        if effort:
            command.extend([CODEX_CONFIG_OVERRIDE_FLAG, f'model_reasoning_effort="{effort}"'])
        _validate_codex_exec_approval_boundary(command)
        try:
            completed = _run_cold_codex_with_reaper(command + [complete_prompt], timeout, environment, cwd)
        except subprocess.TimeoutExpired as error:
            return {"error": f"codex delegated execution timed out after {timeout} seconds",
                    "execution_started": True, "thread": _codex_thread_from_events(error.output)}
        thread_id = _codex_thread_from_events(completed.stdout)
        if completed.returncode != 0:
            return {"error": completed.stderr.strip() or f"codex delegated execution exited {completed.returncode}",
                    "execution_started": True, "thread": thread_id}
        try:
            with open(output_path, encoding="utf-8") as output_stream:
                answer = output_stream.read()
                os.fsync(output_stream.fileno())
        except OSError as error:
            return {"error": f"codex delegated execution produced no final-message file: {error}",
                    "execution_started": True, "thread": thread_id}
        if not answer:
            return {"error": "codex delegated execution produced an empty final message", "execution_started": True,
                    "thread": thread_id}
        input_tokens, output_tokens = _usage_from_events(completed.stdout)
        from ...manage.token_operations import token_operations_accessors
        result = {"text": answer, "in_tok": input_tokens, "out_tok": output_tokens,
                "execution_started": True, "thread": thread_id, "transport": "codex-exec-mcp",
                "approval_mode": CODEX_AGENTIC_APPROVAL_FLAG,
                "required_mcp_servers": list(config._cfg_get("advisor", CODEX_DELEGATE_MCP_ALLOWLIST_KEY, [])),
                "latency": round(time.monotonic() - started_at, 2), "effort": effort, "error": None}
        return agent_turn_result(result, *codex_agentic_turn(
            token_operations_accessors.resolve_read_codex_child_last_lifecycle_event(completed.stdout),
            completed.stderr))


from . import execution_accessors as _execution_accessors

_execution_accessors.set__bin_resolver(lambda *a, **k: _bin(*a, **k))
_execution_accessors.set__codex_effort_resolver(lambda *a, **k: _codex_effort(*a, **k))
_execution_accessors.set__daemon_enabled_resolver(lambda *a, **k: _daemon_enabled(*a, **k))
_execution_accessors.set__mcp_disable_flags_resolver(lambda *a, **k: _mcp_disable_flags(*a, **k))
_execution_accessors.set__plugin_disable_flags_resolver(lambda *a, **k: _plugin_disable_flags(*a, **k))
_execution_accessors.set_capture_execution_codex_thread_resolver(lambda *a, **k: capture_execution_codex_thread(*a, **k))
_execution_accessors.set_codex_daemon_worker_home_resolver(lambda *a, **k: codex_daemon_worker_home(*a, **k))
_execution_accessors.set_hold_execution_codex_session_resolver(lambda *a, **k: hold_execution_codex_session(*a, **k))
_execution_accessors.set_reap_execution_codex_sessions_resolver(lambda *a, **k: reap_execution_codex_sessions(*a, **k))
_execution_accessors.set_run_cold_prompt_resolver(lambda *a, **k: run_cold_prompt(*a, **k))
_execution_accessors.set_settle_execution_codex_session_resolver(lambda *a, **k: settle_execution_codex_session(*a, **k))
