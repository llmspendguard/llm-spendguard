"""Host-wide Unix-socket broker for the warm Codex daemon.

The app-server itself deliberately remains the existing private-stdio daemon.  The process holding
``config.single_instance_lock("codex-daemon")`` owns those pipes and exposes only ``run_warm`` over a framed local
socket; every other process is a client.  Lock ownership, not a pid file or a signal, is the sole authority for stale
socket reclamation.
"""
from spendguard.generate.execution import execution_accessors as _execution_accessors
import contextlib
import contextvars
import errno
import json
import os
import random
import select
import socket
import struct
import threading
import time
from pathlib import Path

from ... import config
from ..routing import FanAdmissionClock, TaskDeadlines
from .warm_stdio_daemon import _warm_owner_marker_env


_PROTOCOL_VERSION = 1
_ADMISSION_HANDSHAKE_METHOD = "admission_handshake"
_FRAME_HEADER = struct.Struct("!I")
_MAX_FRAME_BYTES = int(config._cfg_get("advisor", "codex_daemon_broker_max_frame_bytes", 16 * 1024 * 1024))
_ATTACH_TIMEOUT_S = float(config._cfg_get("advisor", "codex_daemon_broker_attach_timeout_s",
                                           config._cfg_get("advisor", "codex_daemon_broker_connect_timeout_s",
                                                           config.CODEX_BROKER_ATTACH_TIMEOUT_DEFAULT_S)))
_OWNER_START_TIMEOUT_S = float(config._cfg_get("advisor", "codex_daemon_broker_owner_start_timeout_s",
                                               config.CODEX_BROKER_OWNER_START_TIMEOUT_DEFAULT_S))
_CONNECT_ATTEMPT_CAP = max(1, int(config._cfg_get("advisor", "codex_daemon_broker_connect_attempt_cap", 4)))
_CONNECT_BACKOFF_INITIAL_S = float(config._cfg_get("advisor", "codex_daemon_broker_connect_backoff_initial_s", 0.02))
_CONNECT_BACKOFF_MULTIPLIER = 2
# A short absence window prevents a burst of callers from probing the same
# missing endpoint; a changed path identity invalidates it immediately.
_MISSING_SOCKET_CACHE_TTL_S = float(config._cfg_get("advisor", "codex_daemon_missing_socket_cache_ttl_s", 1.0))
_MISSING_SOCKET_CACHE_LOCK = threading.Lock()
_MISSING_SOCKET_CACHE = {}
_RESPONSE_GRACE_S = float(config._cfg_get("advisor", "codex_daemon_broker_response_grace_s", 5.0))
_LOCK_NAME = "codex-daemon"
_BROKER_PEER_PEEK_BYTES = 1
CODEX_BROKER_OWNER_LANE = "codex"
CODEX_BROKER_POST_ADMISSION_FAILURE_REASON = "delegate_execution_post_admission_failed"
_DETACHED_BROKER_WORKER = object()
_BROKER_ATTACH_LIVE_CHECK = contextvars.ContextVar("broker_attach_live_check", default=None)
_BROKER_BACKOFF_JITTER_FLOOR = 0.75
_BROKER_BACKOFF_JITTER_CEILING = 1.25


def _record_admitted_broker_worker_evidence(execution_id, *, root=None, transport_error=None,
                                            worker_state=None, worker_error=None, result=None):
    """Atomically add broker evidence to the admitted job's existing journal."""
    from . import execution_journal
    try:
        with execution_journal._locked_durable_execution(execution_id, root) as directory:
            state = json.loads((directory / execution_journal.EXECUTION_STATE_FILENAME).read_text())
            if state["state"] != "running":
                return
            if transport_error is not None:
                state["broker_transport_reattach_count"] = state.get("broker_transport_reattach_count", 0) + 1
                state["broker_transport_last_error"] = str(transport_error)
            if worker_state is not None:
                state["broker_worker_state"] = worker_state
                if worker_error is not None:
                    state["broker_worker_error"] = str(worker_error)
            if result is not None:
                execution_journal._persist_locked_execution_payload(
                    directory, state, envelope={"broker_result": result})
            execution_journal._write_durable_execution_state(directory, state)
    except OSError as error:
        raise execution_journal.DurableExecutionPersistenceError(
            f"broker evidence persistence failed for execution {execution_id}") from error


class _BrokerAttachImportFailure:
    def __init__(self, error):
        self.error = error


def _stale_consumer_attach_error(error):
    from spendguard.platform._version import __version__
    install_root = Path(__file__).resolve().parents[4]
    return {"error": (f"spendguard install in this venv is stale/broken (running {__version__}; "
                      f"attach-client import failed: {error}) — run `pip install -e {install_root}`; "
                      "uncounted local fallback refused")}


# A request timeout is a turn deadline, distinct from the short attach deadline.
# Startup and response grace allow the owner to return a recorded result even when
# the turn itself uses its full allowance. Both sides use the same timeout policy.
def _broker_response_timeout(kwargs, local):
    call_timeout = kwargs.get("timeout")
    admission_deadline = kwargs.get("admission_deadline")
    admission_remaining = (max(0.0, admission_deadline - time.monotonic()) if admission_deadline is not None
                           else float(kwargs.get("admission_timeout") or 0))
    return ((float(call_timeout) if call_timeout and call_timeout > 0 else float(local.CALL_TIMEOUT_S))
            + admission_remaining
            + _RESPONSE_GRACE_S + getattr(local, "STARTUP_TIMEOUT_S", 0))


# Interpret the owner reply only after reading the full frame. Persistence errors
# must propagate as their original type: turning them into a retry would risk a
# duplicate turn after the owner has already recorded (or attempted to record) it.
def _broker_response_result(response):
    if "persistence_error" in response:
        from .execution_journal import DurableExecutionPersistenceError
        raise DurableExecutionPersistenceError(response["persistence_error"])
    if response.get("version") != _PROTOCOL_VERSION:
        return _BrokerAttachImportFailure(
            ImportError(f"broker protocol {response.get('version')} is incompatible with client "
                        f"protocol {_PROTOCOL_VERSION}"))
    result = response.get("result")
    return result if isinstance(result, dict) else None


def _close_broker_client_connection(connection):
    with contextlib.suppress(Exception):
        if connection is not None:
            connection.close()


def _wake_broker_accept_waiter():
    """Interrupt the owner's blocking accept so the serve loop sees the stop now.

    Closing the listener from another thread does not interrupt an accept already
    blocked on it, so the loop would only notice the stop at its next accept
    timeout — past any plausible exit grace. Connecting to the owner's own
    endpoint returns the wake connection from accept at once; the loop, seeing
    the stop set, closes it and exits.
    """
    wake = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        wake.settimeout(config.LEDGER_REQUEST_DISCONNECT_POLL_S)
        wake.connect(str(_socket_path()))
    except OSError:
        pass
    finally:
        wake.close()


def _broker_budget_deadline(budget):
    key = object()
    clock = FanAdmissionClock([key], admission_bound=budget, execution_bound=budget, monotonic=time.monotonic)
    return clock.task_deadlines(key).admission_deadline


