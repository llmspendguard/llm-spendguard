"""Recoverable dispatch evidence and an exactly-once terminal journal.

Raw evidence lives in durable files, independently of any result envelope. A
detached observer closes executions whose owning process disappears.
"""

import contextlib
import contextvars
import datetime
import fcntl
import functools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

from spendguard.store.configuration import sync_published_directory

from .process_group_reaper import owned_process_group_alive, run_owned_lane_subprocess


def capture_execution_codex_thread(thread_id, execution_id):
    """Attach transport session identity to its durable delegate execution."""
    from . import token_operations_accessors
    token_operations_accessors.resolve_record_delegate_codex_thread(thread_id, execution_id)


def hold_execution_codex_session(thread_id, worker_pid):
    """Serialize transport session retention with terminal journal reclamation."""
    from . import token_operations_accessors
    token_operations_accessors.resolve_register_codex_session_lease(thread_id, worker_pid)


def settle_execution_codex_session(thread_id, worker_pid, *, release=False):
    """Persist transport completion while retaining an idle warm session."""
    from . import token_operations_accessors
    token_operations_accessors.resolve_settle_codex_session_lease(thread_id, worker_pid, release=release)


def reap_execution_codex_sessions(**dependencies):
    """Run scheduled session and worktree reclamation.

    Worktree TTL is a floor; this reap path's cadence determines its ceiling.
    """
    from .delegate_worktrees import reclaim_expired_delegate_worktrees
    try:
        reclaim_expired_delegate_worktrees(**configured_delegate_worktree_reclaim_dependencies())
    except Exception as error:
        from ... import config
        config.warn_once(f"[spendguard] delegate worktree sweep failed: {error}")
    from . import token_operations_accessors
    return token_operations_accessors.resolve_reap_terminal_codex_sessions(**dependencies)


def configured_delegate_worktree_reclaim_dependencies():
    from ... import config
    from .delegate_worktrees import DELEGATE_WORKTREE_DEFAULT_ORPHAN_GRACE_S, DELEGATE_WORKTREE_DIRECTORY
    return {
        "journal_root_resolver": durable_execution_store_root,
        "metadata_updater": config.update_json,
        "worktree_root": config._cfg_get("delegate", "worktree_root", None)
        or config.HOME / DELEGATE_WORKTREE_DIRECTORY,
        "orphan_grace_s": float(config._cfg_get(
            "delegate", "worktree_orphan_grace_s", DELEGATE_WORKTREE_DEFAULT_ORPHAN_GRACE_S)
            or DELEGATE_WORKTREE_DEFAULT_ORPHAN_GRACE_S),
    }


def parse_execution_codex_thread(stdout):
    """Read the documented thread.started identity from complete transport evidence."""
    from spendguard.platform import iter_jsonl_records

    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8")
    thread_id = None
    for line in iter_jsonl_records(stdout or ""):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "thread.started":
            thread_id = event.get("thread_id") or thread_id
    return thread_id

EXECUTION_STORE_DIRECTORY = "delegate-executions"
EXECUTION_WATCH_INTERVAL_DEFAULT_S = 0.1
EXECUTION_STATE_FILENAME = "state.json"
EXECUTION_EVENTS_FILENAME = "events.jsonl"
EXECUTION_LOCK_FILENAME = "execution.lock"
EXECUTION_WORKER_HANDOFF_LOCK_FILENAME = "worker-handoff.lock"
EXECUTION_WORKER_HANDOFF_PENDING_KEY = "worker_handoff_pending"
EXECUTION_PAYLOAD_FILENAMES = {"result": "result.txt", "stdout": "stdout.txt", "stderr": "stderr.txt",
                               "envelope": "envelope.json"}
EXECUTION_CANCELLING_STATE = "cancelling"
EXECUTION_DEAD_CLAIM_REASON = "cancellation-claimant-dead"
EXECUTION_TERMINAL_STATES = ("success", "failure", "killed", "lost")
EXECUTION_OBSERVER_READY_FILENAME = "observer.ready"
EXECUTION_OBSERVER_STDERR_FILENAME = "observer.stderr"
EXECUTION_OBSERVER_START_BOUND_DEFAULT_S = 10
EXECUTION_PARTIAL_EVENT_ARCHIVE_SUFFIX = ".interrupted"
_durable_dispatch_context = contextvars.ContextVar("spendguard_durable_dispatch", default=None)
_durable_dispatch_root_context = contextvars.ContextVar("spendguard_durable_dispatch_root", default=None)
EXECUTION_INFERENTIAL_AUTHORITY = "inferential"
EXECUTION_CAPTURED_AUTHORITY = "captured_result_or_exit"
EXECUTION_EVENT_LOCK_SUFFIX = ".lock"


