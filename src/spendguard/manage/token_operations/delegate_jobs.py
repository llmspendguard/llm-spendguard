"""Durable lifecycle storage for detached agentic delegate executions.

This follows ``lane_queue._ensure_queue_schema`` and ``queue_row_status`` for
SQLite/WAL and read-only status access, but deliberately uses a separate table
and lifecycle: each job belongs to an OS-detached worker, independently of its
launcher or MCP connection. The journal tracks the worker and provider process
identities; this store projects those durable outcomes for status and collection.

Workspace metadata is independent of the provider envelope. Cancellation or a
lost process can leave no completed provider result, but the retained worktree
must remain discoverable from both status and collection for inspection.
"""

from spendguard.platform import iter_jsonl_records
import datetime
import contextlib
import fcntl
import gzip
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

from ... import config
from ...store.reference_data import AgentTurn, lane_spec
from ...store.money_ledger import append_spend_deadletter_event, locked_spend_deadletter_path
from ...store.spend_search import ledger_evidence_persistence_scope
from .process_group_reaper import (observed_process_group_id, owned_process_group_alive,
                                   reap_process_group_bounded)

DELEGATE_JOBS_DATABASE_FILENAME = "delegate_jobs.db"
DELEGATE_JOB_RUNNING_STATE = "running"
DELEGATE_JOB_DONE_STATE = "done"
DELEGATE_JOB_FAILED_STATE = "failed"
DELEGATE_JOB_LOST_STATE = "lost"
DELEGATE_JOB_KILLED_STATE = "killed"
DELEGATE_JOB_RECLAIMED_STATE = "reclaimed"
DELEGATE_JOB_TERMINAL_STATES = (DELEGATE_JOB_DONE_STATE, DELEGATE_JOB_FAILED_STATE,
                                DELEGATE_JOB_LOST_STATE, DELEGATE_JOB_KILLED_STATE,
                                DELEGATE_JOB_RECLAIMED_STATE)
DELEGATE_JOB_JOURNAL_STATES = {"done": "success", "failed": "failure", "lost": "lost", "killed": "killed"}
DELEGATE_EXECUTION_INVALID_RESULT = "delegate_execution_invalid_result"
DELEGATE_EXECUTION_DEGRADED_TOOL_ENVELOPE = "delegate_execution_degraded_tool_envelope"
DELEGATE_EXECUTION_NO_RESULT = "delegate_execution_no_result"
DELEGATE_EXECUTION_REFUSED = "delegate_execution_refused"
DELEGATE_EXECUTION_POST_ADMISSION_FAILED = "delegate_execution_post_admission_failed"
DELEGATE_EXECUTION_NOT_STARTED = "delegate_execution_not_started"
DELEGATE_EXECUTION_TURN_REJECTIONS = {
    AgentTurn.CANCELLED: "delegate_execution_turn_cancelled",
    AgentTurn.PERMISSION_DENIED: "delegate_execution_permission_denied",
    AgentTurn.NOT_REPORTED: "delegate_execution_turn_completion_not_reported"}
DELEGATE_EXECUTOR_UNKNOWN_NAME = "an unknown executor"
DELEGATE_TOOL_DEGRADED_MARKER = "DEGRADED_TOOL_ENVELOPE"
DELEGATE_TOOL_DEGRADED_PREFIX = f"{DELEGATE_TOOL_DEGRADED_MARKER}:"
DELEGATE_JOB_WORKTREE_RECOVERY_LOCK_SUFFIX = ".recovery.lock"


def resolve_delegate_result_line_limit(max_lines=None):
    """Resolve a caller limit against the declared setting and validate it."""
    from ...store.configuration import sections
    declared = next(setting["default"] for setting in sections()["delegate"]
                    if setting["key"] == "result_max_lines")
    value = (config._cfg_get("delegate", "result_max_lines", declared)
             if max_lines is None else max_lines)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("delegate.result_max_lines must be a positive integer")
    return value


def extract_delegate_degraded_tool_lines(execution_text):
    """Parse the fixed, line-leading degradation wire form without inferring meaning."""
    signalled_lines = []
    structured_payloads = []
    for execution_line in execution_text.splitlines():
        if not execution_line.startswith(DELEGATE_TOOL_DEGRADED_PREFIX):
            continue
        signalled_lines.append(execution_line)
        payload = execution_line[len(DELEGATE_TOOL_DEGRADED_PREFIX):].strip()
        tool, separator, error = payload.partition(":")
        if separator and tool.strip() and error.strip():
            structured_payloads.append({"tool": tool.strip(), "error": error.strip()})
    return signalled_lines, structured_payloads


def _reject_incomplete_agent_turn(execution, executor_name):
    """Reject an agentic result unless its executor says the vendor reported a completed turn."""
    status = execution.get(AgentTurn.COMPLETION_FIELD)
    if status == AgentTurn.COMPLETED:
        return None
    detail = execution.get(AgentTurn.DETAIL_FIELD)
    if status in AgentTurn.REFUSED:
        return {"reason": DELEGATE_EXECUTION_TURN_REJECTIONS[status],
                "why": str(detail or execution.get("error") or f"{executor_name} reported the turn as {status}")}
    return {"reason": DELEGATE_EXECUTION_TURN_REJECTIONS[AgentTurn.NOT_REPORTED],
            "why": f"{executor_name} did not report whether its agent completed the turn"
                   + (f"; its stderr: {detail}" if detail else "")}


def validate_delegate_execution_result(execution, *, classification, estimate):
    """Apply the same answer contract to live and recovered transport evidence.

    The declared answer-line budget is a prompt contract for the executor, never
    terminal evidence: a completed execution is done however long its answer is,
    and the full text stays in the stored result every reader returns.
    """
    if not isinstance(execution, dict):
        return {"reason": DELEGATE_EXECUTION_INVALID_RESULT,
                "why": "executor returned no structured execution result"}
    executor_spec = lane_spec(estimate["plan"]) if estimate.get("plan") else None
    turn_rejection = None
    if classification.get("kind") == "agentic":
        executor_name = ((executor_spec or {}).get("agentic_exec") or (executor_spec or {}).get("exec")
                         or DELEGATE_EXECUTOR_UNKNOWN_NAME)
        turn_rejection = _reject_incomplete_agent_turn(execution, executor_name)
        if execution.get(AgentTurn.COMPLETION_FIELD) in AgentTurn.REFUSED:
            return turn_rejection
    execution_error = execution.get("error")
    execution_text = execution.get("text")
    agentic = classification.get("kind") == "agentic"
    delivered_changes = (execution.get("worktree") or {}).get("changed_files")
    empty_agent_delivery = agentic and not turn_rejection and bool(delivered_changes)
    delivery_notes = []
    if execution_error or (not empty_agent_delivery and
                           (not isinstance(execution_text, str) or not execution_text.strip())):
        post_admission = execution.get("reason") in {
            DELEGATE_EXECUTION_POST_ADMISSION_FAILED, "broker_connection_lost_after_admission"}
        started = (execution.get("execution_started") is True or "exit_status" in execution
                   or execution.get("timed_out") is True or execution.get(AgentTurn.COMPLETION_FIELD) is not None)
        return {"reason": (DELEGATE_EXECUTION_POST_ADMISSION_FAILED if post_admission else
                           DELEGATE_EXECUTION_REFUSED if execution_error and not started else
                           DELEGATE_EXECUTION_POST_ADMISSION_FAILED if execution_error else DELEGATE_EXECUTION_NO_RESULT),
                "why": (str(execution_error) if execution_error else
                        "executor delivered neither closing text nor worktree changes" if agentic else
                        "executor produced no final result")}
    if empty_agent_delivery and (not isinstance(execution_text, str) or not execution_text.strip()):
        execution["text"] = ""
        delivery_notes.append("Agent gave no closing text; worktree changes were delivered.")
    if agentic and execution.get(AgentTurn.DETAIL_FIELD):
        delivery_notes.append(str(execution[AgentTurn.DETAIL_FIELD]))
    if delivery_notes:
        execution["delivery_note"] = " ".join(delivery_notes)
    degraded_signal_lines, degraded_tool_payloads = extract_delegate_degraded_tool_lines(execution_text or "")
    if degraded_tool_payloads:
        return {"reason": DELEGATE_EXECUTION_DEGRADED_TOOL_ENVELOPE,
                "why": ("delegated execution reported an unavailable required capability; "
                        "the task could not be confirmed complete"),
                "degraded_tools": degraded_tool_payloads}
    if (classification.get("kind") == "agentic" and executor_spec and executor_spec["exec"] == "codex_exec"
            and execution.get("execution_started") is not True):
        return {"reason": DELEGATE_EXECUTION_NOT_STARTED,
                "why": "Codex executor supplied no confirmed agent process/thread/turn start"}
    return turn_rejection
# A codex child writes its own completion evidence, so it can outlive the owner that would have recorded it.
DELEGATE_JOB_CHILD_COMPLETION_PROVIDER = "codex"
DELEGATE_JOB_CHILD_COMPLETION_REASON = "owner-lost-child-completed-turn"
DELEGATE_JOB_EXECUTED_STATUS = "executed"
DELEGATE_JOB_CHILD_COMPLETION_STATUS = DELEGATE_JOB_EXECUTED_STATUS
DELEGATE_JOB_CHILD_COMPLETION_RECEIPT_NOTE = ("not booked: the owner that books the receipt died before the "
                                              "child completed; reconcile plan value via `spendguard codex sync`")
DELEGATE_JOB_RECOVERED_RECEIPT_NOTE = ("unavailable: the owner died after capturing execution but before "
                                       "booking the delegate receipt")
DELEGATE_JOB_RECEIPT_UNAVAILABLE_STATUS = "unavailable"
DELEGATE_JOB_RECOVERED_RESULT_SOURCE = "journal.result"
DELEGATE_JOB_CODEX_TURN_COMPLETED_EVENT = "turn.completed"
DELEGATE_JOB_CODEX_TURN_LIFECYCLE_EVENTS = ("turn.started", DELEGATE_JOB_CODEX_TURN_COMPLETED_EVENT,
                                            "turn.failed", "error")