def _receive_broker_admission_request(connection, read_timeout):
    request = _receive_frame(connection, _broker_budget_deadline(read_timeout))
    connection.settimeout(read_timeout)
    if (request.get("version") == _PROTOCOL_VERSION
            and request.get("method") == _ADMISSION_HANDSHAKE_METHOD):
        _send_frame(connection, {"version": _PROTOCOL_VERSION, "admission_supported": True,
                                 "admission_deadline_supported": True, "two_phase_admission": True})
        request = _receive_frame(connection, _broker_budget_deadline(read_timeout))
    return request


def _negotiate_broker_admission(connection, deadline=None):
    try:
        _send_frame(connection, {"version": _PROTOCOL_VERSION, "method": _ADMISSION_HANDSHAKE_METHOD, "kwargs": {}},
                    deadline)
    except BrokenPipeError:
        # A saturated owner can send its refusal and close before this write.
        pass
    handshake = _receive_frame(connection, deadline)
    return handshake


def _broker_handshake_refusal(handshake):
    """Both generations declare saturation before any execution handover."""
    result = handshake["result"]
    retryable = handshake.get("admission_retryable") or result.get("reason") == "dispatch_saturated"
    return None if retryable and _BROKER_ATTACH_LIVE_CHECK.get() is not None else result


@contextlib.contextmanager
def _broker_request_ledger_lifetime(connection, *, deadline_s=None):
    """Give the provider thread a cancellable ledger scope for the call lifetime."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_request_scope as ledger_request_scope

    with ledger_request_scope(deadline_s=deadline_s) as request_reads:
        yield request_reads


def _run_broker_request_with_socket_owner(connection, local, method, kwargs, execution, ledger_lifetime_s):
    """Run provider work separately while this serving thread owns all socket reads."""
    from . import execution_journal

    reservation = threading.Event()
    admission_reply = threading.Event()
    finished = threading.Event()
    peer_abandoned = threading.Event()
    state = {}
    task_deadlines = kwargs.get("task_deadlines")
    fallback_deadline = _broker_budget_deadline(ledger_lifetime_s) if task_deadlines is None else None
    commit_deadline = task_deadlines.admission_deadline if task_deadlines is not None else kwargs.get("admission_deadline")
    if commit_deadline is None and kwargs.get("admission_timeout") is not None:
        commit_deadline = _broker_budget_deadline(kwargs["admission_timeout"])
    two_phase = execution.get("two_phase_admission") is True

    def await_broker_admission():
        reservation.set()
        remaining = max(0.0, commit_deadline - time.monotonic()) if commit_deadline is not None else None
        accepted = admission_reply.wait(remaining) and state.get("admitted", False)
        return accepted if two_phase else None

    def execute_broker_request():
        try:
            with _broker_request_ledger_lifetime(connection, deadline_s=ledger_lifetime_s) as request_reads, \
                    execution_journal.durable_execution_scope(execution.get("id"), root=execution.get("root")):
                state["request_reads"] = request_reads
                if peer_abandoned.is_set():
                    request_reads.cancel_ledger_request()
                if method == "run_warm":
                    if kwargs.get("admission_timeout") is not None or kwargs.get("admission_deadline") is not None:
                        kwargs["admission_callback"] = await_broker_admission
                    state["result"] = local.run_warm(**kwargs)
                    if state.get("admitted") and execution.get("id"):
                        if isinstance(state["result"], dict):
                            worker_error = state["result"].get("error")
                            worker_text = state["result"].get("text")
                            if not worker_error and (not isinstance(worker_text, str) or not worker_text.strip()):
                                worker_error = "codex broker worker exited without a result"
                            _record_admitted_broker_worker_evidence(
                                execution["id"], root=execution.get("root"),
                                worker_state="failed" if worker_error else "done",
                                worker_error=worker_error, result=state["result"])
                        else:
                            _record_admitted_broker_worker_evidence(
                                execution["id"], root=execution.get("root"), worker_state="failed",
                                worker_error="codex broker worker exited without a result")
                elif method == "read_rate_limits":
                    state["result"] = local.read_rate_limits(**kwargs)
                else:
                    state["result"] = local.pool_lifecycle_status()
        except BaseException as exc:
            state["error"] = exc
            if state.get("admitted") and execution.get("id"):
                _record_admitted_broker_worker_evidence(
                    execution["id"], root=execution.get("root"), worker_state="failed",
                    worker_error=f"{type(exc).__name__}: {exc}")
        finally:
            finished.set()

    worker = threading.Thread(target=execute_broker_request, name="codex-broker-provider", daemon=True)
    worker.start()
    try:
        while not finished.is_set():
            if reservation.is_set() and not admission_reply.is_set():
                try:
                    if two_phase:
                        if commit_deadline is not None:
                            connection.settimeout(max(0.0, commit_deadline - time.monotonic()))
                        _send_frame(connection, {"version": _PROTOCOL_VERSION, "admission_reserved": True})
                        reply = _receive_frame(connection, commit_deadline)
                        connection.settimeout(None)
                        state["admitted"] = (time.monotonic() < commit_deadline
                                             and reply.get("version") == _PROTOCOL_VERSION
                                             and reply.get("admission_go") is True)
                        if state["admitted"] and task_deadlines is not None:
                            task_deadlines.publish_remote_admission(reply["admitted_at"], reply["execution_deadline"],
                                                                    reply.get("estimate_s"), reply.get("grace"))
                    else:
                        _send_frame(connection, {"version": _PROTOCOL_VERSION, "admitted": True})
                        state["admitted"] = True
                except (TimeoutError, ConnectionError, OSError):
                    state["admitted"] = False
                finally:
                    admission_reply.set()
            active_deadline = (task_deadlines.execution_deadline or task_deadlines.admission_deadline
                               if task_deadlines is not None else fallback_deadline)
            wait_s = config.LEDGER_REQUEST_DISCONNECT_POLL_S
            if active_deadline is not None:
                wait_s = min(wait_s, max(0.0, active_deadline - time.monotonic()))
            if finished.wait(wait_s):
                break
            if active_deadline is not None and time.monotonic() >= active_deadline:
                peer_abandoned.set()
                request_reads = state.get("request_reads")
                if request_reads is not None:
                    request_reads.cancel_ledger_request()
                break
            try:
                readable, _, _ = select.select([connection], [], [], 0)
                if readable and not connection.recv(_BROKER_PEER_PEEK_BYTES, socket.MSG_PEEK):
                    peer_abandoned.set()
                    if not state.get("admitted") or not execution.get("id"):
                        request_reads = state.get("request_reads")
                        if request_reads is not None:
                            request_reads.cancel_ledger_request()
                    break
            except (OSError, ValueError, TypeError):
                pass
    finally:
        admission_reply.set()
        active_deadline = (task_deadlines.execution_deadline or task_deadlines.admission_deadline
                           if task_deadlines is not None else fallback_deadline)
        detached_worker = peer_abandoned.is_set() and state.get("admitted") and execution.get("id")
        if not detached_worker:
            worker.join(max(0.0, active_deadline - time.monotonic()) if active_deadline is not None else None)
    if detached_worker:
        return _DETACHED_BROKER_WORKER
    if not finished.is_set():
        return {"error": "codex broker task deadline expired"}
    if "error" in state:
        raise state["error"]
    return state["result"]


def _read_recorded_broker_worker_outcome(execution_id):
    from . import execution_journal
    with execution_journal._locked_durable_execution(execution_id) as directory:
        state = json.loads((directory / execution_journal.EXECUTION_STATE_FILENAME).read_text())
        envelope_text = (directory / execution_journal.EXECUTION_PAYLOAD_FILENAMES["envelope"]).read_text()
    envelope = json.loads(envelope_text) if envelope_text else None
    result = envelope.get("broker_result") if isinstance(envelope, dict) else None
    return state, result if isinstance(result, dict) else None


def _recover_admitted_broker_worker(task_deadlines, transport_error):
    """Observe the admitted worker's journal until its recorded outcome or deadline."""
    from . import execution_journal
    execution_id = execution_journal.current_durable_execution_id()
    execution_deadline = task_deadlines.execution_deadline if task_deadlines is not None else None
    if execution_id is None or execution_deadline is None:
        return {"reason": "broker_connection_lost_after_admission", "error": transport_error}
    _record_admitted_broker_worker_evidence(execution_id, transport_error=transport_error)
    while True:
        record, result = _read_recorded_broker_worker_outcome(execution_id)
        if result is not None:
            result_text = result.get("text")
            if (record.get("broker_worker_state") == "failed" or result.get("error") or
                    not isinstance(result_text, str) or not result_text.strip()):
                return {**result, "reason": CODEX_BROKER_POST_ADMISSION_FAILURE_REASON,
                        "error": result.get("error") or record.get("broker_worker_error") or
                                 "codex broker worker exited without a result"}
            return result
        if record.get("broker_worker_state") == "failed":
            return {"reason": CODEX_BROKER_POST_ADMISSION_FAILURE_REASON,
                    "error": record.get("broker_worker_error") or "codex broker worker exited without a result"}
        if time.monotonic() >= execution_deadline:
            return {"reason": CODEX_BROKER_POST_ADMISSION_FAILURE_REASON,
                    "error": f"{transport_error}; job deadline with grace expired"}
        threading.Event().wait(min(config.LEDGER_REQUEST_DISCONNECT_POLL_S,
                                   max(0.0, execution_deadline - time.monotonic())))