class DurableExecutionPersistenceError(RuntimeError):
    """Evidence could not be safely persisted; never reinterpret as provider failure."""


def _protect_durable_execution_io(operation):
    @functools.wraps(operation)
    def guarded_execution_io(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except OSError as error:
            raise DurableExecutionPersistenceError(f"{operation.__name__}: evidence persistence failed: {error}") from error
    return guarded_execution_io


def _read_durable_execution_event_lines(stream, path):
    from spendguard.platform import iter_jsonl_records

    stream.seek(0)
    raw = stream.read()
    rows = []
    lines = list(iter_jsonl_records(raw))
    for index, line in enumerate(lines):
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            if index != len(lines) - 1:
                raise
            # Preserve the entire interrupted file before repairing the append boundary.
            archive = path.with_name(path.name + EXECUTION_PARTIAL_EVENT_ARCHIVE_SUFFIX + uuid.uuid4().hex)
            with archive.open("w", encoding="utf-8") as evidence:
                evidence.write(raw)
                evidence.flush()
                os.fsync(evidence.fileno())
            stream.seek(0)
            stream.truncate()
            stream.write("".join(json.dumps(row) + "\n" for row in rows))
    if raw and not raw.endswith("\n") and len(rows) == len(lines):
        stream.seek(0, os.SEEK_END)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    return rows


def durable_execution_store_root():
    from ... import config
    configured = os.getenv("SPENDGUARD_EXECUTION_STORE") or config._cfg_get("delegate", "execution_store", None)
    return Path(configured).expanduser() if configured else config.HOME / EXECUTION_STORE_DIRECTORY


def current_durable_execution_id():
    return _durable_dispatch_context.get()


def current_durable_execution_root():
    return _durable_dispatch_root_context.get()


@contextlib.contextmanager
def durable_execution_scope(execution_id, *, root=None):
    token = _durable_dispatch_context.set(execution_id)
    root_token = _durable_dispatch_root_context.set(root)
    try:
        yield execution_id
    finally:
        _durable_dispatch_context.reset(token)
        _durable_dispatch_root_context.reset(root_token)


def _durable_execution_directory(execution_id, root=None):
    if Path(execution_id).name != execution_id:
        raise ValueError("execution id must be a basename")
    selected_root = root if root is not None else current_durable_execution_root()
    return (Path(selected_root) if selected_root is not None else durable_execution_store_root()) / execution_id


@contextlib.contextmanager
def _locked_durable_execution(execution_id, root=None):
    directory = _durable_execution_directory(execution_id, root)
    # Initialization owns lock creation. A detached observer may poll while a
    # completed execution is being reclaimed; acquiring must never resurrect it.
    with (directory / EXECUTION_LOCK_FILENAME).open("r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory


def _write_durable_execution_state(directory, state):
    from ... import config
    state_path = directory / EXECUTION_STATE_FILENAME
    config.update_json(state_path, lambda previous: state, required=True,
                       reason="durable execution lifecycle")
    with state_path.open("rb") as stream:
        os.fsync(stream.fileno())
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextlib.contextmanager
def _locked_durable_execution_events(path):
    with path.with_name(path.name + EXECUTION_EVENT_LOCK_SUFFIX).open("a") as event_lock:
        fcntl.flock(event_lock, fcntl.LOCK_EX)
        with path.open("a+", encoding="utf-8") as stream:
            yield stream


def _replace_durable_execution_events(path, rows):
    replacement_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name, delete=False) as replacement:
            replacement_path = Path(replacement.name)
            replacement.write("".join(json.dumps(row) + "\n" for row in rows))
            replacement.flush()
            os.fsync(replacement.fileno())
        os.replace(replacement_path, path)
        sync_published_directory(path.parent)
    finally:
        if replacement_path is not None:
            replacement_path.unlink(missing_ok=True)


def _append_durable_execution_event(directory, state, phase):
    event = {**state.get("metadata", {}), "execution_id": state["execution_id"], "phase": phase, "event": phase,
             "pid": state["owner_pid"], "state": state["state"],
             "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
             "exit_code": state.get("exit_code"), "result_path": str(directory / EXECUTION_PAYLOAD_FILENAMES["result"]),
             "terminal_authority": state.get("terminal_authority"),
             "stdout_path": str(directory / EXECUTION_PAYLOAD_FILENAMES["stdout"]),
             "stderr_path": str(directory / EXECUTION_PAYLOAD_FILENAMES["stderr"])}
    paths = [directory / EXECUTION_EVENTS_FILENAME]
    if state.get("metadata", {}).get("ledger_path"):
        paths.append(Path(state["metadata"]["ledger_path"]))
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _locked_durable_execution_events(path) as stream:
            existing = _read_durable_execution_event_lines(stream, path)
            matching = [index for index, row in enumerate(existing)
                        if row.get("execution_id") == state["execution_id"] and
                        row.get("phase", row.get("event")) == phase]
            if matching:
                prior = existing[matching[0]]
                if not (phase == "end" and
                        prior.get("terminal_authority") != EXECUTION_CAPTURED_AUTHORITY and
                        state.get("terminal_authority") == EXECUTION_CAPTURED_AUTHORITY):
                    continue
                existing[matching[0]] = event
                _replace_durable_execution_events(path, existing)
                continue
            if not existing and path != directory / EXECUTION_EVENTS_FILENAME:
                stream.write(json.dumps({"event": "coverage_start", "ts": event["ts"]}) + "\n")
            stream.write(json.dumps(event) + "\n")
            stream.flush()
            os.fsync(stream.fileno())


@_protect_durable_execution_io
def begin_durable_execution(metadata=None):
    import psutil
    execution_id = uuid.uuid4().hex
    directory = _durable_execution_directory(execution_id)
    directory.mkdir(parents=True)
    (directory / EXECUTION_LOCK_FILENAME).touch(exist_ok=False)
    owner = psutil.Process((metadata or {}).get("owner_pid"))
    state = {"execution_id": execution_id, "state": "running", "owner_pid": owner.pid,
             "owner_birth": owner.create_time(), "owner_psutil_version": psutil.__version__,
             "metadata": metadata or {}, "exit_code": None}
    with _locked_durable_execution(execution_id):
        for filename in EXECUTION_PAYLOAD_FILENAMES.values():
            (directory / filename).touch()
        _write_durable_execution_state(directory, state)
    environment = os.environ.copy()
    source_root = str(Path(__file__).resolve().parents[3])
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, (source_root, environment.get("PYTHONPATH"))))
    interval = environment.get("SPENDGUARD_EXECUTION_WATCH_INTERVAL_S", str(EXECUTION_WATCH_INTERVAL_DEFAULT_S))
    # stderr remains on disk: observer persistence failures are never discarded.
    with (directory / EXECUTION_OBSERVER_STDERR_FILENAME).open("ab") as diagnostics:
        observer = subprocess.Popen([sys.executable, "-m", __name__, execution_id, str(directory.parent), interval],
                         env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=diagnostics, start_new_session=True, close_fds=True)
    start_bound = float(environment.get("SPENDGUARD_EXECUTION_OBSERVER_START_BOUND_S",
                                        EXECUTION_OBSERVER_START_BOUND_DEFAULT_S))
    deadline = time.monotonic() + start_bound
    while not (directory / EXECUTION_OBSERVER_READY_FILENAME).exists():
        if observer.poll() is not None or time.monotonic() >= deadline:
            raise DurableExecutionPersistenceError(f"execution {execution_id}: observer startup unconfirmed")
        time.sleep(float(interval))
    with _locked_durable_execution(execution_id):
        _append_durable_execution_event(directory, state, "start")
    return execution_id