DELEGATE_JOB_WARM_TURN_STARTED_EVENT = "turn/started"
DELEGATE_JOB_WARM_THREAD_STARTED_EVENT = "thread/started"
DELEGATE_JOB_WARM_TURN_COMPLETED_EVENT = "turn/completed"
DELEGATE_JOB_WARM_ITEM_COMPLETED_EVENT = "item/completed"
DELEGATE_JOB_WARM_USAGE_EVENT = "thread/tokenUsage/updated"
DELEGATE_JOB_WARM_COMPLETED_STATUS = "completed"
DELEGATE_JOB_WARM_MESSAGE_TYPE = "agentMessage"
DELEGATE_JOB_RESTART_REASON = "server-restart-unknown"
DELEGATE_JOB_STORE_UNREADABLE_REASON = "store-unreadable"
DELEGATE_JOB_INDETERMINATE_STATE = "indeterminate"
DELEGATE_JOB_EXECUTOR_LIVENESS_UNKNOWN_REASON = "executor-liveness-undetermined"
DELEGATE_JOB_RESULT_UNRECOVERABLE_REASON = "executor-exited-before-complete-result-was-stored"
DELEGATE_JOB_DEFAULT_BUSY_TIMEOUT_MS = 5000
CODEX_LEASE_BUSY_TIMEOUT_MS = 0
CODEX_LEASE_BATCH_SAVEPOINT = "codex_lease_replay_row"
CODEX_LEASE_UNKNOWN_WORKER_BIRTH = 0.0
DELEGATE_JOB_MILLISECONDS_PER_SECOND = 1000
DELEGATE_JOB_DEFAULT_RETENTION_S = 604800
DELEGATE_JOB_DEFAULT_STALENESS_MARGIN_S = 60
DELEGATE_JOB_DEFAULT_CODEX_TIMEOUT_S = 1800
DELEGATE_JOB_WAIT_POLL_DEFAULT_S = 0.1
DELEGATE_JOB_CANCEL_GRACE_DEFAULT_S = 5.0
DELEGATE_JOB_CANCEL_GROUP_POLL_DEFAULT_S = 0.05
DELEGATE_JOB_CANCEL_GROUP_WARNING_CONTEXT = "delegate cancel"
DELEGATE_JOB_CANCEL_REASON = "operator-cancelled"
DELEGATE_JOB_DEFAULT_STALE_RUNNING_GRACE_S = 3600
DELEGATE_JOB_DEFAULT_ORPHAN_RUNNING_GRACE_S = 86400
DELEGATE_JOB_DEFAULT_PAYLOAD_RETENTION_DAYS = 30
DELEGATE_JOB_DEFAULT_MAINTENANCE_BATCH_SIZE = 100
DELEGATE_JOB_DEFAULT_VACUUM_MIN_FREED_BYTES = 64 * 1024 * 1024
DELEGATE_JOB_DEFAULT_PAYLOAD_INLINE_MAX_BYTES = 64 * 1024
DELEGATE_JOB_ARCHIVE_DIRECTORY_NAME = "delegate-job-payloads"
DELEGATE_JOB_ARCHIVE_POINTER_KIND = "spendguard-delegate-payload-archive-v1"
DELEGATE_JOB_RECLAIM_REASON = "local-worker-provably-dead-after-stale-grace"
DELEGATE_JOB_ORPHAN_REASON = "orphan: running with no durable execution record, aged past orphan grace"
CODEX_DELETE_MISSING_SESSION_TEMPLATES = (
    "No active or archived session found matching '{thread_id}'.",
    "thread not found: {thread_id}",
)
DELEGATE_JOBS_RETENTION_S = float(config._cfg_get(
    "delegate", "jobs_retention_s", DELEGATE_JOB_DEFAULT_RETENTION_S) or DELEGATE_JOB_DEFAULT_RETENTION_S)
DELEGATE_JOB_STALENESS_MARGIN_S = float(config._cfg_get(
    "delegate", "job_staleness_margin_s", DELEGATE_JOB_DEFAULT_STALENESS_MARGIN_S)
    or DELEGATE_JOB_DEFAULT_STALENESS_MARGIN_S)


class DelegateJobStoreUnreadable(Exception):
    """The delegate-jobs store exists but a read failed; absence is unknown."""


def delegate_jobs_database_path():
    """Resolve the configured delegate-job database under spendguard HOME."""
    configured = config._cfg_get("delegate", "jobs_db_path", None)
    path = Path(configured).expanduser() if configured else config.HOME / DELEGATE_JOBS_DATABASE_FILENAME
    return path if path.is_absolute() else config.HOME / path


def _ensure_delegate_jobs_schema(connection):
    connection.execute("""CREATE TABLE IF NOT EXISTS delegate_jobs(
        job_id TEXT PRIMARY KEY, created_ts TEXT NOT NULL, updated_ts TEXT NOT NULL,
        state TEXT NOT NULL, kind TEXT NOT NULL, task_fingerprint TEXT NOT NULL,
        cwd TEXT NOT NULL, provider TEXT, intent TEXT, dirty_before TEXT NOT NULL,
        result_payload TEXT, terminal_reason TEXT, error TEXT)""")
    connection.execute("CREATE INDEX IF NOT EXISTS delegate_jobs_inflight "
                       "ON delegate_jobs(task_fingerprint,cwd,state,created_ts)")
    connection.execute("CREATE INDEX IF NOT EXISTS delegate_jobs_retention "
                       "ON delegate_jobs(state,updated_ts)")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(delegate_jobs)")}
    if "execution_id" not in columns:
        connection.execute("ALTER TABLE delegate_jobs ADD COLUMN execution_id TEXT")
    for column in ("codex_thread_id", "codex_session_reaped_at", "codex_session_reap_failed_at",
                   "codex_session_reap_failure_reason"):
        if column not in columns:
            connection.execute(f"ALTER TABLE delegate_jobs ADD COLUMN {column} TEXT")
    if "codex_session_reap_attempts" not in columns:
        connection.execute(
            "ALTER TABLE delegate_jobs ADD COLUMN codex_session_reap_attempts INTEGER NOT NULL DEFAULT 0")
    legacy_rows_need_host_attribution = "owning_host" not in columns
    for column in ("owning_host", "payload_archive_path"):
        if column not in columns:
            connection.execute(f"ALTER TABLE delegate_jobs ADD COLUMN {column} TEXT")
    if legacy_rows_need_host_attribution:
        # This database and its execution journal are host-local. Attribute rows
        # created before host provenance was persisted to the migrating host.
        connection.execute(
            "UPDATE delegate_jobs SET owning_host=? WHERE owning_host IS NULL",
            (socket.gethostname(),),
        )
    if "codex_thread_id" not in columns:
        for job_id, payload in connection.execute(
                "SELECT job_id,result_payload FROM delegate_jobs WHERE result_payload IS NOT NULL").fetchall():
            result = json.loads(payload)
            execution = result.get("execution", result) if isinstance(result, dict) else {}
            thread_id = execution.get("thread") if isinstance(execution, dict) else None
            if thread_id:
                connection.execute("UPDATE delegate_jobs SET codex_thread_id=? WHERE job_id=?", (thread_id, job_id))
    connection.execute("CREATE INDEX IF NOT EXISTS delegate_jobs_codex_retention "
                       "ON delegate_jobs(codex_session_reaped_at,state,updated_ts,codex_thread_id)")
    connection.execute("CREATE INDEX IF NOT EXISTS delegate_jobs_codex_thread "
                       "ON delegate_jobs(codex_thread_id)")
    connection.execute("""CREATE TABLE IF NOT EXISTS delegate_codex_session_leases(
        thread_id TEXT NOT NULL, worker_pid INTEGER NOT NULL, worker_birth REAL NOT NULL,
        active INTEGER NOT NULL, PRIMARY KEY(thread_id,worker_pid,worker_birth))""")
    connection.execute("""CREATE TABLE IF NOT EXISTS delegate_codex_session_reap_claims(
        thread_id TEXT PRIMARY KEY, owner_pid INTEGER NOT NULL, owner_birth REAL NOT NULL,
        owner_psutil_version TEXT)""")
    lease_columns = {row[1] for row in connection.execute("PRAGMA table_info(delegate_codex_session_leases)")}
    if "worker_psutil_version" not in lease_columns:
        connection.execute("ALTER TABLE delegate_codex_session_leases ADD COLUMN worker_psutil_version TEXT")


@contextlib.contextmanager
def _open_delegate_jobs_connection(job_id=None, *, busy_timeout_ms=None, ensure_schema=True):
    path = delegate_jobs_database_path()
    try:
        if busy_timeout_ms is None:
            busy_timeout_ms = int(config._cfg_get(
                "delegate_jobs", "busy_timeout_ms", DELEGATE_JOB_DEFAULT_BUSY_TIMEOUT_MS))
        if busy_timeout_ms < 0:
            raise ValueError("delegate_jobs.busy_timeout_ms must be nonnegative")
        def initialize_delegate_jobs_with_contention_policy(connection):
            config.run_ledger_setup_pragmas(connection, (f"busy_timeout={busy_timeout_ms}",))
            if ensure_schema:
                _ensure_delegate_jobs_schema(connection)

        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(config.fresh_ledger_conn(
                initialize_delegate_jobs_with_contention_policy, path, sqlite_busy_timeout_ms=busy_timeout_ms)) as connection:
            config.run_ledger_setup_pragmas(connection, (f"busy_timeout={busy_timeout_ms}",))
            with connection:
                yield connection
    except (sqlite3.Error, OSError) as error:
        from .execution_journal import DurableExecutionPersistenceError
        raise DurableExecutionPersistenceError(
            f"delegate job lifecycle persistence failed: {type(error).__name__}: {error}; "
            f"database={path}; job_id={job_id}") from error


def _open_delegate_jobs_readonly_connection():
    uri = delegate_jobs_database_path().expanduser().resolve().as_uri() + "?mode=ro"
    return config.managed_ledger_read_connection(uri, uri=True)


def _delegate_job_timestamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def create_delegate_job(*, kind, task_fingerprint, cwd, provider, intent, dirty_before, owner_pid=None,
                        model=None, max_lines=None):
    """Insert one running delegate job and immediately return its UUID4 hex id."""
    try:
        from .delegate_worktrees import reclaim_expired_delegate_worktrees
        from .execution_journal import configured_delegate_worktree_reclaim_dependencies
        reclaim_expired_delegate_worktrees(**configured_delegate_worktree_reclaim_dependencies())
    except Exception as error:
        config.warn_once(f"[spendguard] delegate worktree sweep failed: {error}")
    job_id = uuid.uuid4().hex
    from .execution_journal import begin_durable_execution
    from . import token_operations_accessors
    metadata = {"job_id": job_id, "jobs_database_path": os.fspath(delegate_jobs_database_path()),
                "kind": kind, "cwd": os.fspath(cwd), "provider": provider,
                "plan": provider, "model": model,
                "ledger_path": os.fspath(token_operations_accessors.resolve_codex_agentic_events_path()),
                "schema_version": token_operations_accessors.resolve_CODEX_AGENTIC_EVENTS_SCHEMA_VERSION()}
    if owner_pid is not None:
        metadata["owner_pid"] = owner_pid
    if max_lines is not None:
        metadata["max_lines"] = max_lines
    execution_id = begin_durable_execution(metadata=metadata)
    now = _delegate_job_timestamp()
    prune_delegate_jobs()
    with _open_delegate_jobs_connection(job_id=job_id) as connection:
        connection.execute(
            "INSERT INTO delegate_jobs(job_id,created_ts,updated_ts,state,kind,task_fingerprint,cwd,provider,"
            "intent,dirty_before,execution_id,owning_host) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, now, now, DELEGATE_JOB_RUNNING_STATE, kind, task_fingerprint, os.fspath(cwd), provider,
             intent, json.dumps(sorted(dirty_before)), execution_id, socket.gethostname()))
    return job_id


