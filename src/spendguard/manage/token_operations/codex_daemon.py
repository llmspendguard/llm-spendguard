"""WARM Codex lane over a persistent `codex app-server` — CONCURRENT (multiplexed JSON-RPC).

WHY. A one-shot `codex exec` COLD-STARTS every call (writable-workspace sandbox + loading all enabled plugins/MCP
servers) — MEASURED >75s, and intermittently hangs. `codex app-server` pays that setup ONCE at spawn; each request
is then a warm thread turn. The host broker owns a configured pool of these reusable servers.

TRANSPORT + LIFECYCLE is shared with the kimi ACP lane via `warm_stdio_daemon._WarmStdioJsonRpcDaemon` (the sole
background READER thread that demuxes responses by `id`, the write-lock-only-for-the-write concurrency, the
serialised spawn, the idle timer, and the dead-pipe fail-all). THIS module adds only what is codex-protocol-specific:
the `app-server` argv + initialize handshake, the two-phase `thread/start` → `turn/start` flow, and the notification
demux by (`threadId`, `turnId`) with the race-replay that a tiny turn can complete before its own turn/start
response is handled. CONTEXT: `thread/start` returns a thread id; passing it back through `thread/resume` CONTINUES
the conversation; omitting it (the default) starts a FRESH, context-isolated thread per call — that is what makes one
warm server a POOL of independent prompts rather than one growing conversation.
"""

from spendguard.platform import iter_jsonl_records
from spendguard.generate.execution import execution_accessors as _execution_accessors
import contextvars
from collections import Counter, deque
import errno
import json
import math
import os
from pathlib import Path
import shutil
import sys
import threading
import time

from ... import config
from .warm_stdio_daemon import _SAFE_CWD, _WarmStdioJsonRpcDaemon

# MODULE-LEVEL constants (not only class attrs): run_warm reads CALL_TIMEOUT_S as a module global so a caller/test
# can monkeypatch `codex_daemon.CALL_TIMEOUT_S` and have the FALLBACK deadline change (the delegate timeout-kill
# guard relies on this). The class mirrors them for the shared base's handshake/idle use.
STARTUP_TIMEOUT_S = int(config._cfg_get("advisor", "lane_handshake_timeout_s", 25))  # one-time handshake budget,
#    config-gated (was 60): a down codex lane blocked 60s/retry → churn + metered fallback; 25s fails fast.
CALL_TIMEOUT_S = 180              # one warm turn, including setup + streamed completion (the fallback when none given)
IDLE_TIMEOUT_S = 600              # reclaim the persistent subprocess after ten minutes with no completed/new call
RATE_LIMITS_READ_TIMEOUT_S = float(config._cfg_get("advisor", "codex_headroom_read_timeout_s", 10))
_POOL_SLOT_KEY = "codex-daemon-workers"
_CODEX_AUTH_HTTP_STATUSES = (401, 403)
_CODEX_AUTH_ERROR_CODES = ("unauthorized", "authenticationError", "authentication_error")
_POOL_LIFECYCLE_LOG_CAPACITY = 256
_CODEX_POLICY_MODE_BY_TYPE = {"readOnly": config.CODEX_READ_ONLY_SANDBOX_MODE,
                              "workspaceWrite": config.CODEX_WORKSPACE_WRITE_SANDBOX_MODE,
                              "dangerFullAccess": "danger-full-access"}
_CODEX_FULL_ACCESS_MODE = _CODEX_POLICY_MODE_BY_TYPE["dangerFullAccess"]


def _record_codex_broker_retry_failure(result, model, prompt, started, budget):
    """Commit the failure before the broker tries another process."""
    from . import lane_recovery
    from spendguard.store.call_corpus import resolve_calls_record_call

    elapsed = time.monotonic() - started
    result = {**result, "elapsed_s": elapsed, "budget_s": budget}
    evidence = {"result": result, "elapsed_s": elapsed, "budget_s": budget,
                "prompt_chars": len(prompt or "")}
    resolve_calls_record_call(
        "codex", model or "", "subscription", 0.0, latency=elapsed, executor="codex",
        outcome="lane_failure", disposition="failed",
        disposition_reason=lane_recovery.classify_lane_failure(result),
        http_status=result.get("http_status") or result.get("status_code"),
        retry_after=result.get("retry_after_s"),
        provider_error=json.dumps(evidence, ensure_ascii=True, default=str))


def codex_delegate_sandbox(cwd):
    """Read Codex's merged config through the same app-server that executes warm turns."""
    daemon = _CodexDaemon()
    try:
        settings = daemon.read_codex_effective_config(cwd)
    finally:
        daemon.shutdown()
    configured = settings.get("sandbox_mode")
    workspace = settings.get("sandbox_workspace_write") or {}
    effective = "workspace-write"
    divergence = None
    if configured is not None and configured != effective:
        divergence = {"configured_mode": configured, "effective_mode": effective,
                      "reason": "reviewed approval implies workspace-write"}
    return {"sandbox": effective, "sandbox_policy": {"type": "workspaceWrite",
            "writableRoots": workspace.get("writable_roots", []),
            "networkAccess": workspace.get("network_access", False)},
            "sandbox_divergence": divergence}


def _verified_codex_thread_policy(result, requested_sandbox):
    """Validate the server's effective policy before starting a turn."""
    policy = result.get("sandbox")
    mode = _CODEX_POLICY_MODE_BY_TYPE.get(policy.get("type")) if isinstance(policy, dict) else None
    if mode is None:
        return None, "codex did not report a supported effective sandbox policy"
    if requested_sandbox is not None and mode != requested_sandbox:
        return None, "codex effective sandbox does not match the explicit caller request"
    if mode == _CODEX_FULL_ACCESS_MODE and requested_sandbox != _CODEX_FULL_ACCESS_MODE:
        return None, "danger-full-access requires an explicit caller sandbox opt-in"
    return {"sandbox": mode, "sandbox_policy": policy}, None


def codex_turn_sandbox_policy(sandbox):
    """Build the complete explicit sandbox policy required by Codex turn/start."""
    sandbox = config.validate_codex_sandbox_mode(sandbox)
    return {"type": "readOnly" if sandbox == config.CODEX_READ_ONLY_SANDBOX_MODE else "workspaceWrite",
            "networkAccess": config.codex_network_access_enabled_for_sandbox(sandbox)}


def _codex_turn_policy_override(sandbox, policy_receipt):
    if sandbox is None:
        return {}
    policy = dict(policy_receipt["sandbox_policy"])
    if sandbox != _CODEX_FULL_ACCESS_MODE:
        policy.update(codex_turn_sandbox_policy(sandbox))
    policy_receipt["sandbox_policy"] = policy
    return {"sandboxPolicy": policy}


def _codex_thread_request_parameters(thread, task_cwd, approval_policy, bare_model, sandbox):
    if thread:
        method, params = "thread/resume", {"threadId": thread}
    else:
        method, params = "thread/start", {"cwd": task_cwd, "approvalPolicy": approval_policy}
        if bare_model:
            params["model"] = bare_model
    if sandbox is not None:
        params["sandbox"] = sandbox
    return method, params


def _codex_worker_home_marker_path(worker_home):
    return Path(worker_home) / config.CODEX_POOL_OWNER_MARKER_FILENAME


def _mark_codex_worker_home_owned(worker_home):
    """Stamp a worker home with this process's recycle-proof owner identity."""
    from .warm_stdio_daemon import WARM_OWNER_BOOT_ENV, WARM_OWNER_PID_ENV, _warm_owner_marker_env
    marker = _warm_owner_marker_env(_CodexDaemon._LANE_LABEL)
    marker_path = _codex_worker_home_marker_path(worker_home)
    marker_payload = {
        WARM_OWNER_PID_ENV: marker[WARM_OWNER_PID_ENV],
        WARM_OWNER_BOOT_ENV: marker[WARM_OWNER_BOOT_ENV],
    }
    config.update_json(
        marker_path, lambda _current: marker_payload,
        reason="codex daemon worker-home ownership marker", keep_backups=0,
    )