def durable_execution_payload_paths(execution_id):
    directory = _durable_execution_directory(execution_id)
    return {key: directory / filename for key, filename in EXECUTION_PAYLOAD_FILENAMES.items()}


@_protect_durable_execution_io
def run_durable_delegate_subprocess(command, **kwargs):
    """Run with OS-level streaming into evidence files whenever dispatch scope is active."""
    execution_id = current_durable_execution_id()
    if execution_id is None:
        return run_owned_lane_subprocess(command, **kwargs)
    paths = durable_execution_payload_paths(execution_id)
    kwargs.pop("capture_output", None)
    kwargs.pop("stdout", None)
    kwargs.pop("stderr", None)
    check = kwargs.pop("check", False)
    timeout = kwargs.pop("timeout", None)
    durable_subprocess_input_was_supplied = "input" in kwargs
    child_input = kwargs.pop("input", None)
    if child_input is None and not durable_subprocess_input_was_supplied and "stdin" not in kwargs:
        kwargs["stdin"] = subprocess.DEVNULL
    expired = None
    output_offset = paths["stdout"].stat().st_size
    error_offset = paths["stderr"].stat().st_size
    with paths["stdout"].open("ab") as output, paths["stderr"].open("ab") as errors:
        try:
            completed = run_owned_lane_subprocess(
                command, stdout=output, stderr=errors, input=child_input, timeout=timeout,
                on_started=lambda pid: bind_durable_execution_child(execution_id, pid), **kwargs)
        except subprocess.TimeoutExpired as error:
            expired = error
            completed = subprocess.CompletedProcess(command, None)
        output.flush()
        errors.flush()
        os.fsync(output.fileno())
        os.fsync(errors.fileno())
    persist_durable_execution_payload(execution_id, exit_code=completed.returncode)
    with paths["stdout"].open("rb") as output:
        output.seek(output_offset)
        completed.stdout = output.read().decode("utf-8", errors="surrogateescape")
    with paths["stderr"].open("rb") as errors:
        errors.seek(error_offset)
        completed.stderr = errors.read().decode("utf-8", errors="surrogateescape")
    if expired is not None:
        raise expired
    if check:
        completed.check_returncode()
    return completed