def finish_delegate_job(job_id, *, state, result_payload=None, terminal_reason=None, error=None):
    """Persist a terminal job result in full using an executor-owned connection."""
    if state not in DELEGATE_JOB_TERMINAL_STATES:
        raise ValueError(f"delegate job terminal state required, got {state!r}")
    payload = json.dumps(result_payload) if result_payload is not None else None
    execution = result_payload.get("execution", result_payload) if isinstance(result_payload, dict) else {}
    codex_thread_id = execution.get("thread") if isinstance(execution, dict) else None
    row = _delegate_job_row(job_id)
    if row is None:
        raise KeyError(job_id)
    if codex_thread_id is None and row["provider"] == "codex" and row["execution_id"]:
        from .execution_journal import parse_execution_codex_thread
        from .execution_journal import durable_execution_payload_paths
        from .delegate_execution_record_store import delegate_record_member_exists, read_delegate_record_text
        stdout = durable_execution_payload_paths(row["execution_id"])["stdout"]
        if delegate_record_member_exists(stdout.parent, stdout.name):
            codex_thread_id = parse_execution_codex_thread(
                read_delegate_record_text(stdout.parent, stdout.name, errors="surrogateescape"))
    if row["execution_id"]:
        from .execution_journal import terminalize_durable_execution
        from .execution_journal import recover_durable_execution
        from .execution_journal import durable_execution_payload_paths
        observed = recover_durable_execution(row["execution_id"])
        journal_directory = durable_execution_payload_paths(row["execution_id"])["envelope"].parent
        if not journal_directory.is_dir() and observed["state"] == DELEGATE_JOB_JOURNAL_STATES[state]:
            # Repeating an already-settled terminal projection never changed the journal.
            terminal = observed
        else:
            terminal = terminalize_durable_execution(
                row["execution_id"], DELEGATE_JOB_JOURNAL_STATES[state],
                expected_state=observed["state"] if observed["state"] in DELEGATE_JOB_JOURNAL_STATES.values() else "running",
                terminal_recovery_result=result_payload)
        if terminal.get("cas_conflict"):
            return {"cas_conflict": terminal["cas_conflict"]}
        winner_state = next(job_state for job_state, journal_state in DELEGATE_JOB_JOURNAL_STATES.items()
                            if journal_state == terminal["state"])
        if winner_state != state and not (
                winner_state == DELEGATE_JOB_DONE_STATE
                and state in (DELEGATE_JOB_FAILED_STATE, DELEGATE_JOB_LOST_STATE)):
            payload = None
            terminal_reason = None
            error = None
            state = winner_state
    with _open_delegate_jobs_connection(job_id=job_id) as connection:
        archive_path = None
        inline_limit = int(config._cfg_get(
            "delegate_jobs", "payload_inline_max_bytes", DELEGATE_JOB_DEFAULT_PAYLOAD_INLINE_MAX_BYTES))
        if inline_limit < 0:
            raise ValueError("delegate_jobs.payload_inline_max_bytes must be nonnegative")
        # Hold the writer reservation through archival and projection: concurrent
        # terminalizers must not replace the winning result's archive.
        connection.execute("UPDATE delegate_jobs SET state=state WHERE job_id=?", (job_id,))
        existing_state, existing_payload = connection.execute(
            "SELECT state,result_payload FROM delegate_jobs WHERE job_id=?", (job_id,)).fetchone()
        if codex_thread_id:
            connection.execute("UPDATE delegate_jobs SET codex_thread_id=COALESCE(codex_thread_id,?) "
                               "WHERE job_id=?", (codex_thread_id, job_id))
        repairing_done_payload = (existing_state == DELEGATE_JOB_DONE_STATE and existing_payload is None
                                  and state == DELEGATE_JOB_DONE_STATE and payload is not None)
        if existing_state != DELEGATE_JOB_RUNNING_STATE and not (
                existing_state == DELEGATE_JOB_LOST_STATE and state != DELEGATE_JOB_LOST_STATE
                or repairing_done_payload):
            if existing_state != state:
                return {"cas_conflict": {"expected": DELEGATE_JOB_RUNNING_STATE, "actual": existing_state}}
            return
        if payload is not None and len(payload.encode("utf-8")) > inline_limit:
            payload, archive_path = _archive_delegate_job_payload(job_id, payload.encode("utf-8"))
        updated = connection.execute(
            "UPDATE delegate_jobs SET state=?,updated_ts=?,result_payload=?,terminal_reason=?,error=?,"
            "codex_thread_id=COALESCE(?,codex_thread_id),payload_archive_path=? "
            "WHERE job_id=? AND (state=? OR (state=? AND ?!=?) OR "
            "(state=? AND result_payload IS NULL AND ? IS NOT NULL AND ?=?))",
            (state, _delegate_job_timestamp(), payload, terminal_reason, error, codex_thread_id, archive_path,
             job_id, DELEGATE_JOB_RUNNING_STATE,
             DELEGATE_JOB_LOST_STATE, state, DELEGATE_JOB_LOST_STATE,
             DELEGATE_JOB_DONE_STATE, payload, state, DELEGATE_JOB_DONE_STATE))
        if updated.rowcount != 1:
            return {"cas_conflict": {"expected": existing_state, "actual": "changed"}}
    prune_delegate_jobs()


def recover_delegate_job_execution(job_id):
    """Recover complete captured transport evidence and reconcile a dead executor."""
    from .execution_journal import recover_durable_execution
    row = _delegate_job_row(job_id)
    if row is None:
        return {"error": "not-found", "job_id": job_id}
    recovered = recover_durable_execution(row["execution_id"]) if row["execution_id"] else {}
    if promote_lost_delegate_job_from_child_completion(row, recovered):
        row = _delegate_job_row(job_id)
        recovered = recover_durable_execution(row["execution_id"])
    reverse_states = {value: key for key, value in DELEGATE_JOB_JOURNAL_STATES.items()}
    terminal_state = reverse_states.get(recovered.get("state"))
    repair_missing_done = row["state"] == DELEGATE_JOB_DONE_STATE and row["result_payload"] is None
    repairable_done_payload = None
    if repair_missing_done and terminal_state == DELEGATE_JOB_DONE_STATE:
        candidate_payload = _project_recovered_delegate_job_result(recovered)
        if _complete_recovered_delegate_job_result(candidate_payload) and not validate_delegate_execution_result(
                candidate_payload["execution"],
                classification={"kind": row["kind"] if "kind" in row.keys() else None},
                estimate={"plan": row["provider"] if "provider" in row.keys() else None}):
            # A complete recorded answer stands on its own evidence: the row can be
            # repaired whether or not the process that wrote it is still running.
            repairable_done_payload = candidate_payload
    if ((row["state"] in (DELEGATE_JOB_RUNNING_STATE, DELEGATE_JOB_LOST_STATE) or repair_missing_done)
            and terminal_state
            and (_delegate_job_executor_proven_gone(recovered) or repairable_done_payload is not None)):
        recovered_payload = _project_recovered_delegate_job_result(recovered)
        terminal_reason = recovered.get("terminal_reason")
        execution = recovered_payload.get("execution") if isinstance(recovered_payload, dict) else None
        rejection = validate_delegate_execution_result(
            execution,
            classification={"kind": row["kind"] if "kind" in row.keys() else None},
            estimate={"plan": row["provider"] if "provider" in row.keys() else None})
        if terminal_state == DELEGATE_JOB_DONE_STATE and recovered_payload is not None and rejection:
            terminal_state = DELEGATE_JOB_FAILED_STATE
            recovered_payload = {**recovered_payload, "status": "error", **rejection}
            terminal_reason = rejection["reason"]
        elif terminal_state == DELEGATE_JOB_DONE_STATE and not _complete_recovered_delegate_job_result(recovered_payload):
            terminal_state = DELEGATE_JOB_LOST_STATE
            recovered_payload = None
            terminal_reason = DELEGATE_JOB_RESULT_UNRECOVERABLE_REASON
        elif terminal_state in (DELEGATE_JOB_FAILED_STATE, DELEGATE_JOB_LOST_STATE) and not terminal_reason:
            terminal_reason = (DELEGATE_EXECUTION_POST_ADMISSION_FAILED
                               if recovered.get("broker_transport_reattach_count") else
                               (rejection or {}).get("reason") or DELEGATE_JOB_RESULT_UNRECOVERABLE_REASON)
        if terminal_state in (DELEGATE_JOB_FAILED_STATE, DELEGATE_JOB_LOST_STATE) and recovered_payload:
            recovered_payload = {**recovered_payload, "status": "error", "reason": terminal_reason,
                                 "why": recovered_payload.get("why") or terminal_reason}
        finish_delegate_job(job_id, state=terminal_state, result_payload=recovered_payload,
                            terminal_reason=terminal_reason)
        row = _delegate_job_row(job_id)
    if row["state"] == DELEGATE_JOB_LOST_STATE and row["execution_id"]:
        try:
            from .execution_journal import durable_execution_payload_paths
            envelope = durable_execution_payload_paths(row["execution_id"])["envelope"]
            recover_delegate_worktree_capture_serialized(envelope)
        except Exception as error:
            print(f"[spendguard] recover_delegate_job_execution: worktree recovery failed: {error}",
                  file=sys.stderr, flush=True)
    return {**recovered, "job_id": job_id, "state": row["state"]}


def _delegate_job_executor_proven_gone(execution):
    """Require a recorded dead owner or child and no remaining live process group."""
    from .execution_journal import _durable_execution_has_live_process
    from .owner_liveness import OWNER_LIVENESS_DEAD, classify_recorded_owner_liveness
    if _durable_execution_has_live_process(execution):
        return False
    identity_prefix = "owner" if execution.get("owner_pid") else "child" if execution.get("child_pid") else None
    if identity_prefix is None:
        return False
    return classify_recorded_owner_liveness(
        execution.get(f"{identity_prefix}_pid"), execution.get(f"{identity_prefix}_birth"),
        execution.get(f"{identity_prefix}_psutil_version")) == OWNER_LIVENESS_DEAD


def _complete_recovered_delegate_job_result(payload):
    """A dead owner's journal can settle success only with its complete job envelope."""
    if not isinstance(payload, dict) or payload.get("status") != DELEGATE_JOB_EXECUTED_STATUS:
        return False
    execution = payload.get("execution")
    return (isinstance(execution, dict) and isinstance(execution.get("text"), str)
            and bool(execution["text"].strip() or (execution.get("worktree") or {}).get("changed_files"))
            and isinstance(payload.get("receipt"), dict))


def _project_recovered_delegate_job_result(recovered):
    """Restore the completed job shape from captured journal evidence, without fabricating booked money."""
    result = recovered.get("result")
    if isinstance(result, str):
        try:
            decoded = json.loads(result)
        except json.JSONDecodeError:
            pass
        else:
            if isinstance(decoded, (dict, str)):
                result = decoded
    if _complete_recovered_delegate_job_result(result):
        return result
    try:
        envelope = json.loads(recovered.get("envelope") or "null")
    except json.JSONDecodeError:
        envelope = None
    execution = dict(envelope) if isinstance(envelope, dict) else {}
    if isinstance(result, dict):
        nested_execution = result.get("execution")
        execution.update(nested_execution if isinstance(nested_execution, dict) else result)
    text = result if isinstance(result, str) else execution.get("text")
    if not isinstance(text, str) or not (text.strip() or (execution.get("worktree") or {}).get("changed_files")):
        return None
    receipt = (result.get("receipt") if isinstance(result, dict) and isinstance(result.get("receipt"), dict)
               else {"status": DELEGATE_JOB_RECEIPT_UNAVAILABLE_STATUS,
                     "reason": DELEGATE_JOB_RECOVERED_RECEIPT_NOTE})
    return {"status": DELEGATE_JOB_EXECUTED_STATUS,
            "execution": {**execution, "text": text},
            "changed_files": (execution.get("worktree") or {}).get("changed_files", []),
            "receipt": receipt,
            "recovery": {"result_source": recovered.get("result_source") or DELEGATE_JOB_RECOVERED_RESULT_SOURCE,
                         "receipt": (DELEGATE_JOB_RECOVERED_RECEIPT_NOTE
                                     if receipt.get("status") == DELEGATE_JOB_RECEIPT_UNAVAILABLE_STATUS
                                     else DELEGATE_JOB_RECOVERED_RESULT_SOURCE)}}


def read_codex_child_turn_completion(stdout):
    """Whether codex's own `--json` event stream ends its last turn in `turn.completed`."""
    return (read_codex_child_last_lifecycle_event(stdout) or {}).get("type") == DELEGATE_JOB_CODEX_TURN_COMPLETED_EVENT