def _remove_codex_worker_home(worker_home):
    """Best-effort teardown; cleanup failure can never break a pool call or shutdown."""
    if worker_home is None:
        return
    try:
        shutil.rmtree(worker_home)
    except FileNotFoundError:
        return
    except Exception as exc:
        config.warn_once(f"[spendguard] codex worker-home cleanup failed for {worker_home}: {exc}")


def _reap_orphaned_codex_worker_homes(worker_home_root, now=None):
    """Remove stale, marked worker homes only when their pid+create-time owner is provably dead."""
    from .warm_stdio_daemon import (
        WARM_OWNER_BOOT_ENV, WARM_OWNER_IDENTITY_DEAD, WARM_OWNER_PID_ENV, WARM_OWNER_PSUTIL_VERSION_ENV,
        _warm_owner_identity_state,
    )
    root = Path(worker_home_root)
    report = {"scanned": [], "reaped": [], "preserved": [], "errors": []}
    if not root.is_dir():
        return report
    # This is compared with the marker file's modification time.
    current_time = time.time() if now is None else now
    stale_age_s = config.codex_daemon_worker_home_stale_age_s()
    for worker_home in root.iterdir():
        if not worker_home.is_dir() or not worker_home.name.startswith(_execution_accessors.CODEX_POOL_WORKER_PREFIX):
            continue
        marker_path = _codex_worker_home_marker_path(worker_home)
        if not marker_path.is_file():
            continue
        report["scanned"].append(str(worker_home))
        try:
            marker = json.loads(marker_path.read_text())
            owner_pid = int(marker[WARM_OWNER_PID_ENV])
            owner_state = _warm_owner_identity_state(owner_pid, marker.get(WARM_OWNER_BOOT_ENV),
                                                     marker.get(WARM_OWNER_PSUTIL_VERSION_ENV))
            stale = current_time - marker_path.stat().st_mtime >= stale_age_s
            if owner_state != WARM_OWNER_IDENTITY_DEAD or not stale:
                report["preserved"].append(str(worker_home))
                continue
            shutil.rmtree(worker_home)
            report["reaped"].append(str(worker_home))
        except Exception as exc:
            report["errors"].append(f"{worker_home}: {exc}")
    return report


def _codex_rpc_auth_failure(error):
    """Parse structured protocol error codes; never infer authentication from prose."""
    if not isinstance(error, dict):
        return False
    if (error.get("httpStatusCode") in _CODEX_AUTH_HTTP_STATUSES
            or error.get("code") in _CODEX_AUTH_ERROR_CODES
            or error.get("codexErrorInfo") in _CODEX_AUTH_ERROR_CODES):
        return True
    return any(_codex_rpc_auth_failure(value) for value in error.values() if isinstance(value, dict))


def _codex_pool_error_result(error, thread, **extra):
    return {"text": None, "thread": thread, "error": str(error),
            "provider_error": error,
            "auth_error": _codex_rpc_auth_failure(error), **extra}


def _reap_codex_orphans():
    """Reclaim codex app-servers orphaned by a dead host (the cross-session leak the user hit as warm-daemon
    saturation / thrashing). Structural + safe-by-construction: reaps ONLY servers carrying spendguard's own
    owner-marker whose recorded owner is dead — never a live pool's servers, never the user's own codex. Called at
    pool startup and on every health tick so it runs continuously, not just once. Best-effort: a reap failure must
    never break warming or the advisor."""
    try:
        from .warm_stdio_daemon import reap_orphaned_warm_servers
        report = reap_orphaned_warm_servers(lane=_CodexDaemon._LANE_LABEL, execute=True)
        if report.get("reaped"):
            config.warn_once(f"[spendguard] reaped {len(report['reaped'])} orphaned codex app-server(s): "
                             f"{report['reaped']}")
        return report
    except Exception as exc:
        config.warn_once(f"[spendguard] codex orphan reap failed: {exc}")
        return None


def _mcp_disable_flags(**kwargs):
    """Share Codex MCP overrides with the warm app-server."""
    return _execution_accessors.resolve__mcp_disable_flags(**kwargs)