@_protect_durable_execution_io
def persist_durable_execution_payload(execution_id, *, result=None, stdout=None, stderr=None, exit_code=None,
                                      envelope=None, root=None):
    with _locked_durable_execution(execution_id, root) as directory:
        state = json.loads((directory / EXECUTION_STATE_FILENAME).read_text())
        _persist_locked_execution_payload(directory, state, result=result, stdout=stdout, stderr=stderr,
                                          exit_code=exit_code, envelope=envelope)
        _write_durable_execution_state(directory, state)


def _persist_locked_execution_payload(directory, state, *, result=None, stdout=None, stderr=None,
                                      exit_code=None, envelope=None, result_establishes_capture=True):
    for key, payload in (("result", result), ("stdout", stdout), ("stderr", stderr), ("envelope", envelope)):
        if payload is not None:
            with (directory / EXECUTION_PAYLOAD_FILENAMES[key]).open("w", encoding="utf-8") as stream:
                stream.write(payload if isinstance(payload, str) else json.dumps(payload))
                stream.flush()
                os.fsync(stream.fileno())
    if exit_code is not None:
        state["exit_code"] = exit_code
    if result is not None and result_establishes_capture:
        state["captured_result"] = True


def append_durable_execution_evidence(execution_id, *, stdout=None, stderr=None, root=None):
    try:
        with _locked_durable_execution(execution_id, root) as directory:
            for key, payload in (("stdout", stdout), ("stderr", stderr)):
                if payload is not None:
                    with (directory / EXECUTION_PAYLOAD_FILENAMES[key]).open("ab") as stream:
                        stream.write(payload if isinstance(payload, bytes) else payload.encode("utf-8"))
                        stream.flush()
                        os.fsync(stream.fileno())
    except OSError as error:
        raise DurableExecutionPersistenceError(f"execution {execution_id} evidence persistence failed") from error