def read_codex_child_last_lifecycle_event(stdout):
    """The last turn lifecycle event of codex's `--json` stream, or None when it cannot be told.

    Parsing of a fixed event format, not a judgement. Fails closed: a later turn start, a failed turn, an
    error event, or an unparseable line after the last lifecycle event all mean the turn is not proven complete.
    """
    last_lifecycle_event = None
    for line in iter_jsonl_records(stdout or ""):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            last_lifecycle_event = None
            continue
        if isinstance(event, dict) and event.get("type") in DELEGATE_JOB_CODEX_TURN_LIFECYCLE_EVENTS:
            last_lifecycle_event = event
    return last_lifecycle_event


def parse_codex_warm_child_notification(event):
    """Parse the fixed shape of one warm child notification."""
    if not isinstance(event, dict) or not isinstance(event.get("params"), dict):
        return None
    params = event["params"]
    turn = params.get("turn") or {}
    nested_id = turn.get("id") if isinstance(turn, dict) else None
    conflicting_ids = bool(params.get("turnId") and nested_id and params["turnId"] != nested_id)
    return event.get("method"), params, turn, (params.get("threadId"), params.get("turnId") or nested_id), conflicting_ids


def record_codex_warm_thread_start(thread_starts, thread_record):
    """Record a warm thread start only when its identity has the expected shape."""
    if not isinstance(thread_record, dict):
        return True
    thread_id = thread_record.get("id")
    if not isinstance(thread_id, str):
        return False
    thread_starts.setdefault(thread_id, []).append(thread_record.get("parentThreadId", ()))
    return True


def codex_warm_root_turn_is_proven(thread_starts, root_thread, started, text):
    """Require a parentless thread start for the root turn."""
    try:
        text.encode("utf-8")
        root_thread.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return bool(started and all(started) and thread_starts.get(root_thread)) and all(
        parent is None for parent in thread_starts[root_thread])


def parse_codex_warm_completion_lines(stdout):
    """Parse terminated notifications and mark invalid lines while discarding a torn tail."""
    notifications = []
    thread_starts = {}
    lines = (stdout or "").split("\n")
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            if index == len(lines) - 1:
                break
            notifications.append(None)
            continue
        parsed = parse_codex_warm_child_notification(event)
        if parsed is None:
            continue
        method, params, _, identity, _ = parsed
        if method == DELEGATE_JOB_WARM_THREAD_STARTED_EVENT:
            if not record_codex_warm_thread_start(thread_starts, params.get("thread")):
                return None
            continue
        if method == DELEGATE_JOB_WARM_TURN_STARTED_EVENT and not isinstance(identity[0], str):
            return None
        notifications.append(parsed)
    return notifications, thread_starts


def identify_codex_warm_root_thread(notifications):
    """Identify the thread of the first turn start in parsed notifications."""
    for parsed in notifications:
        if parsed is None:
            continue
        method, _, _, identity, _ = parsed
        if method == DELEGATE_JOB_WARM_TURN_STARTED_EVENT:
            return identity[0]
    return None


def codex_warm_completed_message_text(params):
    """Return text from a completed agent message, if its shape is valid."""
    item = params.get("item") or {}
    if isinstance(item, dict) and item.get("type") == DELEGATE_JOB_WARM_MESSAGE_TYPE \
            and isinstance(item.get("text"), str):
        return item["text"]
    return None


def codex_warm_updated_token_usage(params):
    """Return total token counts from a shaped usage update, if present."""
    token_usage = params.get("tokenUsage") or {}
    total = token_usage.get("total") or {} if isinstance(token_usage, dict) else {}
    if isinstance(total, dict):
        return total.get("inputTokens"), total.get("outputTokens")
    return None


def apply_codex_warm_root_notification(state, parsed):
    """Apply one root notification to the current turn's evidence."""
    method, params, turn, identity, conflicting_ids = parsed
    if conflicting_ids:
        state["started"] = state["completed"] = None
        return
    if method == DELEGATE_JOB_WARM_TURN_STARTED_EVENT:
        state.update(started=identity, completed=None, texts=[], usage=(None, None), invalid_open_turn=False)
    elif method == DELEGATE_JOB_WARM_ITEM_COMPLETED_EVENT and identity == state["started"]:
        message = codex_warm_completed_message_text(params)
        if message is not None:
            state["texts"].append(message)
    elif method == DELEGATE_JOB_WARM_TURN_COMPLETED_EVENT:
        state["completed"] = identity if identity == state["started"] and isinstance(turn, dict) \
            and turn.get("status") == DELEGATE_JOB_WARM_COMPLETED_STATUS else None
    elif method == DELEGATE_JOB_WARM_USAGE_EVENT and state["started"]:
        updated_usage = codex_warm_updated_token_usage(params)
        if updated_usage is not None:
            state["usage"] = updated_usage


def collect_codex_warm_root_last_turn(notifications, root_thread):
    """Collect the last root turn's messages, usage and completion state in stream order."""
    state = {"started": None, "completed": None, "texts": [],
             "usage": (None, None), "invalid_open_turn": False}
    for parsed in notifications:
        if parsed is None:
            state["completed"] = None
            if state["started"]:
                state["invalid_open_turn"] = True
            continue
        _, _, _, identity, _ = parsed
        if identity[0] != root_thread:
            continue
        apply_codex_warm_root_notification(state, parsed)
    return (state["started"], state["completed"], state["texts"], state["usage"],
            state["invalid_open_turn"])


def read_codex_warm_child_completion(stdout):
    """Recover a complete root turn from newline-delimited warm notifications."""
    parsed = parse_codex_warm_completion_lines(stdout)
    if parsed is None:
        return None
    notifications, thread_starts = parsed
    root_thread = identify_codex_warm_root_thread(notifications)
    if root_thread is None:
        return None
    started, completed, texts, usage, invalid_open_turn = collect_codex_warm_root_last_turn(
        notifications, root_thread)
    text = "".join(texts).strip()
    if (invalid_open_turn or completed != started or not text
            or not codex_warm_root_turn_is_proven(thread_starts, root_thread, started, text)):
        return None
    return {"text": text, "thread": started[0], "in_tok": usage[0], "out_tok": usage[1]}


def promote_lost_delegate_job_from_child_completion(row, recovered):
    """Supersede an inferred loss with the codex child's own captured completion; otherwise change nothing.

    The detached owner can die while its codex child finishes the turn and writes the final message itself
    (`--output-last-message` into result.txt). That pair is captured evidence, so it outranks the inferred
    `lost`. A completion this function already terminalized is finished again on the next recovery, so a crash
    between the journal and the job row cannot strand the job as lost.
    """
    from .codex_daemon import codex_event_stream_usage
    from .execution_journal import (EXECUTION_INFERENTIAL_AUTHORITY,
                                    durable_execution_payload_paths,
                                    parse_execution_codex_thread, terminalize_durable_execution)
    lost, success = (DELEGATE_JOB_JOURNAL_STATES[DELEGATE_JOB_LOST_STATE],
                     DELEGATE_JOB_JOURNAL_STATES[DELEGATE_JOB_DONE_STATE])
    inferred_loss = (recovered.get("state") == lost
                     and recovered.get("terminal_authority") == EXECUTION_INFERENTIAL_AUTHORITY
                     and _delegate_job_executor_proven_gone(recovered))
    promoted_unfinished = (recovered.get("state") == success
                           and row["state"] in (DELEGATE_JOB_RUNNING_STATE, DELEGATE_JOB_LOST_STATE)
                           and recovered.get("terminal_reason") == DELEGATE_JOB_CHILD_COMPLETION_REASON
                           and _delegate_job_executor_proven_gone(recovered))
    # result_source is set only when the result came from the envelope rather than the child's own result.txt.
    if (dict(row).get("provider") != DELEGATE_JOB_CHILD_COMPLETION_PROVIDER or not (inferred_loss or promoted_unfinished)
            or recovered.get("result_source")):
        return False
    warm = read_codex_warm_child_completion(recovered.get("stdout"))
    cold = recovered.get("result") and read_codex_child_turn_completion(recovered.get("stdout"))
    if not warm and not cold:
        return False
    result_text = warm["text"] if warm else recovered["result"]
    worktree = recover_delegate_worktree_capture_serialized(
        durable_execution_payload_paths(row["execution_id"])["envelope"])
    if inferred_loss:
        terminal = terminalize_durable_execution(
            row["execution_id"], success, expected_state=lost, result=result_text,
            terminal_reason=DELEGATE_JOB_CHILD_COMPLETION_REASON)
        if terminal["state"] != success:
            return False
    input_tokens, output_tokens = (warm["in_tok"], warm["out_tok"]) if warm else codex_event_stream_usage(recovered["stdout"])
    payload = {"status": DELEGATE_JOB_CHILD_COMPLETION_STATUS,
               "execution": {"text": result_text,
                             "thread": warm["thread"] if warm else parse_execution_codex_thread(recovered["stdout"]),
                             "in_tok": input_tokens, "out_tok": output_tokens, "exit_code": None,
                             AgentTurn.COMPLETION_FIELD: AgentTurn.COMPLETED,
                             "worktree": worktree},
               "changed_files": worktree.get("changed_files"),
               "receipt": {"status": DELEGATE_JOB_RECEIPT_UNAVAILABLE_STATUS,
                           "reason": DELEGATE_JOB_CHILD_COMPLETION_RECEIPT_NOTE},
               "recovery": {"terminal_reason": DELEGATE_JOB_CHILD_COMPLETION_REASON,
                            "receipt": DELEGATE_JOB_CHILD_COMPLETION_RECEIPT_NOTE}}
    finish_delegate_job(row["job_id"], state=DELEGATE_JOB_DONE_STATE, result_payload=payload,
                        terminal_reason=DELEGATE_JOB_CHILD_COMPLETION_REASON)
    return True


def recover_delegate_worktree_capture_serialized(envelope_path):
    """Capture a lost owner's retained worktree at most once, serialized across every recovering process.

    The observer, job reads, ``--collect`` polls and lifecycle maintenance all reach recovery, often at
    once. The sidecar is re-read under an exclusive per-sidecar lock, so whoever arrives second finds the
    first capture (an empty one included) and runs no git.
    """
    from .delegate_worktrees import (delegate_worktree_metadata_path, read_delegate_worktree_details,
                                     recover_retained_delegate_worktree_patch, write_delegate_worktree_details)
    sidecar = delegate_worktree_metadata_path(envelope_path)
    if not sidecar.exists():
        return {}
    lock_path = Path(os.fspath(sidecar) + DELEGATE_JOB_WORKTREE_RECOVERY_LOCK_SUFFIX)
    with lock_path.open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        metadata = read_delegate_worktree_details(envelope_path).get("worktree", {})
        captured_before = metadata.get("patch") is not None
        recover_retained_delegate_worktree_patch(metadata)
        if not captured_before and metadata.get("patch") is not None:
            write_delegate_worktree_details(envelope_path, metadata)
        return metadata


def _delegate_job_row(job_id):
    try:
        with _open_delegate_jobs_readonly_connection() as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute("SELECT * FROM delegate_jobs WHERE job_id=?", (job_id,)).fetchone()
    except sqlite3.OperationalError as error:
        if not delegate_jobs_database_path().exists():
            return None
        raise DelegateJobStoreUnreadable(job_id) from error