class _CodexDaemon(_WarmStdioJsonRpcDaemon):
    """One warm `codex app-server` + a concurrent JSON-RPC client over it. The transport/lifecycle is inherited;
    this subclass owns the codex handshake, the thread/turn flow, and the (threadId, turnId) notification demux."""

    _LANE_LABEL = "codex"
    STARTUP_TIMEOUT_S = STARTUP_TIMEOUT_S     # mirror the module constants for the shared base (handshake / idle timer)
    CALL_TIMEOUT_S = CALL_TIMEOUT_S
    STARTUP_TIMEOUT_S = STARTUP_TIMEOUT_S
    IDLE_TIMEOUT_S = IDLE_TIMEOUT_S

    def __init__(self):
        super().__init__()
        self._turn_waiters = {}                # (thread_id, turn_id) -> completion waiter
        self._pending_turn_notifications = {}  # notification can race ahead of the turn/start response

    def _lease_marker_env(self):
        return {config.CODEX_LEASE_ACTIVE_ENV: "1"}

    # ── codex notification demux (by threadId/turnId), overriding the base no-op ──────────────────────────────
    def _drop_turn_waiter(self, waiter):
        key = (waiter.get("turn_thread_id"), waiter.get("turn_id"))
        with self._state_lock:
            if self._turn_waiters.get(key) is waiter:
                self._turn_waiters.pop(key, None)

    def _extra_waiters_to_fail(self):
        with self._state_lock:
            return list(self._turn_waiters.values())

    def _route_notification(self, msg):
        method = msg.get("method")
        if method not in ("item/completed", "turn/completed"):
            return
        params = msg.get("params") or {}
        turn = params.get("turn") or {}
        turn_id = params.get("turnId") or turn.get("id")
        key = (params.get("threadId"), turn_id)
        with self._state_lock:
            waiter = self._turn_waiters.get(key)
            if waiter is None:
                # A tiny turn can complete before this reader handles the turn/start response that reveals its id.
                # Retain the complete evidence and replay it as soon as correlation exists instead of dropping it.
                self._pending_turn_notifications.setdefault(key, []).append(msg)
                return
            if method == "item/completed":
                item = params.get("item") or {}
                if item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                    waiter["texts"].append(item["text"])
            else:
                waiter["turn"] = turn
                waiter["turn_event"].set()

    def _on_response(self, waiter, msg):
        """A turn/start response reveals the turn id; install correlation and replay notifications that won the race."""
        if not waiter.get("turn_thread_id"):
            return
        turn_id = ((msg.get("result") or {}).get("turn") or {}).get("id")
        if turn_id:
            self._correlate_turn_waiter(waiter, waiter["turn_thread_id"], turn_id)

    def _correlate_turn_waiter(self, waiter, thread_id, turn_id):
        """Install turn correlation and replay real notifications that won the response/notification race."""
        key = (thread_id, turn_id)
        with self._state_lock:
            waiter["turn_id"] = turn_id
            self._turn_waiters[key] = waiter
            pending = self._pending_turn_notifications.pop(key, [])
        for notification in pending:
            self._route_notification(notification)

    # ── codex spawn + handshake, overriding the base hooks ────────────────────────────────────────────────────
    def _spawn_cmd(self):
        exe = _execution_accessors.resolve__bin()
        if not exe:
            return None
        mcp_flags = (_mcp_disable_flags(pool_worker=True) if getattr(self, "_pool_worker", False)
                     else _mcp_disable_flags())
        return [exe, "app-server"] + _execution_accessors.resolve__plugin_disable_flags() + mcp_flags

    def _handshake(self, p):
        """`initialize` (multiplexed through the reader) then the fire-and-forget `initialized`."""
        rid = self._next_id()
        w = self._register_waiter(rid)
        try:
            self._write_rpc(p, {"jsonrpc": "2.0", "id": rid, "method": "initialize",
                           "params": {"clientInfo": {"name": "spendguard", "title": "spendguard",
                                                     "version": "1"}}})
            ok = (w["event"].wait(self.STARTUP_TIMEOUT_S) and bool(w["msg"])
                  and not w["msg"].get("__dead__") and not w["msg"].get("error"))
        finally:
            self._drop_waiter(rid)
        if not ok:
            return False
        self._write_rpc(p, {"jsonrpc": "2.0", "method": "initialized", "params": {}})   # OSError → base _spawn fails it
        return True

    def read_worker_rate_limits(self, timeout=None):
        """Read plan limits through this daemon's existing correlated JSON-RPC channel."""
        effective_timeout = timeout if timeout and timeout > 0 else RATE_LIMITS_READ_TIMEOUT_S
        self._cancel_idle_shutdown()
        try:
            process = self.ensure_running()
            if process is None:
                return {"rate_limits": None, "error": "codex warm app-server unavailable"}
            request_id = self._next_id()
            waiter = self._register_waiter(request_id)
            try:
                try:
                    self._write_rpc(process, {"jsonrpc": "2.0", "id": request_id,
                                              "method": _execution_accessors.CODEX_APP_SERVER_RATE_LIMITS_METHOD,
                                              "params": None})
                except (BrokenPipeError, OSError):
                    return {"rate_limits": None, "error": "codex warm rate-limits transport failed"}
                if not waiter["event"].wait(effective_timeout):
                    return {"rate_limits": None, "error": "codex warm rate-limits request timed out"}
                message = waiter["msg"]
            finally:
                self._drop_waiter(request_id)
            if not isinstance(message, dict) or message.get("__dead__") or message.get("error"):
                return {"rate_limits": None, "error": "codex warm rate-limits response unavailable"}
            payload = message.get("result")
            if not isinstance(payload, dict):
                return {"rate_limits": None, "error": "codex warm rate-limits response malformed"}
            return {"rate_limits": payload, "error": None}
        finally:
            self._schedule_idle_shutdown()

    def read_codex_effective_config(self, cwd, timeout=None):
        """Resolve Codex's own merged configuration without starting a model turn."""
        process = self.ensure_running()
        if process is None:
            raise RuntimeError("codex app-server unavailable for effective configuration")
        request_id = self._next_id()
        waiter = self._register_waiter(request_id)
        try:
            self._write_rpc(process, {"jsonrpc": "2.0", "id": request_id, "method": "config/read",
                                      "params": {"cwd": os.path.abspath(cwd), "includeLayers": False}})
            if not waiter["event"].wait(timeout or self.STARTUP_TIMEOUT_S):
                raise RuntimeError("codex effective configuration request timed out")
            message = waiter["msg"]
            if not isinstance(message, dict) or message.get("error") or message.get("__dead__"):
                raise RuntimeError(f"codex effective configuration request failed: {message}")
            settings = (message.get("result") or {}).get("config")
            if not isinstance(settings, dict):
                raise RuntimeError("codex effective configuration response malformed")
            return settings
        finally:
            self._drop_waiter(request_id)

    def _record_codex_warm_process_evidence(self, evidence_execution_id, sandbox, process):
        if not evidence_execution_id:
            return False
        from .delegate_phase_evidence import write_delegate_process_phase_evidence
        from .execution_journal import durable_execution_payload_paths
        write_delegate_process_phase_evidence(
            durable_execution_payload_paths(evidence_execution_id)["stdout"],
            {"spawn_ms": getattr(process, "_spendguard_spawn_ms", None),
             "handshake_ms": getattr(process, "_spendguard_handshake_ms", None),
             "startup_scope": "shared warm worker lifetime"})
        self._reference_warm_stderr_archive(process, (evidence_execution_id,))
        if sandbox == config.CODEX_READ_ONLY_SANDBOX_MODE:
            return False
        self._bind_warm_execution_process(evidence_execution_id, process.pid)
        return self._warm_execution_cancelled(evidence_execution_id)

    def run_warm(self, prompt, model=None, thread=None, reasoning=None, sandbox="read-only", cwd=None,
                 timeout=None, recycle_on_timeout=None, admission_deadline=None, admission_callback=None,
                 task_deadlines=None, output_schema=None):
        """Run a delegation over a shared app-server and settle all acquired leases.

        A caller deadline ends its request. A timed-out turn discards its process
        so an incomplete write or running turn cannot contaminate another request.
        """
        if recycle_on_timeout is None:
            recycle_on_timeout = config.codex_daemon_admission_settings()["recycle_on_timeout"]
        prompt = (prompt or "")
        eff_timeout = timeout if (timeout and timeout > 0) else CALL_TIMEOUT_S
        if task_deadlines is None:
            from spendguard.manage.routing import FanAdmissionClock
            local_clock = FanAdmissionClock([0], admission_bound=eff_timeout, execution_bound=eff_timeout,
                                            monotonic=time.monotonic, admission_deadline=admission_deadline)
            task_deadlines = local_clock.task_deadlines(0)
            external_admission = admission_callback

            def commit_local_codex_admission():
                if external_admission is not None and external_admission() is False:
                    return False
                return local_clock.record_fan_admission(0)

            admission_callback = commit_local_codex_admission
        if sandbox is not None and sandbox not in _CODEX_POLICY_MODE_BY_TYPE.values():
            return {"text": None, "thread": thread, "error": f"unsupported codex sandbox {sandbox!r}"}
        self._cancel_idle_shutdown()
        attempt_started = time.monotonic()
        evidence_execution_id = self._enter_warm_evidence_scope()
        held_session_leases = set()
        try:
            for attempt in (1, 2):
                current_deadline = task_deadlines.execution_deadline or task_deadlines.admission_deadline
                if time.monotonic() >= current_deadline:
                    return {"text": None, "thread": thread, "error": "codex task deadline expired",
                            "timed_out": task_deadlines.execution_deadline is not None,
                            "reason": "dispatch_saturated" if task_deadlines.execution_deadline is None else None}
                if evidence_execution_id and sandbox != config.CODEX_READ_ONLY_SANDBOX_MODE:
                    if self._warm_execution_cancelled(evidence_execution_id):
                        return {"text": None, "thread": thread, "error": "delegate execution cancelled"}
                p = self.ensure_running()
                if p is None:
                    return {"text": None, "thread": None, "error": "codex app-server would not start"}
                if self._record_codex_warm_process_evidence(evidence_execution_id, sandbox, p):
                    self.shutdown()
                    return {"text": None, "thread": thread, "error": "delegate execution cancelled"}
                def remaining_timeout():
                    deadline = task_deadlines.execution_deadline or task_deadlines.admission_deadline
                    return max(0.0, deadline - time.monotonic())

                task_cwd = os.path.abspath(cwd or _SAFE_CWD)
                bare_model = model.split(":", 1)[-1] if model else None
                approval_policy = "never"
                if thread:
                    register_codex_session_lease = _execution_accessors.resolve_hold_execution_codex_session
                    register_codex_session_lease(thread, p.pid)
                    held_session_leases.add((thread, p.pid))
                thread_method, thread_params = _codex_thread_request_parameters(
                    thread, task_cwd, approval_policy, bare_model, sandbox)
                rid = self._next_id()
                w = self._register_waiter(rid)
                try:
                    try:
                        request = {"jsonrpc": "2.0", "id": rid, "method": thread_method,
                                   "params": thread_params}
                        self._write_rpc(p, request, task_deadlines=task_deadlines)
                    except (BrokenPipeError, OSError) as error:
                        if isinstance(error, TimeoutError):
                            admitted = task_deadlines.execution_deadline is not None
                            return {"text": None, "thread": thread,
                                    "reason": None if admitted else "dispatch_saturated",
                                    "timed_out": admitted, "error": "codex task write timed out",
                                    "_recycle_worker": True}
                        w["dead"] = True
                        w["msg"] = {"__dead__": True, "error": f"{type(error).__name__}: {error}"}
                        w["event"].set()
                    got = w["event"].wait(remaining_timeout())
                    msg = w["msg"] if got else None
                finally:
                    self._drop_waiter(rid)
                if msg is not None and msg.get("__dead__"):       # the pipe died under us → restart once, then retry
                    self.shutdown()
                    if attempt == 2:
                        config.warn_once("[spendguard] codex warm daemon: a call still failed after a restart — the "
                                         "lane is degrading to the metered API this run (not the advisor breaking)")
                        return {"text": None, "thread": thread, "error": "codex app-server call failed after restart"}
                    _record_codex_broker_retry_failure(
                        {"error": "codex app-server pipe failed", "transport_error": True, "provider_error": msg},
                        model, prompt, attempt_started, eff_timeout)
                    continue
                if msg is None:                                   # THIS call timed out; the pipe may still be alive
                    if task_deadlines.execution_deadline is None:
                        return {"text": None, "thread": thread, "reason": "dispatch_saturated",
                                "error": "codex admission deadline expired"}
                    return {"text": None, "thread": thread, "error": f"codex warm call timeout ({eff_timeout:.0f}s)",
                            "timed_out": True}
                if msg.get("error"):
                    return _codex_pool_error_result(msg["error"], thread)
                new_thread = ((msg.get("result") or {}).get("thread") or {}).get("id") or thread
                policy_receipt, policy_error = _verified_codex_thread_policy(msg.get("result") or {}, sandbox)
                if policy_error:
                    return {"text": None, "thread": new_thread, "error": policy_error}

                register_codex_session_lease = _execution_accessors.resolve_hold_execution_codex_session
                record_delegate_codex_thread = _execution_accessors.resolve_capture_execution_codex_thread
                register_codex_session_lease(new_thread, p.pid)
                held_session_leases.add((new_thread, p.pid))
                record_delegate_codex_thread(new_thread, evidence_execution_id)

                turn_params = {"threadId": new_thread, "input": [{"type": "text", "text": prompt}],
                               "cwd": task_cwd, "approvalPolicy": approval_policy}
                if output_schema is not None:
                    turn_params["outputSchema"] = output_schema
                turn_params.update(_codex_turn_policy_override(sandbox, policy_receipt))
                if bare_model:
                    turn_params["model"] = bare_model
                effort = _execution_accessors.resolve__codex_effort(reasoning)
                if effort:
                    turn_params["effort"] = effort
                turn_rid = self._next_id()
                turn_waiter = self._register_waiter(turn_rid, turn_thread_id=new_thread, turn_id=None,
                                                    texts=[], turn=None)
                try:
                    def admit_codex_turn_write(write, descriptor, pending):
                        if task_deadlines.execution_deadline is None:
                            if admission_callback is None or admission_callback() is False:
                                raise TimeoutError("codex admission refused")
                        if (task_deadlines.execution_deadline is None
                                or time.monotonic() >= task_deadlines.execution_deadline):
                            raise TimeoutError("codex execution deadline expired")
                        return write(descriptor, pending)

                    try:
                        self._write_rpc(p, {"jsonrpc": "2.0", "id": turn_rid, "method": "turn/start",
                                            "params": turn_params}, admit_write=admit_codex_turn_write,
                                        task_deadlines=task_deadlines)
                    except TimeoutError:
                        self.shutdown()
                        return {"text": None, "thread": new_thread, "error": "codex task deadline expired",
                                "timed_out": task_deadlines.execution_deadline is not None,
                                "reason": "dispatch_saturated" if task_deadlines.execution_deadline is None else None}
                    except (BrokenPipeError, OSError) as error:
                        turn_waiter["dead"] = True
                        turn_waiter["msg"] = {"__dead__": True, "error": f"{type(error).__name__}: {error}"}
                        turn_waiter["event"].set()
                        turn_waiter["turn_event"].set()
                    got_response = turn_waiter["event"].wait(remaining_timeout())
                    turn_msg = turn_waiter["msg"] if got_response else None
                    if turn_msg and not turn_msg.get("__dead__") and not turn_msg.get("error"):
                        turn_waiter["turn_event"].wait(remaining_timeout())
                    completed_turn = turn_waiter["turn"]
                    caller_timed_out = turn_msg is None or (not turn_msg.get("error") and completed_turn is None)
                finally:
                    self._drop_waiter(turn_rid)
                    self._drop_turn_waiter(turn_waiter)
                if turn_waiter["dead"]:
                    self.shutdown()
                    if task_deadlines.execution_deadline is not None:
                        return {"text": None, "thread": new_thread,
                                "error": "codex connection lost after admission",
                                "reason": "broker_connection_lost_after_admission", **policy_receipt}
                    if attempt == 2:
                        return {"text": None, "thread": new_thread,
                                "error": "codex app-server turn failed after restart", **policy_receipt}
                    _record_codex_broker_retry_failure(
                        {"error": "codex app-server turn pipe failed", "transport_error": True,
                         "provider_error": turn_msg}, model, prompt, attempt_started, eff_timeout)
                    continue
                if turn_msg is not None and turn_msg.get("error"):
                    return {**_codex_pool_error_result(turn_msg["error"], new_thread), **policy_receipt}
                if caller_timed_out:
                    self.shutdown()
                    return {"text": None, "thread": new_thread,
                            "error": f"codex warm call timeout ({eff_timeout:.0f}s)", "timed_out": True,
                            **policy_receipt}
                status = completed_turn.get("status")
                if status != "completed":
                    error = completed_turn.get("error") or f"codex turn {status or 'failed'}"
                    return {**_codex_pool_error_result(error, new_thread, tool_error=True), **policy_receipt}
                text = "".join(turn_waiter["texts"]).strip()
                return {"text": text or None, "thread": new_thread,
                        "turn": turn_waiter.get("turn_id"), "process_pid": getattr(p, "pid", None),
                        "turn_status": status,
                        "error": None if text else "empty codex reply", **policy_receipt}
        finally:
            try:
                for leased_thread, leased_pid in held_session_leases:
                    _execution_accessors.resolve_settle_execution_codex_session(leased_thread, leased_pid)
            finally:
                try:
                    self._leave_warm_evidence_scope(evidence_execution_id)
                finally:
                    self._schedule_idle_shutdown()