@_protect_durable_execution_io
def terminalize_durable_execution(execution_id, state, *, root=None, expected_process_identity=None,
                                  terminal_recovery_result=None, expected_state="running", terminal_reason=None, **payload):
    """The sole terminal-write seam, serialized across owner and detached observer."""
    if state not in EXECUTION_TERMINAL_STATES:
        raise ValueError(f"invalid execution terminal state: {state}")
    with _locked_durable_execution(execution_id, root) as directory:
        record = json.loads((directory / EXECUTION_STATE_FILENAME).read_text())
        if record["state"] != expected_state:
            return {**record, "cas_conflict": {"expected": expected_state, "actual": record["state"]}}
        if expected_process_identity is not None:
            identity = tuple(record.get(key) for key in ("owner_pid", "owner_birth", "child_pid", "child_birth",
                                                         EXECUTION_WORKER_HANDOFF_PENDING_KEY))
            if identity != expected_process_identity:
                return {**record, "cas_conflict": {"expected_identity": expected_process_identity, "actual_identity": identity}}
        captured_exit = payload.get("exit_code", record.get("exit_code"))
        authoritative_completion = (state != "lost" and
                                    (captured_exit is not None or payload.get("result") is not None
                                     or record.get("captured_result", False)))
        supersedes_loss = (record["state"] == "lost" and authoritative_completion and
                           record.get("terminal_authority") != EXECUTION_CAPTURED_AUTHORITY)
        # Consult the authoritative end before accepting any replacement evidence.
        event_path = directory / EXECUTION_EVENTS_FILENAME
        with _locked_durable_execution_events(event_path) as events_stream:
            events = _read_durable_execution_event_lines(events_stream, event_path)
        terminal = next((event for event in events if event["phase"] == "end"), None)
        if terminal is None and record["state"] in EXECUTION_TERMINAL_STATES and not supersedes_loss:
            _append_durable_execution_event(directory, record, "end")
            return record
        if terminal is not None and not (terminal["state"] == "lost" and authoritative_completion):
            record["state"] = terminal["state"]
            record["exit_code"] = terminal.get("exit_code")
            record["terminal_authority"] = terminal.get("terminal_authority", EXECUTION_INFERENTIAL_AUTHORITY)
        else:
            recovery_result = payload.get("result")
            recovery_result_is_captured = recovery_result is not None
            if (recovery_result is None and terminal_recovery_result is not None
                    and not record.get("captured_result", False)):
                recovery_result = terminal_recovery_result
            _persist_locked_execution_payload(
                directory, record, **{**payload, "result": recovery_result},
                result_establishes_capture=recovery_result_is_captured)
            for filename in EXECUTION_PAYLOAD_FILENAMES.values():
                with (directory / filename).open("rb") as evidence:
                    os.fsync(evidence.fileno())
            record["state"] = ("killed" if state in {"failure", "lost"}
                               and record.get("exit_code") is not None
                               and record["exit_code"] < 0 else state)
            if terminal_reason is not None:
                record["terminal_reason"] = terminal_reason
            record["terminal_authority"] = (EXECUTION_CAPTURED_AUTHORITY if authoritative_completion
                                             else EXECUTION_INFERENTIAL_AUTHORITY)
        _append_durable_execution_event(directory, record, "end")
        _write_durable_execution_state(directory, record)
        return record


@_protect_durable_execution_io
def claim_durable_execution_cancellation(execution_id, *, expected_state="running", root=None):
    """Atomically reserve terminalization for the current process before signalling."""
    import psutil
    claimant = psutil.Process()
    with _locked_durable_execution(execution_id, root) as directory:
        record = json.loads((directory / EXECUTION_STATE_FILENAME).read_text())
        if record["state"] != expected_state:
            return {**record, "cas_conflict": {"expected": expected_state, "actual": record["state"]}}
        record.update(state=EXECUTION_CANCELLING_STATE, claimant_pid=claimant.pid,
                      claimant_birth=claimant.create_time(), claimant_psutil_version=psutil.__version__,
                      claim_time=datetime.datetime.now(datetime.timezone.utc).isoformat())
        _write_durable_execution_state(directory, record)
        return record


@_protect_durable_execution_io
def release_durable_execution_cancellation(execution_id, claim, *, root=None):
    """Release an unconfirmed cancellation only if this process still owns it."""
    with _locked_durable_execution(execution_id, root) as directory:
        record = json.loads((directory / EXECUTION_STATE_FILENAME).read_text())
        keys = ("claimant_pid", "claimant_birth", "claim_time")
        if record["state"] != EXECUTION_CANCELLING_STATE or any(record.get(k) != claim.get(k) for k in keys):
            return {**record, "cas_conflict": {"expected": EXECUTION_CANCELLING_STATE, "actual": record["state"]}}
        record["state"] = "running"
        _write_durable_execution_state(directory, record)
        return record


def _durable_execution_owner_alive(record):
    from .owner_liveness import OWNER_LIVENESS_DEAD, classify_recorded_owner_liveness
    if not record.get("owner_pid"):
        return False
    return classify_recorded_owner_liveness(
        record["owner_pid"], record.get("owner_birth"), record.get("owner_psutil_version")
    ) != OWNER_LIVENESS_DEAD