def _delegate_job_workspace_details(row):
    from .delegate_execution_record_store import delegate_record_member_exists, read_delegate_record_text
    from .delegate_worktrees import DELEGATE_WORKTREE_METADATA_FILENAME
    from .execution_journal import durable_execution_payload_paths
    if not row["execution_id"]:
        return {}
    directory = durable_execution_payload_paths(row["execution_id"])["envelope"].parent
    if not delegate_record_member_exists(directory, DELEGATE_WORKTREE_METADATA_FILENAME):
        return {}
    return {"worktree": json.loads(read_delegate_record_text(directory, DELEGATE_WORKTREE_METADATA_FILENAME))}


def _delegate_running_within_handoff_window(updated_ts):
    """Bound the launch hand-off window: only inside it may a young row lack worker evidence."""
    updated = datetime.datetime.fromisoformat(updated_ts)
    timeout_s = float(config._cfg_get(
        "delegate", "agentic_timeout_s", DELEGATE_JOB_DEFAULT_CODEX_TIMEOUT_S)
        or DELEGATE_JOB_DEFAULT_CODEX_TIMEOUT_S)
    handoff_window = datetime.timedelta(seconds=timeout_s + DELEGATE_JOB_STALENESS_MARGIN_S)
    return datetime.datetime.now(datetime.timezone.utc) - updated <= handoff_window


def _delegate_execution_record_or_none(execution_id):
    """Read the durable execution record as persisted, without settling it; None when unreadable."""
    if not execution_id:
        return None
    try:
        from .delegate_execution_record_store import read_delegate_record_text
        from .execution_journal import (
            EXECUTION_STATE_FILENAME, _durable_execution_directory, _locked_durable_execution)
        directory = _durable_execution_directory(execution_id)
        if not directory.is_dir():
            # A compacted record has no lock file left; read its archive member directly.
            return json.loads(read_delegate_record_text(directory, EXECUTION_STATE_FILENAME))
        with _locked_durable_execution(execution_id):
            return json.loads(read_delegate_record_text(directory, EXECUTION_STATE_FILENAME))
    except Exception as error:
        config.warn_once(f"[spendguard] delegate_jobs: execution record {execution_id} unreadable; "
                         f"executor liveness is indeterminate: {type(error).__name__}: {error}")
        return None


def _delegate_job_executor_proven_alive(execution):
    """Require a recorded executor identity observed alive at its recorded birth time."""
    from .execution_journal import durable_execution_worker_handoff_alive
    from .owner_liveness import OWNER_LIVENESS_ALIVE, classify_recorded_owner_liveness
    if durable_execution_worker_handoff_alive(execution):
        return True
    return any(classify_recorded_owner_liveness(
        execution.get(f"{prefix}_pid"), execution.get(f"{prefix}_birth"),
        execution.get(f"{prefix}_psutil_version")) == OWNER_LIVENESS_ALIVE
        for prefix in ("owner", "child", "worker") if execution.get(f"{prefix}_pid"))


def _delegate_running_status_projection(row, record):
    """Decide a stored-running row's reported state from executor-liveness evidence.

    A proven-live executor (same pid, same recorded birth) reports running however
    old the row is; the job's own applied deadline is enforced by the worker, not
    guessed by the reader. A proven-gone executor with no terminal record reports
    the restart reason. Anything undetermined stays running only inside the bounded
    launch hand-off window and is a named indeterminate status past it — a reported
    status never comes from the age of a timestamp alone.
    """
    if record is not None:
        if record.get("broker_worker_state") == "failed":
            return {"state": DELEGATE_JOB_FAILED_STATE,
                    "terminal_reason": DELEGATE_EXECUTION_POST_ADMISSION_FAILED,
                    "error": record.get("broker_worker_error")}
        if _delegate_job_executor_proven_alive(record):
            return {"state": DELEGATE_JOB_RUNNING_STATE, "terminal_reason": None}
        if _delegate_job_executor_proven_gone(record):
            return {"state": DELEGATE_JOB_FAILED_STATE, "terminal_reason": DELEGATE_JOB_RESTART_REASON}
    if _delegate_running_within_handoff_window(row["updated_ts"]):
        return {"state": DELEGATE_JOB_RUNNING_STATE, "terminal_reason": None}
    return {"state": DELEGATE_JOB_INDETERMINATE_STATE,
            "terminal_reason": DELEGATE_JOB_EXECUTOR_LIVENESS_UNKNOWN_REASON}


def _delegate_running_row_evidence(row):
    """Settle terminal journal evidence, then project a stored-running row's reported state.

    Returns (row, projection): row is the freshest stored row, and projection is
    None once the row itself no longer reads running.
    """
    record = _delegate_execution_record_or_none(row["execution_id"])
    if record is not None and record.get("state") != DELEGATE_JOB_RUNNING_STATE:
        recover_delegate_job_execution(row["job_id"])
        row = _delegate_job_row(row["job_id"])
        if row["state"] != DELEGATE_JOB_RUNNING_STATE:
            return row, None
        record = _delegate_execution_record_or_none(row["execution_id"])
    projection = _delegate_running_status_projection(row, record)
    if record is not None and record.get("broker_transport_reattach_count"):
        projection.update(transport_reattaching=record.get("broker_worker_state") is None,
                          transport_reattach_count=record["broker_transport_reattach_count"],
                          transport_last_error=record.get("broker_transport_last_error"))
    return row, projection


def read_delegate_job(job_id):
    """Read job status from durable evidence, projecting running rows without mutating history."""
    try:
        row = _delegate_job_row(job_id)
    except DelegateJobStoreUnreadable:
        print(f"[spendguard] delegate_jobs.read_delegate_job: store unreadable while looking for job "
              f"{job_id}; state is indeterminate", file=sys.stderr, flush=True)
        return {"state": DELEGATE_JOB_INDETERMINATE_STATE, "status": DELEGATE_JOB_INDETERMINATE_STATE,
                "job_id": job_id, "terminal_reason": DELEGATE_JOB_STORE_UNREADABLE_REASON}
    if row is None:
        return {"error": "not-found", "job_id": job_id}
    projection = None
    if row["state"] == DELEGATE_JOB_RUNNING_STATE:
        row, projection = _delegate_running_row_evidence(row)
    elif row["state"] == DELEGATE_JOB_DONE_STATE and row["result_payload"] is None and row["execution_id"]:
        recover_delegate_job_execution(job_id)
        row = _delegate_job_row(job_id)
    result = dict(row)
    if result["state"] == DELEGATE_JOB_DONE_STATE and not _complete_recovered_delegate_job_result(
            _read_delegate_job_stored_payload(row)):
        result["state"] = DELEGATE_JOB_LOST_STATE
        result["terminal_reason"] = DELEGATE_JOB_RESULT_UNRECOVERABLE_REASON
    result.update(_delegate_job_workspace_details(row))
    if row["execution_id"]:
        from .delegate_phase_evidence import summarize_delegate_phase_evidence
        from .execution_journal import durable_execution_payload_paths
        phases = summarize_delegate_phase_evidence(
            durable_execution_payload_paths(row["execution_id"])["stdout"], row["codex_thread_id"])
        if phases is not None:
            result["phase_timings"] = phases
    result.pop("result_payload", None)
    result["dirty_before"] = json.loads(result["dirty_before"])
    if projection is not None:
        result.update(projection)
    result["status"] = result["state"]
    return result


def read_delegate_job_result(job_id):
    """Return the complete authoritative terminal payload for one job."""
    try:
        row = _delegate_job_row(job_id)
    except DelegateJobStoreUnreadable:
        print(f"[spendguard] delegate_jobs.read_delegate_job_result: store unreadable while looking for job "
              f"{job_id}; status is indeterminate", file=sys.stderr, flush=True)
        return {"state": DELEGATE_JOB_INDETERMINATE_STATE, "status": DELEGATE_JOB_INDETERMINATE_STATE,
                "job_id": job_id, "terminal_reason": DELEGATE_JOB_STORE_UNREADABLE_REASON}
    if row is None:
        return {"error": "not-found", "job_id": job_id}
    projection = None
    if row["state"] == DELEGATE_JOB_RUNNING_STATE:
        row, projection = _delegate_running_row_evidence(row)
    elif row["state"] == DELEGATE_JOB_DONE_STATE and row["result_payload"] is None and row["execution_id"]:
        recover_delegate_job_execution(job_id)
        row = _delegate_job_row(job_id)
    payload = _read_delegate_job_stored_payload(row)
    if row["state"] == DELEGATE_JOB_DONE_STATE and not _complete_recovered_delegate_job_result(payload):
        return {"state": DELEGATE_JOB_LOST_STATE, "status": DELEGATE_JOB_LOST_STATE, "job_id": job_id,
                "terminal_reason": DELEGATE_JOB_RESULT_UNRECOVERABLE_REASON,
                **_delegate_job_workspace_details(row)}
    if row["state"] == DELEGATE_JOB_RUNNING_STATE:
        if projection is None:
            projection = _delegate_running_status_projection(
                row, _delegate_execution_record_or_none(row["execution_id"]))
        return {**projection, "status": projection["state"], "job_id": job_id}
    if row["result_payload"] is not None:
        if isinstance(payload, dict):
            final = {**payload, **_delegate_job_workspace_details(row), "state": row["state"]}
            if row["state"] != DELEGATE_JOB_DONE_STATE:
                final["terminal_reason"] = row["terminal_reason"] or payload.get("reason")
            return final
        return {"state": row["state"], "status": row["state"], "job_id": job_id,
                "terminal_reason": row["terminal_reason"], "error": row["error"],
                "result": payload, **_delegate_job_workspace_details(row)}
    return {"state": row["state"], "status": row["state"], "job_id": job_id,
            "terminal_reason": row["terminal_reason"], "error": row["error"],
            **_delegate_job_workspace_details(row)}


def _read_delegate_job_stored_payload(row):
    if row["result_payload"] is None:
        return None
    payload = json.loads(row["result_payload"])
    if isinstance(payload, dict) and payload.get("kind") == DELEGATE_JOB_ARCHIVE_POINTER_KIND:
        with gzip.open(Path(payload["path"]), "rt", encoding="utf-8") as archive_stream:
            payload = json.load(archive_stream)
    return payload


def wait_for_delegate_job(job_id, timeout=None):
    """Block on the durable terminal signal, returning the last observed status on deadline.

    The database and journal are the notification channel across process exits;
    no caller-owned thread or pipe is needed to observe completion. Running and
    indeterminate statuses are both waited through; the deadline return names
    what it was waiting on.
    """
    if timeout is not None and timeout < 0:
        raise ValueError("delegate wait timeout must be nonnegative")
    deadline = None if timeout is None else time.monotonic() + timeout
    interval = float(config._cfg_get("delegate", "wait_poll_s", DELEGATE_JOB_WAIT_POLL_DEFAULT_S))
    if interval <= 0:
        raise ValueError("delegate.wait_poll_s must be positive")
    while True:
        status = read_delegate_job(job_id)
        observed = status.get("state")
        if observed not in (DELEGATE_JOB_RUNNING_STATE, DELEGATE_JOB_INDETERMINATE_STATE):
            return read_delegate_job_result(job_id) if observed in DELEGATE_JOB_TERMINAL_STATES else status
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            return {**read_delegate_job_result(job_id), "wait_timed_out": True,
                    "waiting_on": {"state": observed, "terminal_reason": status.get("terminal_reason")}}
        time.sleep(interval if remaining is None else min(interval, remaining))