# ── ONE host-broker facade per process.  Its owner proxies into the existing private-stdio daemon; clients attach
# over the Unix socket.  The module API remains the singleton's BOUND METHODS (assignment, not duplicate definitions). ──
class _CodexDaemonPool:
    """Exclusive worker leases behind the existing host broker and dispatch admission bucket.

    Workers retain sole ownership of spawn, polling and reap. The pool only leases instances and
    keeps the configured floor warm; no process lifecycle or semaphore implementation lives here.
    """

    CALL_TIMEOUT_S = CALL_TIMEOUT_S
    STARTUP_TIMEOUT_S = STARTUP_TIMEOUT_S

    # Class-level defaults so the exit/fork state reads safe however the object was
    # constructed (a test may build a pool with __new__ and never run __init__);
    # __init__ and _reset_codex_pool_in_child replace them with per-instance state.
    _pool_exited = False
    _pool_fork_pending = False
    _pool_fork_lock = threading.Lock()
    _pool_starters = None

    def __init__(self, worker_factory, size=None):
        from .dispatch import _Bucket, codex_pool_sizing_snapshot
        settings = config.codex_daemon_pool_settings()
        self._size = settings["size"] if size is None else int(size)
        if self._size < 1:
            raise ValueError("codex daemon pool size must be positive")
        self._configured_size = self._size
        self._started_sizing = codex_pool_sizing_snapshot(None if size is None else self._size)
        self._size = self._started_sizing["effective_size"]
        self._binding_setting = self._started_sizing["binding_limit"]["setting"]
        self._binding_value = self._started_sizing["binding_limit"]["value"]
        self._workers = [worker_factory() for _ in range(self._size)]
        self._pool_worker_factory = worker_factory
        self._worker_homes = {}
        for index, worker in enumerate(self._workers):
            self._configure_pool_worker(index, worker, settings["isolate_homes"])
        self._slots = _Bucket(_POOL_SLOT_KEY, None, rpm=0)
        self._pool_lock = threading.Condition()
        self._idle_workers = list(self._workers)
        self._pool_stopping = threading.Event()
        self._pool_exited = False   # one-way latch set by pool_shutdown (the interpreter-exit path)
        self._pool_monitor = None
        self._pool_recoveries = set()
        self._pool_starters = None
        self._pool_warming = set()
        self._pool_warm_results = {}
        self._pool_degraded = {}
        self._pool_restart_requested = threading.Event()
        self._pool_lifecycle_events = deque(maxlen=_POOL_LIFECYCLE_LOG_CAPACITY)
        self._pool_lifecycle_counts = Counter()
        self._pool_retirement_reasons = Counter()
        self._pool_leases = {}
        self._pool_worker_started = {}
        self._pool_last_errors = {}
        self._pool_fork_lock = threading.Lock()
        self._pool_fork_pending = False

    def _ensure_codex_pool_after_fork(self):
        if not self._pool_fork_pending:
            return
        with self._pool_fork_lock:
            if self._pool_fork_pending:
                replacement = type(self)(self._pool_worker_factory, size=self._configured_size)
                self.__dict__.update(replacement.__dict__)

    def _pool_record_lifecycle(self, event, reason, worker):
        with self._pool_lock:
            # This lifecycle event timestamp is returned to status clients in other processes.
            self._pool_lifecycle_events.append({"timestamp": time.time(), "event": event,
                                                "reason": reason, "worker": id(worker)})
            self._pool_lifecycle_counts[event] += 1
            if event == "retire":
                self._pool_retirement_reasons[reason] += 1
            if event == "spawn":
                self._pool_worker_started[id(worker)] = time.monotonic()

    def pool_lifecycle_status(self):
        """Return bounded lifecycle evidence and lifetime event counts."""
        self._ensure_codex_pool_after_fork()
        from .dispatch import codex_pool_sizing_snapshot
        current_sizing = codex_pool_sizing_snapshot()
        restart_required = current_sizing != self._started_sizing
        with self._pool_lock:
            now = time.monotonic()
            workers = []
            for index, worker in enumerate(self._workers):
                worker_id = id(worker)
                started = self._pool_worker_started.get(worker_id)
                lease = self._pool_leases.get(worker_id)
                workers.append({"worker": worker_id, "slot": index,
                                "state": ("degraded" if index in self._pool_degraded else
                                          "leased" if lease else "idle" if worker in self._idle_workers else "recovering"),
                                "lease_holder": lease, "age_s": now - started if started is not None else None,
                                "last_error": self._pool_last_errors.get(worker_id) or self._pool_degraded.get(index)})
            return {"started_sizing": self._started_sizing, "current_sizing": current_sizing,
                    "restart_required": restart_required,
                    "restart_notice": config.POOL_SIZING_RESTART_NOTICE if restart_required else None,
                    "configured_size": self._configured_size, "effective_size": self._size,
                    "binding_limit": {"setting": self._binding_setting, "value": self._binding_value},
                    "workers": workers, "degraded_count": len(self._pool_degraded),
                    "counts": dict(self._pool_lifecycle_counts),
                    "events": list(self._pool_lifecycle_events),
                    "retirements_by_reason": dict(self._pool_retirement_reasons)}

    def pool_log_capacity_limit(self):
        """Explain the warm helper count when the owner starts."""
        self._ensure_codex_pool_after_fork()
        print(f"[spendguard] codex warm helpers configured {self._configured_size}, "
              f"effective {self._size}: from {self._binding_setting}={self._binding_value}", file=sys.stderr)

    def _configure_pool_worker(self, index, worker, isolate_homes):
        worker._keep_warm = True
        worker._pool_worker = True
        home = _execution_accessors.resolve_codex_daemon_worker_home(index) if isolate_homes else None
        if home is None:
            return
        _mark_codex_worker_home_owned(home)
        worker._environment_overrides = {"CODEX_HOME": str(home)}
        self._worker_homes[id(worker)] = home

    def _remove_pool_worker_home(self, worker):
        _remove_codex_worker_home(self._worker_homes.pop(id(worker), None))

    def _pool_reclaim_before_warming(self):
        _reap_codex_orphans()
        for worker_home in tuple(self._worker_homes.values()):
            report = _reap_orphaned_codex_worker_homes(Path(worker_home).parent)
            if report["errors"]:
                config.warn_once(f"[spendguard] codex worker-home orphan reap gaps: {report['errors']}")

    def _pool_warm_reserved_worker(self, worker):
        result = None
        try:
            if self._pool_stopping.is_set():
                return
            already_running = worker.running()
            result = worker.ensure_running()
            if result is not None and not already_running:
                self._pool_record_lifecycle("spawn", "initial warmup", worker)
        except Exception as exc:
            config.warn_once(f"[spendguard] codex pool startup: {exc}")
        finally:
            with self._pool_lock:
                self._pool_warming.discard(id(worker))
                self._pool_warm_results[id(worker)] = result
                stopping = self._pool_stopping.is_set()
                if not stopping and result is not None:
                    self._idle_workers.append(worker)
                self._pool_lock.notify_all()
            if stopping:
                worker.shutdown()
            elif result is None:
                self._pool_start_recovery(worker, owns_slot=False)

    def pool_start_warming(self):
        """Reserve starters before admitting calls; publish each ready child independently."""
        self._ensure_codex_pool_after_fork()
        with self._pool_lock:
            if self._pool_exited or self._pool_starters is not None:
                return
            self._pool_warming = {id(worker) for worker in self._idle_workers}
            self._idle_workers.clear()
            self._pool_starters = tuple(threading.Thread(target=self._pool_warm_reserved_worker,
                                                        args=(worker,), daemon=True) for worker in self._workers)
            self._pool_monitor = threading.Thread(target=self._pool_maintain_warmth, daemon=True)
        threading.Thread(target=self._pool_launch_starters, daemon=True).start()

    def _pool_launch_starters(self):
        """Reaping and worker startup never own a serving or stopping lock."""
        self._pool_reclaim_before_warming()
        with self._pool_lock:
            if self._pool_stopping.is_set():
                return
            for starter in self._pool_starters:
                starter.start()
            self._pool_monitor.start()

    def pool_ensure_running(self):
        self.pool_start_warming()
        with self._pool_lock:
            self._pool_lock.wait_for(lambda: not self._pool_warming or self._pool_exited)
            return next((result for result in self._pool_warm_results.values() if result is not None), None)

    def _pool_maintain_warmth(self):
        interval = config.codex_daemon_pool_settings()["health_interval_s"]
        while not self._pool_stopping.wait(interval):
            with self._pool_lock:
                degraded_count = len(self._pool_degraded)
            try:
                config.save_state(config.CODEX_POOL_HEALTH_STATE_NAME,
                                  {"asof": time.time(), "degraded_count": degraded_count,
                                   "effective_size": self._size, "health_interval_s": interval}, loud=False)
            except Exception as exc:
                config.warn_once(f"[spendguard] codex pool health snapshot gap: {exc}")
            # Continuously reclaim orphaned codex app-servers (a host that died WHILE this pool runs leaks its
            # servers too), so the leak can never accumulate between restarts — the active reaper the user asked for.
            _reap_codex_orphans()
            from .warm_stdio_daemon import _warm_owner_identity_state, WARM_OWNER_IDENTITY_DEAD
            reap_report = _execution_accessors.resolve_reap_execution_codex_sessions(
                executable=_execution_accessors.resolve__bin(), owner_identity_state=_warm_owner_identity_state,
                dead_identity=WARM_OWNER_IDENTITY_DEAD)
            for error in reap_report.get("errors", []):
                self._pool_record_lifecycle("reaper_error", str(error), self)
            # Idle health work leases through the same bucket. Agentic leases have an independent
            # deadline in pool_run_warm, so even an invocation that never returns is reclaimed.
            from .dispatch import DispatchTimeout
            try:
                self._slots.acquire(0)
            except DispatchTimeout:
                continue
            worker = None
            transferred = False
            try:
                with self._pool_lock:
                    if self._idle_workers:
                        worker = self._idle_workers.pop(0)
                if worker is not None and not worker.running():
                    self._pool_start_recovery(worker)
                    transferred = True
            except Exception as exc:
                config.warn_once(f"[spendguard] codex pool health: {exc}")
            finally:
                with self._pool_lock:
                    if worker is not None and not transferred:
                        self._idle_workers.append(worker)
                        self._pool_lock.notify_all()
                if not transferred:
                    self._slots.release()

    def _pool_checkin_worker(self, worker, release_slot=True):
        with self._pool_lock:
            self._pool_leases.pop(id(worker), None)
            self._idle_workers.append(worker)
            self._pool_lock.notify_all()
        if release_slot:
            self._slots.release()

    def _pool_start_recovery(self, worker, retire=False, owns_slot=True):
        """Transfer exactly one existing lease to the existing asynchronous recovery path."""
        def supervise_pool_recovery():
            try:
                self._pool_invoke_recovery(worker, retire, owns_slot)
            except BaseException as exc:
                with self._pool_lock:
                    if not self._pool_stopping.is_set():
                        config.warn_once(f"[spendguard] codex pool recovery failed: {exc}")

        recovery = threading.Thread(target=supervise_pool_recovery, daemon=True)
        with self._pool_lock:
            if not self._pool_stopping.is_set():
                self._pool_recoveries = {thread for thread in self._pool_recoveries if thread.is_alive()}
                recovery.start()
                self._pool_recoveries.add(recovery)
                return
        self._pool_checkin_worker(worker, release_slot=owns_slot)

    def _pool_invoke_recovery(self, worker, retire, owns_slot):
        if owns_slot:
            self._pool_recover_worker(worker, retire)
        else:
            self._pool_recover_worker(worker, retire, owns_slot=False)

    def _pool_recover_worker(self, worker, retire=False, owns_slot=True):
        """Keep a failed child's lease until its own lifecycle has reaped and replaced it."""
        with self._pool_lock:
            slot_index = self._workers.index(worker)
        settings = config.codex_daemon_pool_settings()
        backoff = settings["respawn_backoff_s"]
        ceiling = max(backoff, settings["resource_exhaustion_backoff_s"], settings["health_interval_s"])
        reaped = False
        try:
            while not self._pool_stopping.is_set():
                try:
                    if not reaped:
                        if retire:
                            worker._retired_from_pool = True
                            self._pool_record_lifecycle("retire", "lease no progress", worker)
                        worker.shutdown()
                        reaped = True
                    if self._pool_stopping.is_set():
                        break
                    if retire:
                        # A late return must not mutate the next lease's daemon/process registries.
                        replacement = self._pool_worker_factory()
                        self._remove_pool_worker_home(worker)
                        self._configure_pool_worker(slot_index, replacement, settings["isolate_homes"])
                        with self._pool_lock:
                            stopping = self._pool_stopping.is_set()
                            if not stopping:
                                lease = self._pool_leases.pop(id(worker), None)
                                if lease is not None:
                                    self._pool_leases[id(replacement)] = lease
                                self._workers[slot_index] = replacement
                        if stopping:
                            replacement.shutdown()
                            self._remove_pool_worker_home(replacement)
                            break
                        worker = replacement
                        retire = False
                    if worker.ensure_running() is not None:
                        self._pool_record_lifecycle("spawn", "worker recovery", worker)
                        with self._pool_lock:
                            self._pool_degraded.pop(slot_index, None)
                        break
                    failure = "worker spawn returned no process"
                    resource_exhausted = True
                except Exception as exc:
                    failure = str(exc)
                    resource_exhausted = isinstance(exc, OSError) and exc.errno == errno.EMFILE
                with self._pool_lock:
                    if self._pool_stopping.is_set():
                        break
                    self._pool_degraded[slot_index] = failure
                    self._pool_lock.notify_all()
                    config.warn_once(f"[spendguard] DEGRADED codex pool slot {slot_index}: {failure}; retrying respawn")
                if owns_slot:
                    self._slots.release()
                    owns_slot = False
                if resource_exhausted:
                    backoff = max(backoff, settings["resource_exhaustion_backoff_s"])
                if self._pool_stopping.wait(backoff):
                    break
                backoff = min(ceiling, backoff * config.CODEX_POOL_RESPAWN_BACKOFF_MULTIPLIER)
            if self._pool_stopping.is_set():
                worker.shutdown()
        finally:
            self._pool_checkin_worker(worker, release_slot=owns_slot)

    def pool_run_warm(self, prompt, **kwargs):
        self._ensure_codex_pool_after_fork()
        from .dispatch import DispatchTimeout
        pool_attempt_started = time.monotonic()
        admission_timeout = kwargs.pop("admission_timeout", None)
        admission_deadline = kwargs.pop("admission_deadline", None)
        admission_callback = kwargs.pop("admission_callback", None)
        task_deadlines = kwargs.pop("task_deadlines", None)
        kwargs = {"prompt": prompt, **kwargs}
        admission_settings = config.codex_daemon_admission_settings()
        if kwargs.get("recycle_on_timeout") is None:
            kwargs["recycle_on_timeout"] = admission_settings["recycle_on_timeout"]
        caller_timeout_s = kwargs.get("timeout")
        deadline_s = caller_timeout_s or admission_settings["lease_max_s"]
        if deadline_s <= 0:
            deadline_s = admission_settings["lease_max_s"]
        # A long read-only turn can think in silence, so a deadline stated beyond the lane default is the only bound
        # on it. Shorter turns, and turns that write files, are still reclaimed when they show no progress.
        silence_limit_s = admission_settings["lease_idle_s"]
        if (kwargs.get("sandbox") or "read-only") == "read-only" and caller_timeout_s \
                and caller_timeout_s > config.lane_default_timeout_s("codex"):
            silence_limit_s = math.inf
        if task_deadlines is None:
            from spendguard.manage.routing import FanAdmissionClock
            pool_clock = FanAdmissionClock([0], admission_bound=(admission_timeout if admission_timeout is not None
                                                                  else deadline_s),
                                           execution_bound=deadline_s, monotonic=time.monotonic,
                                           admission_deadline=admission_deadline)
            task_deadlines = pool_clock.task_deadlines(0)
            external_pool_admission = admission_callback

            def commit_pool_turn_admission():
                if external_pool_admission is not None and external_pool_admission() is False:
                    return False
                return pool_clock.record_fan_admission(0)

            admission_callback = commit_pool_turn_admission

        def pool_task_deadline():
            return task_deadlines.execution_deadline or task_deadlines.admission_deadline

        result = None
        attempted_workers = set()
        for _ in range(self._size):
            result = None
            recycle = retry_auth = retire = transferred = False
            try:
                remaining = pool_task_deadline() - time.monotonic()
                if remaining <= 0:
                    return {"text": None, "thread": kwargs.get("thread"), "reason": "dispatch_saturated",
                            "error": "codex task deadline expired"}
                self._slots.acquire(max(0, remaining))
            except DispatchTimeout as exc:
                failure = {"text": None, "thread": kwargs.get("thread"), "error": str(exc)}
                if task_deadlines.execution_deadline is None:
                    failure["reason"] = "dispatch_saturated"
                    failure["error"] = "codex admission deadline expired"
                return failure
            with self._pool_lock:
                if self._pool_may_expand_checkout(attempted_workers):
                    worker = self._pool_worker_factory()
                    self._configure_pool_worker(len(self._workers), worker,
                                                config.codex_daemon_pool_settings()["isolate_homes"])
                    self._workers.append(worker)
                    self._idle_workers.append(worker)
                    self._size = len(self._workers)
                available = self._pool_lock.wait_for(
                    lambda: (any(id(candidate) not in attempted_workers for candidate in self._idle_workers)
                             or len(self._pool_degraded) == self._size),
                    timeout=max(0, pool_task_deadline() - time.monotonic()))
                if not available or pool_task_deadline() - time.monotonic() <= 0:
                    self._slots.release()
                    failure = {"text": None, "thread": kwargs.get("thread"), "error": "codex pool checkout timeout"}
                    if task_deadlines.execution_deadline is None:
                        failure["reason"] = "dispatch_saturated"
                        failure["error"] = "codex admission deadline expired"
                    return failure
                if not any(id(candidate) not in attempted_workers for candidate in self._idle_workers):
                    self._slots.release()
                    return {"text": None, "thread": kwargs.get("thread"), "reason": "codex_pool_unavailable",
                            "error": "codex pool unavailable: all workers are recovering"}
                worker = next(candidate for candidate in self._idle_workers
                              if id(candidate) not in attempted_workers)
                self._idle_workers.remove(worker)
                # This lease start instant is returned to status clients in other processes.
                self._pool_leases[id(worker)] = {"pid": os.getpid(), "thread": threading.get_ident(),
                                                  "started_at": time.time()}
                attempted_workers.add(id(worker))
            try:
                if self._size > 1 and time.monotonic() >= pool_task_deadline():
                    return {"text": None, "thread": kwargs.get("thread"), "error": "codex pool checkout timeout",
                            "reason": "dispatch_saturated" if task_deadlines.execution_deadline is None else None}
                call_kwargs = {**kwargs, "task_deadlines": task_deadlines, "admission_callback": admission_callback}
                if kwargs.get("recycle_on_timeout") or self._size > 1:
                    call_kwargs["recycle_on_timeout"] = False
                if kwargs.get("recycle_on_timeout"):
                    completed = threading.Event()
                    outcome = {}

                    def invoke_pool_lease(leased_worker=worker, options=call_kwargs,
                                          completion=completed, reply=outcome):
                        try:
                            reply["result"] = leased_worker.run_warm(**options)
                        except BaseException as exc:
                            reply["exception"] = exc
                        finally:
                            completion.set()

                    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_request_scope as ledger_request_scope
                    # Span the lease's cancellation scope across the lease budget (an agentic turn is minutes), not
                    # the 5s ledger-read default — otherwise an incidental serving-path ledger op after 5s of a
                    # healthy long lease raises LedgerQueryDeadline and fails a completed turn. Never shorter than
                    # the old default (no regression); explicit cancellation on lease timeout is unaffected below.
                    with ledger_request_scope(deadline_s=max(config.LEDGER_QUERY_DEADLINE_S,
                                                             pool_task_deadline() - time.monotonic())) as lease_reads:
                        lease_context = contextvars.copy_context()
                        threading.Thread(target=lease_context.run, args=(invoke_pool_lease,), daemon=True).start()
                        while not completed.is_set():
                            remaining_s = pool_task_deadline() - time.monotonic()
                            if remaining_s <= 0:
                                lease_reads.cancel_ledger_request()
                                transferred = True
                                if task_deadlines.execution_deadline is not None:
                                    self._pool_start_recovery(worker, retire=True)
                                else:
                                    threading.Thread(target=self._pool_finish_expired_lease,
                                                     args=(worker, completed, admission_settings["lease_idle_s"]),
                                                     daemon=True).start()
                                result = {"text": None, "thread": kwargs.get("thread"),
                                          "error": "codex caller deadline expired", "timed_out": True}
                                break
                            completed.wait(min(admission_settings["lease_idle_s"], remaining_s))
                            if completed.is_set():
                                break
                            if worker.seconds_since_last_activity() >= silence_limit_s:
                                lease_reads.cancel_ledger_request()
                                retire = True
                                result = {"text": None, "thread": kwargs.get("thread"),
                                          "error": "codex lease no-progress deadline expired", "timed_out": True}
                                break
                        if result is not None:
                            pass
                        elif "exception" in outcome:
                            raise outcome["exception"]
                        else:
                            result = outcome["result"]
                else:
                    # Named gap: the opt-out synchronous path has no heartbeat-based lease recovery.
                    result = worker.run_warm(**call_kwargs)
                if task_deadlines.execution_deadline is None and result.get("timed_out"):
                    result = {**result, "reason": "dispatch_saturated"}
                if result.get("error"):
                    with self._pool_lock:
                        self._pool_last_errors[id(worker)] = result["error"]
                retry_auth = bool(result.get("auth_error")) and task_deadlines.execution_deadline is None
                recycle = (result.pop("_recycle_worker", False) or retire or retry_auth
                           or (hasattr(worker, "running") and not worker.running()))
            except BaseException:
                recycle = True
                raise
            finally:
                # Recovery retains this lease, but never delays the response or healthy-child failover.
                if transferred:
                    pass
                elif recycle:
                    try:
                        self._pool_start_recovery(worker, retire)
                    except BaseException:
                        self._pool_checkin_worker(worker)
                        raise
                else:
                    self._pool_checkin_worker(worker)
            if not retry_auth or len(attempted_workers) >= self._size:
                break
            _record_codex_broker_retry_failure(result, kwargs.get("model"), prompt,
                                               pool_attempt_started, deadline_s)
        if result is not None and "auth_error" in result:
            result = {key: value for key, value in result.items() if key != "auth_error"}
        return result

    def _pool_may_expand_checkout(self, attempted_workers):
        return not self._pool_has_pending_starts() and not any(
            id(candidate) not in attempted_workers for candidate in self._idle_workers)

    def _pool_has_pending_starts(self):
        return (self._pool_warming or self._pool_degraded
                or any(recovery.is_alive() for recovery in self._pool_recoveries))

    def _pool_finish_expired_lease(self, worker, completed, idle_s):
        """Retain the exclusive slot until the timed-out call returns or stops progressing."""
        while not completed.wait(idle_s):
            if worker.seconds_since_last_activity() >= idle_s:
                self._pool_start_recovery(worker, retire=True)
                return
        if hasattr(worker, "running") and not worker.running():
            self._pool_start_recovery(worker)
        else:
            self._pool_checkin_worker(worker)

    def read_pool_rate_limits(self, timeout=None):
        """Lease one warm worker for a bounded control-surface read."""
        self._ensure_codex_pool_after_fork()
        from .dispatch import DispatchTimeout
        effective_timeout = timeout if timeout and timeout > 0 else RATE_LIMITS_READ_TIMEOUT_S
        deadline = time.monotonic() + effective_timeout
        try:
            self._slots.acquire(effective_timeout)
        except DispatchTimeout as exc:
            return {"rate_limits": None, "error": str(exc)}
        worker = None
        try:
            with self._pool_lock:
                available = self._pool_lock.wait_for(lambda: bool(self._idle_workers),
                                                     timeout=max(0, deadline - time.monotonic()))
                if not available:
                    return {"rate_limits": None, "error": "codex pool rate-limits checkout timed out"}
                worker = self._idle_workers.pop(0)
            return worker.read_worker_rate_limits(timeout=max(0, deadline - time.monotonic()))
        except Exception as exc:
            return {"rate_limits": None, "error": str(exc)}
        finally:
            if worker is not None:
                with self._pool_lock:
                    self._idle_workers.append(worker)
                    self._pool_lock.notify_all()
            self._slots.release()

    def pool_running(self):
        self._ensure_codex_pool_after_fork()
        return any(worker.running() for worker in self._workers)

    def pool_restart_requested(self):
        """Expose the resource-exhaustion health signal to the launchd-supervised broker owner."""
        self._ensure_codex_pool_after_fork()
        return self._pool_restart_requested.is_set()

    def pool_has_active_leases(self):
        """Read the existing lease record under its checkout/checkin lock."""
        self._ensure_codex_pool_after_fork()
        with self._pool_lock:
            return bool(self._pool_leases)

    def pool_shutdown(self, deadline=None):
        if self._pool_fork_pending:
            self._pool_exited = True
            return
        with self._pool_lock:
            self._pool_stopping.set()
            self._pool_exited = True
            monitor = self._pool_monitor
            recoveries = tuple(self._pool_recoveries)
            workers = tuple(self._workers)
            self._pool_lock.notify_all()
        if deadline is None:
            deadline = time.monotonic() + config.read_declared_package_exit_grace_s()
        self._pool_finish_stopping(workers, monitor, recoveries, deadline)

    def _pool_finish_stopping(self, workers, monitor, recoveries, deadline):
        children = tuple(self._pool_capture_child_identity(worker) for worker in workers)
        stoppers = tuple(threading.Thread(target=self._pool_stop_child, args=(worker,), daemon=True)
                         for worker in workers)
        for stopper in stoppers:
            stopper.start()
        from spendguard.store.configuration import join_package_exit_thread
        for thread in (*stoppers, monitor, *recoveries, *(self._pool_starters or ())):
            join_package_exit_thread(thread, deadline)
        for recovery in recoveries:
            if recovery.is_alive():
                config.warn_once(f"[spendguard] codex pool recovery thread did not stop: {recovery.name}")
        for child in (*children, *self._pool_capture_unpublished_children()):
            self._pool_kill_recorded_child(child)

    def _pool_stop_child(self, worker):
        worker._retired_from_pool = True
        if worker.running():
            self._pool_record_lifecycle("retire", "pool shutdown", worker)
        worker.shutdown()
        self._remove_pool_worker_home(worker)

    def _pool_capture_child_identity(self, worker):
        from .lane_orphan_provenance import read_recorded_lane_group
        import psutil

        child = getattr(worker, "_proc", None)
        if child is None or not isinstance(child.pid, int):
            return
        try:
            record = read_recorded_lane_group(child.pid)
            if (record is not None and record["owner_pid"] == os.getpid()
                    and record["owner_start_time"] == psutil.Process().create_time()):
                return record
        except (OSError, psutil.Error) as exc:
            config.warn_once(f"[spendguard] codex pool child cleanup identity unavailable: {exc}")

    def _pool_capture_unpublished_children(self):
        """A child stuck in its handshake has provenance before it has worker._proc."""
        from .lane_orphan_provenance import LANE_PROVENANCE_DIRECTORY, read_recorded_lane_group
        import psutil

        owner_pid = os.getpid()
        owner_started = psutil.Process(owner_pid).create_time()
        children = []
        for path in (config.HOME / LANE_PROVENANCE_DIRECTORY).glob("*.json"):
            try:
                record = read_recorded_lane_group(int(path.stem))
                if (record is not None and record["owner_pid"] == owner_pid
                        and record["owner_start_time"] == owner_started
                        and record["lane"] == _CodexDaemon._LANE_LABEL):
                    children.append(record)
            except psutil.NoSuchProcess:
                continue
            except (OSError, ValueError, psutil.Error) as exc:
                config.warn_once(f"[spendguard] codex pool unpublished child identity unavailable: {exc}")
        return children

    def _pool_kill_recorded_child(self, record):
        """Revalidate the captured PID/start identity before signalling a stuck child."""
        from .lane_orphan_provenance import read_recorded_lane_group
        from .process_group_reaper import PROCESS_GROUP_FORCE_KILL_SIGNAL, signal_owned_process_group
        import psutil

        if record is None:
            return
        try:
            if read_recorded_lane_group(record["root_pid"]) == record:
                signal_owned_process_group(record["pgid"], PROCESS_GROUP_FORCE_KILL_SIGNAL)
        except (OSError, psutil.Error) as exc:
            config.warn_once(f"[spendguard] codex pool child cleanup identity unavailable: {exc}")

    def _reset_codex_pool_in_child(self):
        """Discard inherited leases, locks, and worker transports after fork."""
        self._pool_fork_lock = threading.Lock()
        self._pool_lock = threading.Condition()
        self._pool_stopping = threading.Event()
        self._pool_monitor = None
        self._pool_recoveries = set()
        self._workers = []
        self._idle_workers = []
        self._pool_fork_pending = True

    ensure_running = pool_ensure_running
    run_warm = pool_run_warm
    read_rate_limits = read_pool_rate_limits
    running = pool_running
    shutdown = pool_shutdown