@_protect_durable_execution_io
def bind_durable_execution_child(execution_id, pid):
    import psutil
    try:
        birth = psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return
    with _locked_durable_execution(execution_id) as directory:
        record = json.loads((directory / EXECUTION_STATE_FILENAME).read_text())
        record["child_pid"] = pid
        record["child_birth"] = birth
        record["child_psutil_version"] = psutil.__version__
        _write_durable_execution_state(directory, record)


@_protect_durable_execution_io
def adopt_durable_execution_owner(execution_id, pid=None):
    """Transfer executor ownership to the independently launched worker."""
    import psutil
    try:
        owner = psutil.Process(pid)
        owner_birth = owner.create_time()
    except psutil.NoSuchProcess:
        return
    with _locked_durable_execution(execution_id) as directory:
        record = json.loads((directory / EXECUTION_STATE_FILENAME).read_text())
        record["owner_pid"] = owner.pid
        record["owner_birth"] = owner_birth
        record["owner_psutil_version"] = psutil.__version__
        record["worker_pid"] = owner.pid
        record["worker_birth"] = owner_birth
        record["worker_psutil_version"] = psutil.__version__
        record[EXECUTION_WORKER_HANDOFF_PENDING_KEY] = False
        _write_durable_execution_state(directory, record)


@contextlib.contextmanager
def locked_durable_execution_worker_handoff(execution_id):
    """Keep launch ownership across spawn, including a launcher crash before adoption."""
    lock_path = _durable_execution_directory(execution_id) / EXECUTION_WORKER_HANDOFF_LOCK_FILENAME
    with lock_path.open("a+b") as lock_stream:
        fcntl.flock(lock_stream, fcntl.LOCK_EX)
        with _locked_durable_execution(execution_id) as directory:
            record = json.loads((directory / EXECUTION_STATE_FILENAME).read_text())
            record[EXECUTION_WORKER_HANDOFF_PENDING_KEY] = True
            _write_durable_execution_state(directory, record)
        yield lock_stream.fileno()


def durable_execution_worker_handoff_alive(record, *, root=None):
    """An inherited launch lock proves a worker or launcher still owns an unadopted job."""
    if not record.get(EXECUTION_WORKER_HANDOFF_PENDING_KEY):
        return False
    lock_path = _durable_execution_directory(record["execution_id"], root) / EXECUTION_WORKER_HANDOFF_LOCK_FILENAME
    try:
        with lock_path.open("rb") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            finally:
                fcntl.flock(probe, fcntl.LOCK_UN)
    except FileNotFoundError:
        return True
    return False


def _durable_execution_has_live_process(record, *, root=None):
    if durable_execution_worker_handoff_alive(record, root=root):
        return True
    if _durable_execution_owner_alive(record):
        return True
    if record.get("child_pid"):
        return _durable_execution_owner_alive({"owner_pid": record["child_pid"],
                                                "owner_birth": record.get("child_birth"),
                                                "owner_psutil_version": record.get("child_psutil_version")})
    worker_pid = record.get("worker_pid")
    return bool(worker_pid and owned_process_group_alive(worker_pid))


@_protect_durable_execution_io
def reference_durable_execution_stderr(execution_id, archive_path, *, root=None):
    """Reference the complete shared daemon archive without implying exclusive attribution."""
    with _locked_durable_execution(execution_id, root) as directory:
        record = json.loads((directory / EXECUTION_STATE_FILENAME).read_text())
        references = record.setdefault("shared_daemon_stderr_paths", [])
        absolute_path = os.fspath(Path(archive_path).resolve())
        if absolute_path not in references:
            references.append(absolute_path)
        _write_durable_execution_state(directory, record)