def cancel_delegate_job(job_id, force=False):
    """Cancel only identity-verified processes owned by this governed dispatch.

    Claim the journal terminal before signalling so executor/observer races cannot
    overwrite an operator cancellation. A shared MCP host is never signalled.
    """
    import psutil
    from . import execution_journal
    status = read_delegate_job(job_id)
    if status.get("state") != DELEGATE_JOB_RUNNING_STATE:
        return read_delegate_job_result(job_id) if status.get("state") in DELEGATE_JOB_TERMINAL_STATES else status
    execution_id = status.get("execution_id")
    if not execution_id:
        return {**status, "error": "delegate cancellation requires durable process identity"}
    execution = execution_journal.recover_durable_execution(execution_id)
    if execution["state"] != DELEGATE_JOB_RUNNING_STATE:
        return read_delegate_job_result(job_id)
    worker_pid, worker_birth = execution.get("worker_pid"), execution.get("worker_birth")
    worker_psutil_version = execution.get("worker_psutil_version")
    worker_process_group = None
    worker_group_proven_empty = False
    if worker_pid is not None:
        try:
            from .owner_liveness import OWNER_LIVENESS_ALIVE, classify_recorded_owner_liveness
            worker = psutil.Process(worker_pid)
            # Signal only an identity-CONFIRMED worker: a recycled pid (same-version create_time
            # drift) or an unverifiable identity (psutil-version skew, so create_time is not
            # comparable) must never be signalled — refusing a cancel is recoverable; killing the
            # wrong process is not.
            if classify_recorded_owner_liveness(
                    worker_pid, worker_birth, worker_psutil_version, psutil) != OWNER_LIVENESS_ALIVE:
                config.warn_once(
                    f"[spendguard] delegate cancel: refusing to signal worker {worker_pid} because its process "
                    "identity could not be confirmed as the governed worker")
                return {**status, "error": "delegate termination unconfirmed"}
            if worker.status() != psutil.STATUS_ZOMBIE:
                observed_process_group = observed_process_group_id(worker_pid)
                if observed_process_group == worker_pid:
                    worker_process_group = observed_process_group
                else:
                    config.warn_once(
                        f"[spendguard] delegate cancel: refusing to signal worker {worker_pid} because its process "
                        f"group is {observed_process_group}, not its owned session group")
                    return {**status, "error": "delegate termination unconfirmed"}
            else:
                raise psutil.NoSuchProcess(worker_pid)
        except (psutil.NoSuchProcess, ProcessLookupError):
            try:
                if owned_process_group_alive(worker_pid):
                    worker_process_group = worker_pid
                else:
                    worker_group_proven_empty = True
            except ProcessLookupError:
                worker_group_proven_empty = True
            except PermissionError as error:
                config.warn_once(
                    f"[spendguard] delegate cancel: cannot confirm orphaned process group {worker_pid} is empty "
                    f"because its liveness probe was denied: {error}")
                return {**status, "error": "delegate termination unconfirmed"}
            except OSError as error:
                return {**status, "error": f"delegate worker identity verification failed: {error}"}
        except (psutil.Error, OSError) as error:
            return {**status, "error": f"delegate worker identity verification failed: {error}"}
    if worker_process_group is None and not worker_group_proven_empty:
        return {**status, "error": "delegate process identity is not yet available; retry cancellation"}
    if worker_group_proven_empty:
        return read_delegate_job_result(job_id)
    claim = execution_journal.claim_durable_execution_cancellation(execution_id)
    if claim.get("cas_conflict"):
        return {**read_delegate_job(job_id), "cas_conflict": claim["cas_conflict"]}
    grace = float(config._cfg_get("delegate", "cancel_grace_s", DELEGATE_JOB_CANCEL_GRACE_DEFAULT_S))
    poll_interval = float(config._cfg_get(
        "delegate", "cancel_group_poll_s", DELEGATE_JOB_CANCEL_GROUP_POLL_DEFAULT_S))
    group_reaped = reap_process_group_bounded(
        worker_process_group, terminate_grace_s=grace, force_kill_grace_s=grace,
        poll_interval_s=poll_interval, warning_context=DELEGATE_JOB_CANCEL_GROUP_WARNING_CONTEXT,
        emit_warning=config.warn_once, force_immediately=force, require_signal=True)
    if not group_reaped:
        if not owned_process_group_alive(worker_process_group):
            terminal = execution_journal.terminalize_durable_execution(
                execution_id, DELEGATE_JOB_LOST_STATE, expected_state=execution_journal.EXECUTION_CANCELLING_STATE,
                terminal_reason="process-group-vanished-before-signal")
            if terminal.get("cas_conflict"):
                return {**read_delegate_job(job_id), "cas_conflict": terminal["cas_conflict"]}
            finish_delegate_job(job_id, state=DELEGATE_JOB_LOST_STATE,
                                terminal_reason=terminal.get("terminal_reason"))
            return read_delegate_job_result(job_id)
        released = execution_journal.release_durable_execution_cancellation(execution_id, claim)
        return {**status, "error": "delegate termination unconfirmed",
                **({"cas_conflict": released["cas_conflict"]} if released.get("cas_conflict") else {})}
    terminal = execution_journal.terminalize_durable_execution(
        execution_id, DELEGATE_JOB_KILLED_STATE, expected_state=execution_journal.EXECUTION_CANCELLING_STATE,
        terminal_reason=DELEGATE_JOB_CANCEL_REASON)
    if terminal.get("cas_conflict"):
        return {**read_delegate_job(job_id), "cas_conflict": terminal["cas_conflict"]}
    if terminal["state"] != DELEGATE_JOB_KILLED_STATE:
        return read_delegate_job_result(job_id)
    finish_delegate_job(job_id, state=DELEGATE_JOB_KILLED_STATE, terminal_reason=DELEGATE_JOB_CANCEL_REASON)
    return read_delegate_job_result(job_id)


def find_inflight_delegate_job(task_fingerprint, cwd):
    """Find the oldest identical running job for exactly-once submit behavior."""
    try:
        with _open_delegate_jobs_readonly_connection() as connection:
            row = connection.execute(
                "SELECT job_id FROM delegate_jobs WHERE task_fingerprint=? AND cwd=? AND state=? "
                "ORDER BY created_ts LIMIT 1",
                (task_fingerprint, os.fspath(cwd), DELEGATE_JOB_RUNNING_STATE)).fetchone()
        if row:
            status = read_delegate_job(row[0])
            if status.get("state") == DELEGATE_JOB_INDETERMINATE_STATE:
                raise DelegateJobStoreUnreadable(row[0])
            if status.get("state") == DELEGATE_JOB_RUNNING_STATE:
                return row[0]
    except sqlite3.OperationalError as error:
        if not delegate_jobs_database_path().exists():
            return None
        raise DelegateJobStoreUnreadable(task_fingerprint) from error
    return None


def prune_delegate_jobs(retention_s=None):
    """Expire terminal history and its archives under the configured window."""
    retention_s = float(config._cfg_get("delegate", "jobs_retention_s", DELEGATE_JOBS_RETENTION_S)
                        if retention_s is None else retention_s)
    if retention_s < 0:
        raise ValueError("delegate.jobs_retention_s must be nonnegative")
    cutoff = (datetime.datetime.now(datetime.timezone.utc)
              - datetime.timedelta(seconds=retention_s)).isoformat()
    placeholders = ",".join("?" for _ in DELEGATE_JOB_TERMINAL_STATES)
    with _open_delegate_jobs_connection() as connection:
        connection.execute("UPDATE delegate_jobs SET state=state WHERE 0")
        expired = connection.execute(
            f"SELECT job_id,payload_archive_path FROM delegate_jobs WHERE state IN ({placeholders}) "
            "AND updated_ts<?", (*DELEGATE_JOB_TERMINAL_STATES, cutoff)).fetchall()
        for job_id, archive_path in expired:
            connection.execute("DELETE FROM delegate_jobs WHERE job_id=?", (job_id,))
    for job_id, archive_path in expired:
        if archive_path:
            Path(archive_path).unlink(missing_ok=True)
    vacuum = _vacuum_delegate_job_free_pages()
    return {"identity_rows_deleted": len(expired), "retention_s": retention_s, "vacuum": vacuum}


def _delegate_payload_archive_directory():
    configured = config._cfg_get("delegate_jobs", "payload_archive_dir", None)
    directory = Path(configured).expanduser() if configured else config.HOME / DELEGATE_JOB_ARCHIVE_DIRECTORY_NAME
    return directory if directory.is_absolute() else config.HOME / directory