from .codex_daemon_broker import _CodexDaemonBroker

_LOCAL_DAEMON = _CodexDaemonPool(_CodexDaemon)
_DAEMON = _CodexDaemonBroker(_LOCAL_DAEMON)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_LOCAL_DAEMON._reset_codex_pool_in_child)
run_warm = _DAEMON.broker_run_warm      # existing lane/callers' API (codex_exec.run_prompt → codex_daemon.run_warm)
read_rate_limits = _DAEMON.broker_read_rate_limits
pool_lifecycle_status = _DAEMON.broker_pool_lifecycle_status
ensure_running = _DAEMON.broker_ensure_running
running = _DAEMON.broker_running
shutdown = _DAEMON.broker_shutdown


def run_dedicated_codex_broker_owner():
    """Run the sole pool-building facade with this process's exact PID/create-time marker."""
    from .warm_stdio_daemon import _warm_owner_marker_env
    owner = _CodexDaemonBroker(_LOCAL_DAEMON, owner_marker=_warm_owner_marker_env(_CodexDaemon._LANE_LABEL))
    return owner.broker_owner_serve_forever()

from spendguard.store.configuration import EXIT_PHASE_LEDGER_WORKERS, register_configured_package_exit_stop

register_configured_package_exit_stop("codex_daemon_shutdown", EXIT_PHASE_LEDGER_WORKERS,
                                      lambda deadline: shutdown(deadline=deadline), persistent=True)