def _broker_invalid_response_outcome(committed, error):
    if committed:
        return {"reason": CODEX_BROKER_POST_ADMISSION_FAILURE_REASON,
                "error": f"codex broker invalid response after admission: {error}"}
    return {"error": f"codex broker invalid response refused: {error}"}


def _broker_committed_execution_outcome(result, committed):
    if not committed:
        return result
    if isinstance(result, dict):
        if result.get("reason") == "dispatch_saturated":
            return {"reason": CODEX_BROKER_POST_ADMISSION_FAILURE_REASON,
                    "error": "codex broker refused reservation after admission"}
        if result.get("error") or not isinstance(result.get("text"), str) or not result["text"].strip():
            return {**result, "reason": CODEX_BROKER_POST_ADMISSION_FAILURE_REASON,
                    "error": result.get("error") or "codex broker worker exited without a result"}
        return result
    return {"reason": CODEX_BROKER_POST_ADMISSION_FAILURE_REASON,
            "error": "codex broker worker exited without a result"}


def _socket_path():
    configured = config._cfg_get("advisor", "codex_daemon_socket_path", None)
    path = Path(os.path.expanduser(os.fspath(configured))) if configured else config.HOME / "codex-daemon.sock"
    return path if path.is_absolute() else config.HOME / path


class _BrokerOwnerAbsent(ConnectionError):
    """The endpoint cannot accept connections and no process owns the broker lock."""


def _broker_socket_identity(path):
    try:
        stat = path.stat()
        return (stat.st_dev, stat.st_ino, stat.st_ctime_ns)
    except FileNotFoundError:
        return None


def _connect_broker_with_missing_cache(connection, path):
    """Share negative probes until expiry or a replacement socket appears."""
    with _MISSING_SOCKET_CACHE_LOCK:
        identity = _broker_socket_identity(path)
        cached = _MISSING_SOCKET_CACHE.get(path)
        if cached and cached[0] > time.monotonic() and cached[1] == identity:
            raise _BrokerOwnerAbsent("cached unavailable broker socket")
        _MISSING_SOCKET_CACHE.pop(path, None)
        try:
            connection.connect(str(path))
        except FileNotFoundError:
            _MISSING_SOCKET_CACHE[path] = (time.monotonic() + _MISSING_SOCKET_CACHE_TTL_S, identity)
            raise _BrokerOwnerAbsent("missing broker socket") from None
        except ConnectionRefusedError:
            # The singleton lock is the authority for ownership, including an owner
            # that is starting but has not yet begun listening.
            with config.single_instance_lock(_LOCK_NAME) as available:
                if available:
                    _MISSING_SOCKET_CACHE[path] = (time.monotonic() + _MISSING_SOCKET_CACHE_TTL_S, identity)
                    raise _BrokerOwnerAbsent("broker socket has no owner") from None
            raise


def _receive_broker_chunk(connection, remaining, deadline):
    """Poll cancellation only before handover; committed reads keep their execution budget."""
    live_check = _BROKER_ATTACH_LIVE_CHECK.get()
    if live_check is None:
        return _broker_read_committed_chunk(connection, remaining, deadline)
    while True:
        if live_check is not None:
            live_check()
        left = deadline - time.monotonic() if deadline is not None else connection.gettimeout()
        if left is not None and left <= 0:
            raise TimeoutError("codex broker request-read deadline expired")
        wait = min(left, config.LEDGER_REQUEST_DISCONNECT_POLL_S) if left is not None else None
        connection.settimeout(wait if live_check is not None else left)
        try:
            return connection.recv(remaining)
        except socket.timeout:
            if live_check is None:
                raise


def _broker_read_committed_chunk(connection, remaining, deadline):
    if deadline is not None:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("codex broker request-read deadline expired")
        connection.settimeout(left)
    return connection.recv(remaining)