def _archive_delegate_job_payload(job_id, payload_bytes):
    """Durably archive the whole serialized result using the existing pointer format."""
    archive_path = _delegate_payload_archive_directory() / f"{job_id}.json.gz"
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = archive_path.with_suffix(archive_path.suffix + ".tmp")
    with temporary_path.open("wb") as raw_stream:
        with gzip.GzipFile(fileobj=raw_stream, mode="wb") as archive_stream:
            archive_stream.write(payload_bytes)
        raw_stream.flush()
        os.fsync(raw_stream.fileno())
    temporary_path.replace(archive_path)
    with gzip.open(archive_path, "rt", encoding="utf-8") as verification_stream:
        json.load(verification_stream)
    directory_fd = os.open(archive_path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return json.dumps({"kind": DELEGATE_JOB_ARCHIVE_POINTER_KIND,
                       "path": os.fspath(archive_path)}), os.fspath(archive_path)


def _vacuum_delegate_job_free_pages():
    """Reclaim actual free pages when configured benefit and disk headroom permit."""
    settings = _delegate_jobs_maintenance_settings()
    with _open_delegate_jobs_connection() as connection:
        free_bytes = (connection.execute("PRAGMA freelist_count").fetchone()[0]
                      * connection.execute("PRAGMA page_size").fetchone()[0])
        if free_bytes <= settings["vacuum_min_freed_bytes"]:
            return "below-configured-benefit-threshold"
        database_path = delegate_jobs_database_path()
        if shutil.disk_usage(database_path.parent).free < database_path.stat().st_size + config.disk_guard_floor_bytes():
            return "skipped-insufficient-disk-headroom"
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("VACUUM")
    return "completed"


def _delegate_jobs_maintenance_settings():
    settings = {
        "stale_running_grace_s": float(config._cfg_get(
            "delegate_jobs", "stale_running_grace_s", DELEGATE_JOB_DEFAULT_STALE_RUNNING_GRACE_S)),
        "orphan_running_grace_s": float(config._cfg_get(
            "delegate_jobs", "orphan_running_grace_s", DELEGATE_JOB_DEFAULT_ORPHAN_RUNNING_GRACE_S)),
        "payload_retention_days": float(config._cfg_get(
            "delegate_jobs", "payload_retention_days", DELEGATE_JOB_DEFAULT_PAYLOAD_RETENTION_DAYS)),
        "batch_size": int(config._cfg_get(
            "delegate_jobs", "maintenance_batch_size", DELEGATE_JOB_DEFAULT_MAINTENANCE_BATCH_SIZE)),
        "vacuum_min_freed_bytes": int(config._cfg_get(
            "delegate_jobs", "vacuum_min_freed_bytes", DELEGATE_JOB_DEFAULT_VACUUM_MIN_FREED_BYTES)),
    }
    if any(value < 0 for value in settings.values()) or settings["batch_size"] < 1:
        raise ValueError("delegate_jobs maintenance settings must be nonnegative and batch size positive")
    return settings


def maintain_delegate_job_lifecycle(*, execute=False, reap_running=True, retain_payloads=True, now=None):
    """Plan or apply bounded reaping and lossless payload archiving for delegate jobs."""
    from .execution_journal import recover_durable_execution
    from spendguard.store.spend_search.ledger_read_accessors import resolve_normalize_ledger_time_bound as normalize_ledger_time_bound, resolve_bind_ledger_time_bound as bind_ledger_time_bound

    clock = normalize_ledger_time_bound(now if now not in (None, "") else datetime.datetime.now(datetime.timezone.utc), "now", "<=")
    current = datetime.datetime.fromisoformat(bind_ledger_time_bound(clock, precision="fractional"))
    current = current.replace(tzinfo=current.tzinfo or datetime.timezone.utc)
    current = current.astimezone(datetime.timezone.utc)
    written_clock = bind_ledger_time_bound(normalize_ledger_time_bound(current, "now", "<="))
    settings = _delegate_jobs_maintenance_settings()
    report = {"mode": "execute" if execute else "dry-run", "reclaimed": [], "recovered": [], "archived": [],
              "skipped": [], "errors": [], "checkpoint": False, "vacuum": "not-needed",
              "reclaimable_payload_bytes": 0, "reap_eligible_total": 0,
              "reap_limit_reached": False, "archive_eligible_total": 0,
              "archive_limit_reached": False, "archive_remaining": 0,
              "more_work_remaining": False}
    dead_owner_execution_job_ids = []
    with _open_delegate_jobs_connection() as connection:
        connection.row_factory = sqlite3.Row
        if reap_running:
            cutoff = bind_ledger_time_bound(normalize_ledger_time_bound(current - datetime.timedelta(seconds=settings["stale_running_grace_s"]), "now", "<"))
            orphan_cutoff = bind_ledger_time_bound(normalize_ledger_time_bound(current - datetime.timedelta(
                seconds=settings["orphan_running_grace_s"]), "now", ">="))
            report["reap_eligible_total"] = connection.execute(
                "SELECT COUNT(*) FROM delegate_jobs WHERE state=? AND updated_ts<?",
                (DELEGATE_JOB_RUNNING_STATE, cutoff)).fetchone()[0]
            candidates = connection.execute(
                "SELECT * FROM delegate_jobs WHERE state=? AND updated_ts<? ORDER BY updated_ts LIMIT ?",
                (DELEGATE_JOB_RUNNING_STATE, cutoff, settings["batch_size"])).fetchall()
            report["reap_limit_reached"] = len(candidates) == settings["batch_size"]
            for row in candidates:
                if row["owning_host"] != socket.gethostname():
                    report["skipped"].append(row["job_id"])
                    continue
                if not row["execution_id"]:
                    # Creation persists the execution identity before inserting the job.
                    # An ID-less row has no valid launch path; retain the orphan grace for
                    # older or incomplete rows, then settle it only while the ID is still absent.
                    if row["updated_ts"] >= orphan_cutoff:
                        report["skipped"].append(row["job_id"])
                        continue
                    if not execute:
                        report["reclaimed"].append(row["job_id"])
                        continue
                    updated = connection.execute(
                        "UPDATE delegate_jobs SET state=?,updated_ts=?,terminal_reason=? "
                        "WHERE job_id=? AND state=? AND (execution_id IS NULL OR execution_id='')",
                        (DELEGATE_JOB_RECLAIMED_STATE, written_clock, DELEGATE_JOB_ORPHAN_REASON,
                         row["job_id"], DELEGATE_JOB_RUNNING_STATE))
                    if updated.rowcount == 1:
                        report["reclaimed"].append(row["job_id"])
                    else:
                        report["errors"].append(f"{row['job_id']}: orphan state CAS conflict")
                    continue
                try:
                    execution = recover_durable_execution(row["execution_id"])
                except Exception as error:
                    report["errors"].append(f"{row['job_id']}: liveness unavailable: {error}")
                    continue
                if execution.get("state") == "cancelling":
                    report["skipped"].append(row["job_id"])
                    continue
                if not _delegate_job_executor_proven_gone(execution):
                    report["skipped"].append(row["job_id"])
                    continue
                if not execute:
                    report["reclaimed"].append(row["job_id"])
                    continue
                dead_owner_execution_job_ids.append(row["job_id"])
    for job_id in dead_owner_execution_job_ids:
        try:
            recover_delegate_job_execution(job_id)
            recovered_row = _delegate_job_row(job_id)
        except Exception as error:
            report["errors"].append(f"{job_id}: recovery unavailable: {error}")
            continue
        if recovered_row["state"] != DELEGATE_JOB_RUNNING_STATE:
            report["recovered"].append(job_id)
            continue
        with _open_delegate_jobs_connection() as connection:
            updated = connection.execute(
                "UPDATE delegate_jobs SET state=?,updated_ts=?,terminal_reason=? "
                "WHERE job_id=? AND state=?",
                (DELEGATE_JOB_RECLAIMED_STATE, written_clock, DELEGATE_JOB_RECLAIM_REASON,
                 job_id, DELEGATE_JOB_RUNNING_STATE))
        if updated.rowcount != 1:
            report["errors"].append(f"{job_id}: terminal state CAS conflict")
        else:
            report["reclaimed"].append(job_id)
    with _open_delegate_jobs_connection() as connection:
        connection.row_factory = sqlite3.Row
        if retain_payloads:
            cutoff = bind_ledger_time_bound(normalize_ledger_time_bound(current - datetime.timedelta(days=settings["payload_retention_days"]), "now", "<"))
            placeholders = ",".join("?" for _ in DELEGATE_JOB_TERMINAL_STATES)
            report["archive_eligible_total"] = connection.execute(
                f"SELECT COUNT(*) FROM delegate_jobs WHERE state IN ({placeholders}) "
                "AND updated_ts<? AND result_payload IS NOT NULL AND payload_archive_path IS NULL",
                (*DELEGATE_JOB_TERMINAL_STATES, cutoff)).fetchone()[0]
            candidates = connection.execute(
                f"SELECT job_id,result_payload FROM delegate_jobs WHERE state IN ({placeholders}) "
                "AND updated_ts<? AND result_payload IS NOT NULL AND payload_archive_path IS NULL "
                "ORDER BY updated_ts LIMIT ?",
                (*DELEGATE_JOB_TERMINAL_STATES, cutoff, settings["batch_size"])).fetchall()
            report["archive_limit_reached"] = len(candidates) == settings["batch_size"]
            report["archive_remaining"] = max(0, report["archive_eligible_total"] - len(candidates))
            for row in candidates:
                payload_bytes = row["result_payload"].encode("utf-8")
                report["reclaimable_payload_bytes"] += len(payload_bytes)
                archive_path = _delegate_payload_archive_directory() / f"{row['job_id']}.json.gz"
                report["archived"].append({"job_id": row["job_id"], "path": os.fspath(archive_path),
                                           "bytes": len(payload_bytes)})
                if not execute:
                    continue
                pointer, archive_path = _archive_delegate_job_payload(row["job_id"], payload_bytes)
                connection.execute(
                    "UPDATE delegate_jobs SET result_payload=?,payload_archive_path=? "
                    "WHERE job_id=? AND payload_archive_path IS NULL",
                    (pointer, os.fspath(archive_path), row["job_id"]))
    report["more_work_remaining"] = (
        report["reap_limit_reached"] or report["archive_limit_reached"])
    if execute:
        report["vacuum"] = _vacuum_delegate_job_free_pages()
        report["checkpoint"] = report["vacuum"] == "completed"
    return report


def record_delegate_codex_thread(thread_id, execution_id):
    """Capture session identity before a transport exception can lose its envelope."""
    if execution_id:
        with _open_delegate_jobs_connection() as connection:
            connection.execute("UPDATE delegate_jobs SET codex_thread_id=? WHERE execution_id=? "
                               "AND codex_session_reaped_at IS NULL", (thread_id, execution_id))


class CodexSessionReapingError(RuntimeError):
    """A lease cannot begin while its session is being deleted."""


def codex_lease_retry_path():
    """Use the primary durable spend retry journal for lease intents."""
    from spendguard.manage.admission import resolve_spend_event_retry_paths
    return resolve_spend_event_retry_paths()[0]


def apply_codex_session_lease_in_transaction(connection, event):
    """Apply an intent inside the caller's delegate database transaction."""
    thread_id, worker_pid = event["thread_id"], event["worker_pid"]
    if connection.execute("SELECT 1 FROM delegate_codex_session_reap_claims WHERE thread_id=?",
                          (thread_id,)).fetchone():
        raise CodexSessionReapingError(f"codex session {thread_id} is reaping")
    if event["action"] == "hold":
        reaped = connection.execute("SELECT 1 FROM delegate_jobs WHERE codex_thread_id=? "
                                    "AND codex_session_reaped_at IS NOT NULL LIMIT 1", (thread_id,)).fetchone()
        if not reaped:
            birth = event["worker_birth"]
            connection.execute("DELETE FROM delegate_codex_session_leases WHERE worker_pid=? "
                               "AND worker_birth=? AND active=0 AND thread_id!=?", (worker_pid, birth, thread_id))
            connection.execute("INSERT OR REPLACE INTO delegate_codex_session_leases "
                               "(thread_id,worker_pid,worker_birth,active,worker_psutil_version) VALUES(?,?,?,1,?)",
                               (thread_id, worker_pid, birth, event["worker_version"]))
    elif event["action"] == "release":
        connection.execute("DELETE FROM delegate_codex_session_leases WHERE thread_id=? AND worker_pid=?", (thread_id, worker_pid))
    elif event["action"] == "settle":
        settled = connection.execute(
            "UPDATE delegate_codex_session_leases SET active=0 WHERE thread_id=? AND worker_pid=?",
            (thread_id, worker_pid))
        if not settled.rowcount and not connection.execute(
                "SELECT 1 FROM delegate_codex_session_leases WHERE thread_id=?", (thread_id,)).fetchone():
            connection.execute("INSERT INTO delegate_codex_session_leases "
                               "(thread_id,worker_pid,worker_birth,active,worker_psutil_version) "
                               "VALUES(?,?,?,0,?)",
                               (thread_id, worker_pid, event.get("worker_birth", CODEX_LEASE_UNKNOWN_WORKER_BIRTH),
                                event.get("worker_version")))
    else:
        raise ValueError("unknown codex lease journal action")



def apply_codex_session_lease_event(event=None, *, ensure_schema=True, batch_events=None):
    """Apply one idempotent lease intent under the caller's spool exclusion."""
    if batch_events is not None:
        return apply_codex_session_lease_batch(batch_events)
    with _open_delegate_jobs_connection(busy_timeout_ms=CODEX_LEASE_BUSY_TIMEOUT_MS,
                                        ensure_schema=ensure_schema) as connection:
        connection.execute("BEGIN IMMEDIATE")
        apply_codex_session_lease_in_transaction(connection, event)


def apply_codex_session_lease_batch(events):
    """Apply independent intents in one transaction, isolating each failed row."""
    failures = []
    with _open_delegate_jobs_connection(busy_timeout_ms=CODEX_LEASE_BUSY_TIMEOUT_MS) as connection:
        connection.execute("BEGIN IMMEDIATE")
        for event in events:
            connection.execute(f"SAVEPOINT {CODEX_LEASE_BATCH_SAVEPOINT}")
            try:
                apply_codex_session_lease_in_transaction(connection, event)
            except Exception as error:
                connection.execute(f"ROLLBACK TO SAVEPOINT {CODEX_LEASE_BATCH_SAVEPOINT}")
                failures.append(error)
            else:
                failures.append(None)
            finally:
                connection.execute(f"RELEASE SAVEPOINT {CODEX_LEASE_BATCH_SAVEPOINT}")
    return failures


def pending_codex_lease_intent_for_thread(retry_path, thread_id):
    """Only a queued intent for this conversation constrains its later intent."""
    for pending_path in (retry_path, *config.ordered_atomic_sidecar_paths(
            retry_path, config.LEDGER_DEADLETTER_SIDE_SUFFIX)):
        try:
            with pending_path.open(encoding="utf-8", errors="surrogateescape") as journal:
                for line in journal:
                    try:
                        payload = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(payload, dict):
                        lease = payload.get("codex_session_lease")
                        if isinstance(lease, dict) and lease.get("thread_id") == thread_id:
                            return True
        except FileNotFoundError:
            # A completed sidecar can disappear after the replay commit.
            continue
    return False


def record_codex_session_lease_intent(event):
    """Apply immediately when ordered; otherwise durably queue behind prior work."""
    path = codex_lease_retry_path()
    def apply_ordered_lease_intent(retry_path):
        if not pending_codex_lease_intent_for_thread(retry_path, event["thread_id"]):
            try:
                apply_codex_session_lease_event(event, ensure_schema=False)
                return True
            except CodexSessionReapingError:
                raise
            except (Exception, config.LedgerConnectionLimitError):
                pass
        elif event["action"] == "hold":
            try:
                with _open_delegate_jobs_connection(busy_timeout_ms=CODEX_LEASE_BUSY_TIMEOUT_MS,
                                                    ensure_schema=False) as connection:
                    if connection.execute("SELECT 1 FROM delegate_codex_session_reap_claims WHERE thread_id=?",
                                          (event["thread_id"],)).fetchone():
                        raise CodexSessionReapingError(f"codex session {event['thread_id']} is reaping")
            except CodexSessionReapingError:
                raise
            except (Exception, config.LedgerConnectionLimitError):
                pass
        return False
    append_spend_deadletter_event(path, {"codex_session_lease": event}, apply_if_unqueued=apply_ordered_lease_intent)


def register_codex_session_lease(thread_id, worker_pid):
    """Keep a lease visible even when the database writer is unavailable."""
    try:
        import psutil
        event = {"action": "hold", "thread_id": thread_id, "worker_pid": worker_pid,
                 "worker_birth": psutil.Process(worker_pid).create_time(), "worker_version": psutil.__version__}
        record_codex_session_lease_intent(event)
    except CodexSessionReapingError:
        raise
    except Exception as error:
        config.warn_once(f"[spendguard] codex lease journal gap: {error}")
        raise


def settle_codex_session_lease(thread_id, worker_pid, *, release=False):
    """Apply or enqueue settlement behind all earlier lease intents."""
    try:
        record_codex_session_lease_intent({"action": "release" if release else "settle",
                                           "thread_id": thread_id, "worker_pid": worker_pid})
    except Exception as error:
        config.warn_once(f"[spendguard] codex lease journal gap: {error}")
        raise


def replay_codex_session_lease_journal():
    """Ask the ledger owner to drain the shared journal."""
    path = codex_lease_retry_path()
    from spendguard.store.money_ledger import drain_spend_deadletter_events
    return drain_spend_deadletter_events([path])


def reap_terminal_codex_sessions(now=None, *, executable=None, owner_identity_state=None, dead_identity=None):
    """Bounded completion-driven session deletion, never touching Codex databases.

    A durable identity-bound claim excludes resumes while deletion runs without
    a database transaction. Dead claim owners can be recovered on a later pass.
    """
    report = {"reaped": [], "skipped": [], "errors": []}
    try:
        replay_codex_session_lease_journal()
        settings = config.codex_session_reap_settings()
        if not settings["enabled"] or not delegate_jobs_database_path().exists():
            return report
        if not executable or owner_identity_state is None or dead_identity is None:
            return report
        import psutil
        reaper_pid = os.getpid()
        reaper_birth = psutil.Process(reaper_pid).create_time()
        reaper_version = psutil.__version__
        current = now or datetime.datetime.now(datetime.timezone.utc)
        success_cutoff = (current - datetime.timedelta(seconds=settings["success_grace_s"])).isoformat()
        failure_cutoff = (current - datetime.timedelta(seconds=settings["failure_grace_s"])).isoformat()
        terminal_placeholders = ",".join("?" for _ in DELEGATE_JOB_TERMINAL_STATES)
        eligibility = (f"state IN ({terminal_placeholders}) AND codex_thread_id IS NOT NULL "
                       "AND codex_session_reaped_at IS NULL AND "
                       "((state=? AND updated_ts<?) OR (state!=? AND updated_ts<?))")
        arguments = (*DELEGATE_JOB_TERMINAL_STATES, DELEGATE_JOB_DONE_STATE, success_cutoff,
                     DELEGATE_JOB_DONE_STATE, failure_cutoff)
        with _open_delegate_jobs_connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            claims = connection.execute(
                "SELECT thread_id,owner_pid,owner_birth,owner_psutil_version "
                "FROM delegate_codex_session_reap_claims").fetchall()
            for claimed_thread, pid, birth, version in claims:
                if owner_identity_state(pid, birth, version) == dead_identity:
                    connection.execute("DELETE FROM delegate_codex_session_reap_claims WHERE thread_id=?",
                                       (claimed_thread,))
            stale_leases = connection.execute(
                "SELECT thread_id,worker_pid,worker_birth,worker_psutil_version FROM delegate_codex_session_leases").fetchall()
            for leased_thread, worker_pid, worker_birth, worker_version in stale_leases:
                if owner_identity_state(worker_pid, worker_birth, worker_version) == dead_identity:
                    connection.execute("DELETE FROM delegate_codex_session_leases "
                                       "WHERE thread_id=? AND worker_pid=? AND worker_birth=?",
                                       (leased_thread, worker_pid, worker_birth))
            candidates = connection.execute(
                f"SELECT job_id,codex_thread_id FROM delegate_jobs WHERE {eligibility} "
                "ORDER BY updated_ts,job_id", arguments).fetchall()
        attempts = 0
        handled_threads = set()
        for job_id, thread_id in candidates:
            if attempts >= settings["max_per_pass"]:
                break
            if thread_id in handled_threads:
                continue
            handled_threads.add(thread_id)
            with ledger_evidence_persistence_scope(), locked_spend_deadletter_path(codex_lease_retry_path()) as journal_path:
                with _open_delegate_jobs_connection() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    if pending_codex_lease_intent_for_thread(journal_path, thread_id):
                        report["skipped"].append(job_id)
                        continue
                    if connection.execute("SELECT 1 FROM delegate_codex_session_reap_claims WHERE thread_id=?",
                                          (thread_id,)).fetchone():
                        report["skipped"].append(job_id)
                        continue
                    shared = connection.execute(
                        "SELECT job_id,state,updated_ts,codex_session_reaped_at FROM delegate_jobs "
                        "WHERE codex_thread_id=?", (thread_id,)).fetchall()
                    eligible = []
                    safe = True
                    for shared_id, state, terminal_at, reaped_at in shared:
                        cutoff = success_cutoff if state == DELEGATE_JOB_DONE_STATE else failure_cutoff
                        if (state not in DELEGATE_JOB_TERMINAL_STATES
                                or datetime.datetime.fromisoformat(terminal_at) >= datetime.datetime.fromisoformat(cutoff)):
                            safe = False
                        if reaped_at is None:
                            eligible.append(shared_id)
                    leases = connection.execute("SELECT worker_pid,worker_birth,worker_psutil_version FROM delegate_codex_session_leases "
                                                "WHERE thread_id=?", (thread_id,)).fetchall()
                    if (not safe or not eligible or any(
                            owner_identity_state(pid, birth, version) != dead_identity
                            for pid, birth, version in leases)):
                        report["skipped"].append(job_id)
                        continue
                    connection.execute(
                        "INSERT INTO delegate_codex_session_reap_claims VALUES(?,?,?,?)",
                        (thread_id, reaper_pid, reaper_birth, reaper_version))
                    connection.commit()
            attempts += 1
            failure_reason = None
            try:
                deleted = subprocess.run([executable, "delete", thread_id, "--force"],
                                         capture_output=True, text=True,
                                         env=config.lane_exec_env(executable),
                                         timeout=settings["delete_timeout_s"])
                expected_missing = {template.format(thread_id=thread_id)
                                    for template in CODEX_DELETE_MISSING_SESSION_TEMPLATES}
                missing = any(line.removeprefix("Error: ") in expected_missing
                              for line in (deleted.stderr or "").splitlines())
                if deleted.returncode != 0 and not missing:
                    failure_reason = f"codex delete exited {deleted.returncode}: {deleted.stderr}"
            except (OSError, subprocess.SubprocessError) as error:
                failure_reason = f"{type(error).__name__}: {error}"
            with _open_delegate_jobs_connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                removed_claim = connection.execute("DELETE FROM delegate_codex_session_reap_claims "
                                                   "WHERE thread_id=? AND owner_pid=? AND owner_birth=?",
                                                   (thread_id, reaper_pid, reaper_birth))
                if removed_claim.rowcount != 1:
                    raise RuntimeError(f"codex session reap claim lost: {thread_id}")
                if failure_reason is not None:
                    connection.execute(
                        "UPDATE delegate_jobs SET codex_session_reap_attempts=codex_session_reap_attempts+1,"
                        "codex_session_reap_failure_reason=? WHERE codex_thread_id=? "
                        "AND codex_session_reaped_at IS NULL", (failure_reason, thread_id))
                    failure_attempts = connection.execute(
                        "SELECT MAX(codex_session_reap_attempts) FROM delegate_jobs WHERE codex_thread_id=?",
                        (thread_id,)).fetchone()[0]
                    if failure_attempts >= settings["max_delete_attempts"]:
                        connection.execute(
                            "UPDATE delegate_jobs SET codex_session_reaped_at=?,codex_session_reap_failed_at=? "
                            "WHERE codex_thread_id=? AND codex_session_reaped_at IS NULL",
                            (current.isoformat(), current.isoformat(), thread_id))
                        connection.execute("DELETE FROM delegate_codex_session_leases WHERE thread_id=?", (thread_id,))
                        report["reaped"].extend(eligible)
                    report["errors"].append(f"{job_id}: {failure_reason}")
                    continue
                connection.execute("UPDATE delegate_jobs SET codex_session_reaped_at=? "
                                   "WHERE codex_thread_id=? AND codex_session_reaped_at IS NULL",
                                   (current.isoformat(), thread_id))
                connection.execute("DELETE FROM delegate_codex_session_leases WHERE thread_id=?", (thread_id,))
                report["reaped"].extend(eligible)
    except Exception as error:
        report["errors"].append(f"codex session reap: {error}")
    if report["errors"]:
        config.warn_once(f"[spendguard] codex session reap gaps: {report['errors']}")
    return report


from . import token_operations_accessors as _token_operations_accessors

_token_operations_accessors.set_record_delegate_codex_thread_resolver(record_delegate_codex_thread)
_token_operations_accessors.set_register_codex_session_lease_resolver(register_codex_session_lease)
_token_operations_accessors.set_settle_codex_session_lease_resolver(settle_codex_session_lease)
_token_operations_accessors.set_read_codex_child_last_lifecycle_event_resolver(read_codex_child_last_lifecycle_event)
_token_operations_accessors.set_reap_terminal_codex_sessions_resolver(reap_terminal_codex_sessions)
_token_operations_accessors.set__delegate_job_row_resolver(_delegate_job_row)
_token_operations_accessors.set_recover_delegate_job_execution_resolver(recover_delegate_job_execution)
_token_operations_accessors.set_DELEGATE_JOB_RUNNING_STATE_resolver(lambda: DELEGATE_JOB_RUNNING_STATE)