from . import token_operations_accessors as _token_operations_accessors

_token_operations_accessors.set_ensure_running_resolver(ensure_running)
_token_operations_accessors.set_read_rate_limits_resolver(read_rate_limits)
_token_operations_accessors.set_run_warm_resolver(run_warm)
_token_operations_accessors.set_codex_delegate_sandbox_resolver(codex_delegate_sandbox)
_token_operations_accessors.set_RATE_LIMITS_READ_TIMEOUT_S_resolver(lambda: RATE_LIMITS_READ_TIMEOUT_S)
_token_operations_accessors.set_run_dedicated_codex_broker_owner_resolver(lambda *a, **k: run_dedicated_codex_broker_owner(*a, **k))


def read_codex_pool_status():
    """Read the broker owner's workers, leases and bounded lifecycle evidence."""
    return pool_lifecycle_status()

def codex_event_stream_usage(stdout):
    """Best-effort (input_tokens, output_tokens) from the --json event stream: scan every JSON line for
    the usage field names wherever they appear, keep the LARGEST seen (events report cumulative totals).
    Mechanical extraction only — absent/unparseable usage is (0, 0), never invented."""
    in_tok = out_tok = 0

    def _scan(d):
        nonlocal in_tok, out_tok
        if isinstance(d, list):                       # usage can sit inside ARRAYS too (a choices/items/events list) —
            for it in d:                               # the contract is "field names ANYWHERE in the stream", so descend
                _scan(it)                              # into lists as well as dicts, else array-nested usage reads 0.
            return
        if not isinstance(d, dict):
            return
        for k, v in d.items():
            if isinstance(v, (dict, list)):
                _scan(v)
            elif k == "input_tokens" and isinstance(v, (int, float)):
                in_tok = max(in_tok, int(v))
            elif k == "output_tokens" and isinstance(v, (int, float)):
                out_tok = max(out_tok, int(v))
    for ln in iter_jsonl_records(stdout or ""):
        s = ln.strip()
        if not s.startswith("{"):
            continue
        try:
            _scan(json.loads(s))
        except Exception:
            continue
    return in_tok, out_tok



_token_operations_accessors.set_codex_event_stream_usage_resolver(codex_event_stream_usage)