def _receive_exact(connection, size, deadline=None):
    chunks = []
    remaining = size
    while remaining:
        chunk = _receive_broker_chunk(connection, remaining, deadline)
        if not chunk:
            raise ConnectionError("broker connection closed mid-frame")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _receive_frame(connection, deadline=None):
    size = _FRAME_HEADER.unpack(_receive_exact(connection, _FRAME_HEADER.size, deadline))[0]
    if size > _MAX_FRAME_BYTES:
        raise ValueError("broker frame exceeds configured limit")
    value = json.loads(_receive_exact(connection, size, deadline).decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("broker frame is not an object")
    return value


def _broker_write_payload(connection, payload, deadline):
    live_check = _BROKER_ATTACH_LIVE_CHECK.get()
    if live_check is None or not callable(getattr(connection, "send", None)):
        connection.sendall(payload)
        return
    if deadline is None:
        raise ValueError("cancellable broker write requires its admission deadline")
    remaining = memoryview(payload)
    while remaining:
        live_check()
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("codex broker request-write deadline expired")
        connection.settimeout(min(left, config.LEDGER_REQUEST_DISCONNECT_POLL_S))
        try:
            written = connection.send(remaining)
        except socket.timeout:
            continue
        if not written:
            raise ConnectionError("broker closed while writing request")
        remaining = remaining[written:]


def _send_frame(connection, value, deadline=None):
    # Carry dispatch identity on the wire, rather than relying on thread-local
    # context surviving a remote broker or its reader threads.
    if value.get("method") == "run_warm":
        from . import execution_journal
        execution_id = execution_journal.current_durable_execution_id()
        if execution_id is not None:
            value = {**value, "execution": {
                "id": execution_id,
                "root": os.fspath(execution_journal.current_durable_execution_root()
                                  or execution_journal.durable_execution_store_root())}}
    payload = json.dumps(value, separators=(",", ":")).encode("utf-8")
    if len(payload) > _MAX_FRAME_BYTES:
        raise ValueError("broker frame exceeds configured limit")
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("codex broker request-write deadline expired")
        connection.settimeout(remaining)
    _broker_write_payload(connection, _FRAME_HEADER.pack(len(payload)) + payload, deadline)


def _broker_send_reply(connection, value, execution, response_deadline=None):
    """A frozen reader cannot retain a completed call's handler indefinitely."""
    timeout = config.codex_daemon_admission_settings()["request_read_timeout_s"]
    if response_deadline is not None:
        timeout = min(timeout, max(0.0, response_deadline - time.monotonic()))
    try:
        connection.settimeout(timeout)
        _send_frame(connection, value)
    except (OSError, ConnectionError) as exc:
        if execution.get("id"):
            _record_admitted_broker_worker_evidence(
                execution["id"], root=execution.get("root"),
                transport_error=f"codex broker answer delivery failed: {type(exc).__name__}: {exc}")


class _CodexDaemonBroker:
    """Bound-method facade preserving the codex_daemon module API while sharing one host owner."""

    _endpoint_failed = None
    _idle_exit_reserved = False
    _socket_identity = None

    # Class-level defaults so the exit state reads safe however the object was
    # constructed (a test may build a broker with __new__ and never run __init__);
    # __init__ and _reset_in_forked_child replace them with per-instance state.
    _serve_thread = None
    _broker_exited = False

    def __init__(self, local_daemon, owner_marker=None):
        self._local = local_daemon
        self._owner_marker = dict(owner_marker or {})
        self._role_lock = threading.Lock()
        self._owner_pid = None
        self._lock_context = None
        self._listener = None
        self._serve_thread = None
        self._broker_exited = False   # one-way latch set by broker_shutdown (the interpreter-exit path)
        self._stopping = threading.Event()
        self._handler_slot_capacity = (config.codex_daemon_pool_settings()["size"]
                                       + config.codex_daemon_admission_settings()["max_waiters"])
        self._handler_slots = threading.BoundedSemaphore(self._handler_slot_capacity)
        self._pending_update = None
        self._pending_update_targets_logged = set()
        self._socket_identity = None
        self._endpoint_failed = threading.Event()
        self._idle_exit_reserved = False
        self._owner_startup = None
        if hasattr(os, "register_at_fork"):
            os.register_at_fork(after_in_child=self._reset_in_forked_child)

    def _reset_in_forked_child(self):
        """Discard inherited owner descriptors; only the process that acquired the lock may act as owner."""
        if self._listener is not None:
            self._listener.close()
        if self._lock_context is not None:
            self._lock_context.__exit__(None, None, None)
        self._role_lock = threading.Lock()
        self._owner_pid = None
        self._lock_context = None
        self._listener = None
        self._serve_thread = None
        self._broker_exited = False
        self._stopping = threading.Event()
        self._handler_slot_capacity = (config.codex_daemon_pool_settings()["size"]
                                       + config.codex_daemon_admission_settings()["max_waiters"])
        self._handler_slots = threading.BoundedSemaphore(self._handler_slot_capacity)
        self._pending_update = None
        self._pending_update_targets_logged = set()
        self._socket_identity = None
        self._endpoint_failed = threading.Event()
        self._idle_exit_reserved = False
        self._owner_startup = None

    def _become_owner_if_available(self):
        if self._broker_exited:
            # After the interpreter-exit shutdown, no serve thread or owner restarts.
            return False
        current_marker = _warm_owner_marker_env(CODEX_BROKER_OWNER_LANE)
        from .codex_broker_owner import launchd_codex_broker_owner_supported
        from .warm_stdio_daemon import WARM_OWNER_BOOT_ENV, WARM_OWNER_PID_ENV
        dedicated_owner_required = launchd_codex_broker_owner_supported()
        marker_matches_process = (
            WARM_OWNER_BOOT_ENV in self._owner_marker
            and WARM_OWNER_PID_ENV in self._owner_marker
            and self._owner_marker == current_marker
        )
        if dedicated_owner_required and not marker_matches_process:
            return False
        pid = os.getpid()
        with self._role_lock:
            if self._stopping.is_set():
                return False
            if self._owner_pid == pid and self._listener is not None:
                return True
            lock_context = config.single_instance_lock(_LOCK_NAME)
            try:
                acquired = lock_context.__enter__()
            except Exception:
                return False
            if not acquired:
                lock_context.__exit__(None, None, None)
                return False
            listener = None
            path = _socket_path()
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                listener.bind(str(path))
                listener.listen()
                listener.settimeout(0.5)
            except Exception as exc:
                if listener is not None:
                    listener.close()
                lock_context.__exit__(None, None, None)
                config.warn_once("[spendguard] codex daemon broker: owner socket unavailable (%s); refusing local fallback"
                                 % str(exc)[:160])
                return False
            self._owner_pid = pid
            self._lock_context = lock_context
            self._listener = listener
            self._socket_identity = _broker_socket_identity(path)
            self._stopping.clear()
            self._serve_thread = threading.Thread(target=self._serve_connections,
                                                  name="spendguard-codex-daemon-broker", daemon=True)
            self._serve_thread.start()
            self._local.pool_start_warming()
            threading.Thread(target=self._broker_watch_endpoint, daemon=True).start()
            return True

    def _serve_connections(self):
        listener = self._listener
        while not self._stopping.is_set() and listener is self._listener:
            try:
                connection, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            admitted_handler, owner_stopping, resource_draining = self._broker_reserve_handler(listener, connection)
            if not admitted_handler:
                with contextlib.closing(connection):
                    try:
                        connection.setblocking(False)
                        _send_frame(connection, {"version": _PROTOCOL_VERSION,
                                                "admission_retryable": True,
                                                "result": {"reason": "dispatch_saturated",
                                                           "error": ("codex broker owner restarting"
                                                                     if owner_stopping else
                                                                     "codex broker draining resource pressure"
                                                                     if resource_draining else
                                                                     "codex broker waiter limit reached")}})
                    except (OSError, ValueError):
                        pass
                if owner_stopping:
                    break
                continue

    def _broker_reserve_handler(self, listener, connection):
        with self._role_lock:
            owner_stopping = self._stopping.is_set() or listener is not self._listener
            resource_draining = (not owner_stopping and self._local.pool_restart_requested() is True)
            admitted = (not owner_stopping and not resource_draining
                        and self._handler_slots.acquire(blocking=False))
            if admitted:
                try:
                    threading.Thread(target=self._serve_one, args=(connection,), daemon=True).start()
                except BaseException:
                    connection.close()
                    self._handler_slots.release()
                    raise
        return admitted, owner_stopping, resource_draining

    def _broker_endpoint_answers(self):
        if (_broker_socket_identity(_socket_path()) != self._socket_identity
                or self._serve_thread is None or not self._serve_thread.is_alive()):
            return False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(_MISSING_SOCKET_CACHE_TTL_S)
                probe.connect(str(_socket_path()))
                response = _negotiate_broker_admission(probe)
                return response.get("version") == _PROTOCOL_VERSION
        except (OSError, ValueError):
            return False

    def _broker_repair_endpoint(self):
        """Keep handlers alive; replace only the listener whose identity we still own."""
        with self._role_lock:
            if self._stopping.is_set():
                return True
            path = _socket_path()
            identity = _broker_socket_identity(path)
            if identity is not None and identity != self._socket_identity:
                return False
            listener, previous = None, self._listener
            try:
                if identity is not None:
                    path.unlink()
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                listener.bind(str(path))
                listener.listen()
                listener.settimeout(_MISSING_SOCKET_CACHE_TTL_S)
                self._listener = listener
                self._socket_identity = _broker_socket_identity(path)
                self._serve_thread = threading.Thread(target=self._serve_connections, daemon=True)
                self._serve_thread.start()
                return True
            except BaseException:
                if listener is not None:
                    listener.close()
                raise
            finally:
                previous.close()

    def _broker_watch_endpoint(self):
        try:
            self._broker_watch_serving_endpoint()
        except BaseException as exc:
            config.warn_once(f"[spendguard] codex broker endpoint watch failed; draining owner: {exc}")
        finally:
            # Even an unexpected watch/repair failure must reach the owner loop.
            if not self._stopping.is_set():
                self._endpoint_failed.set()

    def _broker_watch_serving_endpoint(self):
        interval = min(_MISSING_SOCKET_CACHE_TTL_S, config.codex_daemon_pool_settings()["health_interval_s"])
        while not self._stopping.wait(interval):
            if not self._broker_endpoint_answers() and not self._broker_repair_endpoint():
                return

    def _serve_one(self, connection):
        from . import execution_journal
        execution = {}
        with contextlib.closing(connection):
            try:
                read_timeout = config.codex_daemon_admission_settings()["request_read_timeout_s"]
                request = _receive_broker_admission_request(connection, read_timeout)
                method = request.get("method")
                if request.get("version") != _PROTOCOL_VERSION or method not in (
                        "run_warm", "read_rate_limits", "pool_lifecycle_status"):
                    _send_frame(connection, {"version": _PROTOCOL_VERSION, "protocol_error": True})
                    return
                kwargs = request.get("kwargs")
                if not isinstance(kwargs, dict):
                    raise ValueError("broker kwargs are not an object")
                connection.settimeout(None)
                execution = request.get("execution") or {}
                if request.get("task_deadlines") is not None:
                    kwargs["task_deadlines"] = TaskDeadlines(request["task_deadlines"])
                ledger_lifetime_s = _broker_response_timeout(kwargs, self._local)
                execution = {**execution, "two_phase_admission": request.get("two_phase_admission")}
                result = _run_broker_request_with_socket_owner(
                    connection, self._local, method, kwargs, execution, ledger_lifetime_s)
                if result is _DETACHED_BROKER_WORKER:
                    return
                if method == "pool_lifecycle_status":
                    result = self._broker_status_with_pending_update(result)
                task_deadlines = kwargs.get("task_deadlines")
                response_deadline = task_deadlines.execution_deadline if task_deadlines is not None else None
                _broker_send_reply(connection, {"version": _PROTOCOL_VERSION, "result": result},
                                   execution, response_deadline)
            except execution_journal.DurableExecutionPersistenceError as exc:
                _broker_send_reply(connection, {"version": _PROTOCOL_VERSION, "persistence_error": str(exc)}, {})
            except ValueError as exc:
                _broker_send_reply(connection, {"version": _PROTOCOL_VERSION,
                    "result": {"error": f"codex broker invalid request refused: {exc}"}}, execution)
            except Exception as exc:
                config.warn_once("[spendguard] codex daemon broker: request failed (%s); refusing request"
                                 % str(exc)[:160])
                try:
                    _broker_send_reply(connection, {"version": _PROTOCOL_VERSION,
                        "result": {"error": f"codex broker request refused: {exc}"}}, execution)
                except Exception:
                    pass
            finally:
                self._handler_slots.release()

    # One attach budget spans the initial probe, supervised startup, and reattach.
    # The caller reserves the remaining attempts for the post-startup phase. Missing
    # socket paths cannot succeed without a startup transition, so do not spin on ENOENT.
    # Other transport failures back off until the attempt cap or deadline is reached.
    def _broker_prepare_exchange(self, kwargs, method, task_deadlines, deadline):
        task_clock = None
        task_key = None
        if method == "run_warm" and task_deadlines is None:
            task_key = object()
            admission_bound = (max(0.0, kwargs["admission_deadline"] - time.monotonic())
                               if kwargs.get("admission_deadline") is not None else
                               kwargs.get("admission_timeout") or _ATTACH_TIMEOUT_S)
            task_clock = FanAdmissionClock([task_key], admission_bound=admission_bound,
                                           execution_bound=kwargs.get("timeout") or self._local.CALL_TIMEOUT_S,
                                           monotonic=time.monotonic)
            task_deadlines = task_clock.task_deadlines(task_key)
        deadline = task_deadlines.admission_deadline if deadline is None and task_deadlines is not None else deadline
        if deadline is None:
            lifecycle_key = object()
            lifecycle_clock = FanAdmissionClock([lifecycle_key], admission_bound=_ATTACH_TIMEOUT_S,
                                               execution_bound=_ATTACH_TIMEOUT_S, monotonic=time.monotonic)
            deadline = lifecycle_clock.task_deadlines(lifecycle_key).admission_deadline
        return task_clock, task_key, task_deadlines, deadline

    def _call_owner(self, kwargs, method="run_warm", attempt_cap=None, deadline=None, admission_callback=None,
                    task_deadlines=None):
        task_clock, task_key, task_deadlines, deadline = self._broker_prepare_exchange(
            kwargs, method, task_deadlines, deadline)
        if task_deadlines is not None:
            kwargs = {**kwargs, "admission_deadline": task_deadlines.admission_deadline}
        attempt_cap = _CONNECT_ATTEMPT_CAP if attempt_cap is None else attempt_cap
        for attempt in range(attempt_cap):
            if time.monotonic() >= deadline:
                return None
            connection = None
            committed = False
            try:
                connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                admission_limit = kwargs.get("admission_deadline")
                connect_deadline = min(deadline, admission_limit) if admission_limit is not None else deadline
                connection.settimeout(min(config.LEDGER_REQUEST_DISCONNECT_POLL_S,
                                          max(0.0, connect_deadline - time.monotonic())))
                _connect_broker_with_missing_cache(connection, _socket_path())
                connection.settimeout(max(0.0, connect_deadline - time.monotonic()))
                with contextlib.closing(connection):
                    send_kwargs = dict(kwargs)
                    admission_deadline = send_kwargs.pop("admission_deadline", None)
                    two_phase = False
                    if admission_deadline is not None or send_kwargs.get("admission_timeout") is not None:
                        connection.settimeout(max(0.0, admission_deadline - time.monotonic()))
                        handshake = _negotiate_broker_admission(
                            connection, connect_deadline)
                        if isinstance(handshake.get("result"), dict):
                            return _broker_handshake_refusal(handshake)
                        if handshake.get("version") != _PROTOCOL_VERSION:
                            return {"error": "codex broker protocol incompatible; request refused"}
                        two_phase = handshake.get("two_phase_admission") is True
                        if admission_deadline is not None and admission_deadline - time.monotonic() <= 0:
                            return {"reason": "dispatch_saturated", "error": "codex admission deadline expired"}
                        if two_phase:
                            send_kwargs["admission_deadline"] = admission_deadline
                            send_kwargs.pop("admission_timeout", None)
                        else:
                            send_kwargs.pop("admission_timeout", None)
                            if handshake.get("admission_supported") is not True:
                                connection.close()
                                connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                                connection.settimeout(max(0.0, connect_deadline - time.monotonic()))
                                _connect_broker_with_missing_cache(connection, _socket_path())
                    request = {"version": _PROTOCOL_VERSION, "method": method, "kwargs": send_kwargs}
                    if two_phase:
                        request["two_phase_admission"] = True
                        if task_deadlines is not None:
                            request["task_deadlines"] = task_deadlines.admission_deadline
                    write_deadline = connect_deadline
                    try:
                        if admission_deadline is not None:
                            remaining = admission_deadline - time.monotonic()
                            if remaining <= 0:
                                return {"reason": "dispatch_saturated", "error": "codex admission deadline expired"}
                            connection.settimeout(remaining)
                        if not two_phase and admission_deadline is not None:
                            if admission_callback is not None and admission_callback() is False:
                                return {"reason": "dispatch_saturated", "error": "codex admission refused"}
                            if task_clock is not None and not task_clock.record_fan_admission(task_key):
                                return {"reason": "dispatch_saturated", "error": "codex admission refused"}
                            committed = True
                            _BROKER_ATTACH_LIVE_CHECK.set(None)
                            if time.monotonic() >= admission_deadline:
                                return {"reason": CODEX_BROKER_POST_ADMISSION_FAILURE_REASON,
                                        "error": "codex broker admission expired after commit"}
                            write_deadline = (task_deadlines.execution_deadline
                                              if task_deadlines is not None else admission_deadline)
                            if write_deadline is None or write_deadline <= time.monotonic():
                                return {"reason": CODEX_BROKER_POST_ADMISSION_FAILURE_REASON,
                                        "error": "codex broker execution deadline expired after admission"}
                            connection.settimeout(write_deadline - time.monotonic())
                        if admission_deadline is None:
                            connection.settimeout(_broker_response_timeout(kwargs, self._local))
                        _send_frame(connection, request, write_deadline)
                        if not two_phase:
                            connection.settimeout(_broker_response_timeout(kwargs, self._local))
                        response = _receive_frame(connection, admission_deadline if two_phase else
                                                  task_deadlines.execution_deadline if task_deadlines is not None else deadline)
                        if response.get("admission_reserved"):
                            if admission_deadline is not None and time.monotonic() >= admission_deadline:
                                return {"reason": "dispatch_saturated", "error": "codex admission deadline expired"}
                            admitted = admission_callback is None or admission_callback() is not False
                            if admitted and task_clock is not None:
                                if not task_clock.record_fan_admission(task_key):
                                    return {"reason": CODEX_BROKER_POST_ADMISSION_FAILURE_REASON,
                                            "error": "codex broker admission expired after commit"}
                            if admitted and task_deadlines is not None and task_deadlines.execution_deadline is None:
                                raise ValueError("admission callback did not publish task deadline")
                            committed = admitted
                            if committed:
                                _BROKER_ATTACH_LIVE_CHECK.set(None)
                            if admission_deadline is not None and time.monotonic() >= admission_deadline:
                                if committed:
                                    return {"reason": CODEX_BROKER_POST_ADMISSION_FAILURE_REASON,
                                            "error": "codex broker admission expired after commit"}
                                return {"reason": "dispatch_saturated", "error": "codex admission deadline expired"}
                            reply = {"version": _PROTOCOL_VERSION, "admission_go": admitted}
                            if admitted and task_deadlines is not None:
                                reply.update(admitted_at=task_deadlines.task_admitted_at,
                                             execution_deadline=task_deadlines.execution_deadline,
                                             estimate_s=task_deadlines.timing_outcome(task_deadlines.task_admitted_at)["estimate_s"],
                                             grace=task_deadlines.grace)
                            execution_deadline = task_deadlines.execution_deadline if admitted else admission_deadline
                            if execution_deadline is not None:
                                connection.settimeout(max(0.0, execution_deadline - time.monotonic()))
                            _send_frame(connection, reply, execution_deadline)
                            response = _receive_frame(connection, execution_deadline)
                        elif response.get("admitted"):
                            response = _receive_frame(connection, task_deadlines.execution_deadline
                                                      if task_deadlines is not None else None)
                    finally:
                        _close_broker_client_connection(connection)
                result = _broker_response_result(response)
                return _broker_committed_execution_outcome(result, committed)
            except ValueError as exc:
                _close_broker_client_connection(connection)
                return _broker_invalid_response_outcome(committed, exc)
            except ImportError as exc:
                _close_broker_client_connection(connection)
                return _BrokerAttachImportFailure(exc)
            except (OSError, TimeoutError) as exc:
                _close_broker_client_connection(connection)
                if committed:
                    return _recover_admitted_broker_worker(
                        task_deadlines, f"codex broker transport failed after admission: {exc}")
                if getattr(exc, "errno", None) in (errno.EMFILE, errno.ENFILE):
                    return {"error": f"codex broker socket descriptor exhaustion refused: {exc}"}
                if kwargs.get("admission_deadline") is not None and time.monotonic() >= kwargs["admission_deadline"]:
                    return {"reason": "dispatch_saturated", "error": "codex admission deadline expired"}
                remaining = deadline - time.monotonic()
                if isinstance(exc, _BrokerOwnerAbsent) or remaining <= 0 or attempt + 1 >= attempt_cap:
                    return None
                self._broker_pause_attach(min(_CONNECT_BACKOFF_INITIAL_S * _CONNECT_BACKOFF_MULTIPLIER ** attempt,
                                              remaining), deadline)
            except Exception as exc:
                _close_broker_client_connection(connection)
                from .execution_journal import DurableExecutionPersistenceError
                if isinstance(exc, DurableExecutionPersistenceError):
                    raise
                if committed:
                    return {"reason": CODEX_BROKER_POST_ADMISSION_FAILURE_REASON,
                            "error": f"codex broker failed after admission: {exc}"}
                return None
        return None

    def broker_run_warm(self, prompt, model=None, thread=None, reasoning=None, sandbox="read-only", cwd=None,
                        timeout=None, recycle_on_timeout=None, admission_timeout=None, admission_deadline=None,
                        admission_callback=None, task_deadlines=None):
        if task_deadlines is None:
            task_key = object()
            execution_budget = timeout or config.codex_daemon_admission_settings()["lease_max_s"]
            admission_bound = admission_timeout if admission_timeout is not None else execution_budget
            task_clock = FanAdmissionClock([task_key], admission_bound=admission_bound,
                                           execution_bound=execution_budget, monotonic=time.monotonic,
                                           admission_deadline=admission_deadline)
            task_deadlines = task_clock.task_deadlines(task_key)
            external_callback = admission_callback
            def admission_callback():
                if external_callback is not None and external_callback() is False:
                    return False
                return task_clock.record_fan_admission(task_key)
        if task_deadlines is not None:
            admission_deadline = task_deadlines.admission_deadline
        elif admission_deadline is None and admission_timeout is not None:
            admission_deadline = _broker_budget_deadline(admission_timeout)
        if admission_deadline is not None and admission_deadline - time.monotonic() <= 0:
            return {"reason": "dispatch_saturated", "error": "codex admission deadline expired"}
        if os.environ.get(config.CODEX_LEASE_ACTIVE_ENV):
            config.warn_once("[spendguard] nested-codex-lease -> cold-exec divert")
            if admission_deadline is not None and admission_deadline - time.monotonic() <= 0:
                return {"reason": "dispatch_saturated", "error": "codex admission deadline expired"}
            admission_token = None
            if admission_callback is not None:
                admission_token = _execution_accessors.bulk_fan_admission_context.set(
                    (admission_deadline, admission_callback, task_deadlines) if task_deadlines is not None
                    else (admission_deadline, admission_callback))
            try:
                return _execution_accessors.resolve_run_cold_prompt(
                    prompt, model=model, thread=thread, reasoning=reasoning, sandbox=sandbox, cwd=cwd,
                    timeout=timeout, recycle_on_timeout=recycle_on_timeout)
            finally:
                if admission_token is not None:
                    _execution_accessors.bulk_fan_admission_context.reset(admission_token)
        kwargs = {"prompt": prompt, "model": model, "thread": thread, "reasoning": reasoning,
                  "sandbox": sandbox, "cwd": os.fspath(cwd) if cwd is not None else None, "timeout": timeout,
                  "recycle_on_timeout": recycle_on_timeout}
        if admission_timeout is not None:
            kwargs["admission_timeout"] = admission_timeout
        if admission_deadline is not None:
            kwargs["admission_deadline"] = admission_deadline
        if self._become_owner_if_available():
            if admission_deadline is not None:
                kwargs["admission_callback"] = admission_callback
            if task_deadlines is not None:
                kwargs["task_deadlines"] = task_deadlines
            with self._role_lock:
                if (self._stopping.is_set() or self._local.pool_restart_requested() is True
                        or not self._handler_slots.acquire(blocking=False)):
                    return {"reason": "dispatch_saturated", "error": "codex broker admission closed"}
            try:
                return self._local.run_warm(**kwargs)
            finally:
                self._handler_slots.release()
        if admission_deadline is not None:
            return self._attach_or_start_broker(kwargs, admission_callback=admission_callback,
                                                task_deadlines=task_deadlines)
        return self._attach_or_start_broker(kwargs)

    def _broker_owner_lock_available(self):
        """Probe the owner lock without waiting; inability to inspect fails closed."""
        try:
            with config.single_instance_lock(_LOCK_NAME) as available:
                return bool(available)
        except Exception:
            return False

    def _broker_require_attach_live(self):
        from spendguard.store.spend_search.ledger_read_accessors import resolve_current_ledger_request_scope

        if self._stopping.is_set():
            raise InterruptedError("codex broker caller stopped")
        request_reads = resolve_current_ledger_request_scope()
        if request_reads is not None:
            request_reads.require_ledger_request_live()

    def _broker_pause_attach(self, pause, deadline):
        remaining = min(pause, deadline - time.monotonic())
        while remaining > 0:
            self._broker_require_attach_live()
            started = time.monotonic()
            self._stopping.wait(min(config.LEDGER_REQUEST_DISCONNECT_POLL_S, remaining))
            remaining = min(remaining - (time.monotonic() - started), deadline - time.monotonic())
        self._broker_require_attach_live()

    def _broker_start_unowned_helper(self, deadline):
        self._broker_require_attach_live()
        if not self._broker_owner_lock_available():
            return None
        finished, state = self._broker_begin_owner_startup(deadline)
        if not finished.is_set() and time.monotonic() < deadline:
            self._broker_require_attach_live()
            finished.wait(min(config.LEDGER_REQUEST_DISCONNECT_POLL_S,
                              max(0.0, deadline - time.monotonic())))
        self._broker_require_attach_live()
        if finished.is_set():
            with self._role_lock:
                if self._owner_startup == (finished, state):
                    self._owner_startup = None
        return state.get("failure")

    def _broker_begin_owner_startup(self, deadline):
        """Coalesce local starters; launchd remains the host-wide singleton authority."""
        with self._role_lock:
            if self._owner_startup is None:
                finished, state = threading.Event(), {}
                self._owner_startup = finished, state
                threading.Thread(target=self._broker_launch_declared_owner,
                                 args=(deadline, finished, state), daemon=True).start()
            return self._owner_startup

    def _broker_launch_declared_owner(self, deadline, finished, state):
        from .codex_broker_owner import CodexBrokerOwnerNotInstalled, ensure_codex_broker_owner_running
        try:
            ensure_codex_broker_owner_running(deadline=deadline)
        except CodexBrokerOwnerNotInstalled as exc:
            state["failure"] = {"error": str(exc)}
        finally:
            finished.set()

    def _broker_attempt_attach(self, kwargs, method, deadline, callback_args):
        self._broker_require_attach_live()
        token = _BROKER_ATTACH_LIVE_CHECK.set(self._broker_require_attach_live)
        try:
            return self._broker_exchange_after_owner_change(kwargs, method, deadline, callback_args)
        finally:
            _BROKER_ATTACH_LIVE_CHECK.reset(token)

    def _broker_exchange_after_owner_change(self, kwargs, method, deadline, callback_args):
        # On platforms without a supervisor, any waiting caller can inherit the
        # real owner lock after its predecessor exits. Preserve this call's clock.
        result = self._call_owner(kwargs, method=method, attempt_cap=1, deadline=deadline, **callback_args)
        if result is not None:
            return result
        self._broker_require_attach_live()
        if not self._become_owner_if_available():
            return None
        local_methods = {"run_warm": self.broker_run_warm,
                         "read_rate_limits": self.broker_read_rate_limits,
                         "pool_lifecycle_status": self.broker_pool_lifecycle_status}
        return local_methods[method](**kwargs, **callback_args)

    def _attach_or_start_broker(self, kwargs, *, method="run_warm", admission_callback=None, task_deadlines=None):
        deadline = (task_deadlines.admission_deadline if task_deadlines is not None
                    else _broker_budget_deadline(_ATTACH_TIMEOUT_S))
        started = time.monotonic()
        backoff = _CONNECT_BACKOFF_INITIAL_S
        callback_args = {"admission_callback": admission_callback} if admission_callback is not None else {}
        if task_deadlines is not None:
            callback_args["task_deadlines"] = task_deadlines
        try:
            while time.monotonic() < deadline:
                result = self._broker_attempt_attach(kwargs, method, deadline, callback_args)
                if isinstance(result, _BrokerAttachImportFailure):
                    return _stale_consumer_attach_error(result.error)
                if result is not None:
                    if result.get("reason") == "dispatch_saturated" and time.monotonic() >= deadline:
                        break
                    return result
                failure = self._broker_start_unowned_helper(deadline)
                if failure is not None:
                    return failure
                self._broker_pause_attach(min(deadline - time.monotonic(), backoff * random.uniform(
                    _BROKER_BACKOFF_JITTER_FLOOR, _BROKER_BACKOFF_JITTER_CEILING)), deadline)
                backoff = min(_MISSING_SOCKET_CACHE_TTL_S, backoff * _CONNECT_BACKOFF_MULTIPLIER)
        except InterruptedError as exc:
            return {"error": str(exc)}
        waited = time.monotonic() - started
        return {"reason": "dispatch_saturated", "waited_s": waited,
                "error": (f"codex broker attach timed out after waiting {waited:.3f}s for admission; "
                          "helper did not answer; inspect `spendguard fleet consumers --json`, then run "
                          "`spendguard fleet restart --consumer <id> --apply` for its verified PID/start identity")}

    def broker_read_rate_limits(self, timeout=None):
        kwargs = {"timeout": timeout}
        if self._become_owner_if_available():
            return self._local.read_rate_limits(**kwargs)
        result = self._attach_or_start_broker(kwargs, method="read_rate_limits")
        if "error" in result and "rate_limits" not in result:
            result["rate_limits"] = None
        return result

    def broker_pool_lifecycle_status(self):
        """Read the current owner's bounded worker lifecycle evidence."""
        if self._owner_pid == os.getpid():
            return self._broker_status_with_pending_update(self._local.pool_lifecycle_status())
        result = self._call_owner({}, method="pool_lifecycle_status")
        return result if isinstance(result, dict) else {"error": "codex warm-pool broker unavailable"}

    def _broker_status_with_pending_update(self, status):
        with self._role_lock:
            update = dict(self._pending_update) if self._pending_update is not None else None
        if update is not None:
            update["age_s"] = max(0.0, time.time() - update["since"])
        return {**status, "pending_update": update}

    def _record_broker_source_decision(self, decision):
        with self._role_lock:
            if not decision["should_respawn"]:
                self._pending_update = None
                return
            target = (decision.get("target_label"), decision.get("target_identity"))
            if self._pending_update is None or self._pending_update["target"] != target:
                self._pending_update = {"target": target, "running_identity": decision.get("running_identity"),
                                        "target_label": target[0], "target_identity": target[1],
                                        "since": time.time()}
            if target not in self._pending_update_targets_logged:
                self._pending_update_targets_logged.add(target)
                config.warn_once("[spendguard] codex broker source update pending: running %s, %s is %s"
                                 % (decision.get("running_identity"), target[0], target[1]))

    def _prepare_broker_idle_exit(self):
        """Close admission under the accept lock only when handlers and pool leases are absent."""
        with self._role_lock:
            acquired = 0
            closed = False
            try:
                for _ in range(self._handler_slot_capacity):
                    if not self._handler_slots.acquire(blocking=False):
                        break
                    acquired += 1
                if acquired == self._handler_slot_capacity and not self._local.pool_has_active_leases():
                    self._stopping.set()
                    self._idle_exit_reserved = True
                    closed = True
                    return True
                return False
            finally:
                if not closed:
                    for _ in range(acquired):
                        self._handler_slots.release()

    def broker_ensure_running(self):
        if self._broker_exited:
            # After the interpreter-exit shutdown, a late caller gets "not running"
            # instead of a restarted owner nobody will stop.
            return False
        if self._become_owner_if_available():
            return self._local.ensure_running()
        if self.broker_running():
            return True
        if not self._broker_owner_lock_available():
            config.warn_once("[spendguard] codex broker busy or attach timed out")
            return False
        from .codex_broker_owner import CodexBrokerOwnerNotInstalled, ensure_codex_broker_owner_running
        try:
            ensure_codex_broker_owner_running(deadline=time.monotonic() + _OWNER_START_TIMEOUT_S)
        except CodexBrokerOwnerNotInstalled as exc:
            config.warn_once(str(exc))
            return False
        if self.broker_running():
            return True
        config.warn_once("[spendguard] codex broker unavailable; uncounted local startup refused")
        return False

    def broker_owner_serve_forever(self):
        """Build and serve only when this facade carries this process's exact owner identity."""
        if not self._become_owner_if_available():
            return False
        try:
            self._local.pool_log_capacity_limit()
        except Exception as exc:
            config.warn_once(f"[spendguard] codex pool capacity line could not be produced: {exc}")
        from spendguard.platform import platform_accessors as _platform_accessors
        while not self._stopping.wait(min(_MISSING_SOCKET_CACHE_TTL_S,
                                         config.codex_daemon_pool_settings()["health_interval_s"])):
            if self._broker_needs_idle_restart():
                if self._prepare_broker_idle_exit():
                    config.warn_once("[spendguard] codex broker owner exiting for resource-exhaustion self-heal")
                    self.broker_shutdown()
                    return False
            try:
                _platform_accessors.resolve_exit_if_stale(
                    config.warn_once, can_exit=self._prepare_broker_idle_exit,
                    on_decision=self._record_broker_source_decision)
            except SystemExit:
                self.broker_shutdown()
                raise
        return True

    def _broker_needs_idle_restart(self):
        return (self._endpoint_failed is not None and self._endpoint_failed.is_set()
                or self._local.pool_restart_requested())

    def broker_running(self):
        if self._owner_pid == os.getpid():
            return self._local.running()
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(_ATTACH_TIMEOUT_S)
            connection.connect(str(_socket_path()))
            return True
        except Exception:
            return False
        finally:
            connection.close()

    def broker_shutdown(self, deadline=None):
        with self._role_lock:
            if self._broker_exited:
                return
            self._broker_exited = True
            owned = self._owner_pid == os.getpid()
            self._stopping.set()
            listener, self._listener = self._listener, None
            serve_thread, self._serve_thread = self._serve_thread, None
            lock_context, self._lock_context = self._lock_context, None
            self._owner_pid = None
            identity = self._socket_identity
        # A response is delivered before the handler releases its admission slot.
        # No teardown deadline starts until existing calls have drained.
        self._broker_drain_handlers(owned)
        if deadline is None:
            deadline = time.monotonic() + config.read_declared_package_exit_grace_s()
        try:
            self._broker_stop_transport(listener, serve_thread, identity, deadline)
            self._local.shutdown(deadline=deadline)
        finally:
            if lock_context is not None:
                lock_context.__exit__(None, None, None)

    def _broker_drain_handlers(self, owned):
        if owned and not self._idle_exit_reserved:
            for _ in range(self._handler_slot_capacity):
                self._handler_slots.acquire()

    def _broker_stop_transport(self, listener, serve_thread, identity, deadline):
        if listener is not None:
            _wake_broker_accept_waiter()
        from spendguard.store.configuration import join_package_exit_thread
        join_package_exit_thread(serve_thread, deadline)
        if listener is not None:
            listener.close()
        if identity is not None and _broker_socket_identity(_socket_path()) == identity:
            _socket_path().unlink(missing_ok=True)