@_protect_durable_execution_io
def recover_durable_execution(execution_id, *, root=None):
    from .delegate_execution_record_store import read_delegate_record_members, read_delegate_record_text
    directory = _durable_execution_directory(execution_id, root)
    archived = not directory.is_dir()
    if archived:
        payloads = read_delegate_record_members(directory, [EXECUTION_STATE_FILENAME, *EXECUTION_PAYLOAD_FILENAMES.values()])
        record = json.loads(payloads[EXECUTION_STATE_FILENAME])
    else:
        with _locked_durable_execution(execution_id, root):
            record = json.loads(read_delegate_record_text(directory, EXECUTION_STATE_FILENAME))
    if archived:
        pass  # Compacted evidence is immutable; the terminal projection was verified before removal.
    elif record["state"] == "running" and not _durable_execution_has_live_process(record, root=root):
        identity = tuple(record.get(key) for key in ("owner_pid", "owner_birth", "child_pid", "child_birth",
                                                     EXECUTION_WORKER_HANDOFF_PENDING_KEY))
        record = terminalize_durable_execution(execution_id, "lost", root=root,
                                               expected_process_identity=identity)
    elif record["state"] == EXECUTION_CANCELLING_STATE and not _durable_execution_owner_alive({
            "owner_pid": record.get("claimant_pid"), "owner_birth": record.get("claimant_birth"),
            "owner_psutil_version": record.get("claimant_psutil_version")}):
        record = terminalize_durable_execution(execution_id, "lost", root=root,
                                               expected_state=EXECUTION_CANCELLING_STATE,
                                               terminal_reason=EXECUTION_DEAD_CLAIM_REASON)
    elif record["state"] in EXECUTION_TERMINAL_STATES:
        # Repair an interrupted event-to-state projection from the authoritative end.
        record = terminalize_durable_execution(execution_id, record["state"], root=root, expected_state=record["state"])
    for key, filename in EXECUTION_PAYLOAD_FILENAMES.items():
        record[key] = (payloads[filename].decode("utf-8", errors="surrogateescape") if archived else
                       read_delegate_record_text(directory, filename, encoding="utf-8", errors="surrogateescape"))
    if not record["result"] and record["envelope"]:
        try:
            envelope = json.loads(record["envelope"])
        except json.JSONDecodeError as error:
            record["envelope_parse_error"] = str(error)
        else:
            if isinstance(envelope, dict) and isinstance(envelope.get("text"), str):
                record["result"] = envelope["text"]
                record["result_source"] = "envelope.text"
    for archive in record.get("shared_daemon_stderr_paths", []):
        # Shared stderr may be pruned independently; keep the missing path attributable.
        try:
            record["stderr"] += Path(archive).read_text(encoding="utf-8", errors="surrogateescape")
        except OSError as error:
            record.setdefault("shared_daemon_stderr_errors", []).append(
                {"path": str(archive), "exception": type(error).__name__})
    if record.get("shared_daemon_stderr_paths"):
        record["stderr_attribution"] = "shared_daemon"
    return record


def _observe_durable_execution(execution_id, root, interval):
    import psutil
    directory = _durable_execution_directory(execution_id, root)
    try:
        # Publish the detached writer identity under the state lock before readiness.
        # Owners can then join the observer rather than racing its final state writes.
        with _locked_durable_execution(execution_id, root):
            record = json.loads((directory / EXECUTION_STATE_FILENAME).read_text())
            record.update(observer_pid=os.getpid(), observer_birth=psutil.Process().create_time())
            _write_durable_execution_state(directory, record)
        with (directory / EXECUTION_OBSERVER_READY_FILENAME).open("w") as ready:
            ready.flush()
            os.fsync(ready.fileno())
    except FileNotFoundError:
        # An archive may already have been reclaimed before observer startup.
        return
    while True:
        try:
            with _locked_durable_execution(execution_id, root):
                record = json.loads((directory / EXECUTION_STATE_FILENAME).read_text())
        except FileNotFoundError:
            # Reclamation may remove either file between observer polls. There
            # is no execution left to observe, and no file may be recreated.
            return
        metadata = record.get("metadata", {})
        if record["state"] != "running":
            if not metadata.get("job_id"):
                return
            from . import token_operations_accessors
            job = token_operations_accessors.resolve__delegate_job_row(metadata["job_id"])
            if job is not None and job["state"] != token_operations_accessors.resolve_DELEGATE_JOB_RUNNING_STATE():
                return
            if not _durable_execution_owner_alive(record):
                token_operations_accessors.resolve_recover_delegate_job_execution(metadata["job_id"])
                return
            time.sleep(interval)
            continue
        if not _durable_execution_has_live_process(record, root=root):
            recover_durable_execution(execution_id, root=root)
            metadata = record.get("metadata", {})
            if metadata.get("job_id"):
                from . import token_operations_accessors
                token_operations_accessors.resolve_recover_delegate_job_execution(metadata["job_id"])
            return
        time.sleep(interval)


if __name__ == "__main__":
    _observe_durable_execution(sys.argv[1], sys.argv[2], float(sys.argv[3]))
