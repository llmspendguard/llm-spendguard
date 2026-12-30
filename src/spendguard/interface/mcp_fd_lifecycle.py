"""Fail-closed descriptor lifecycle for the supervised HTTP daemon."""
import math
import resource
import threading
import time
from pathlib import Path

import psutil

from .. import config
from .mcp_descriptor_controls import (
    MCP_FD_CONFIG_SECTION as MCP_FD_CONFIG_SECTION,
    MCP_FD_LOG as MCP_FD_LOG,
    MCP_LEDGER_AUXILIARY_SUFFIXES as MCP_LEDGER_AUXILIARY_SUFFIXES,
    PER_CONNECTION_LEDGER_FDS as PER_CONNECTION_LEDGER_FDS,
    SHARED_LEDGER_FDS as SHARED_LEDGER_FDS,
    MCPDescriptorPressureError as MCPDescriptorPressureError,
    enforce_mcp_descriptor_headroom as enforce_mcp_descriptor_headroom,
    raise_mcp_descriptor_soft_limit as raise_mcp_descriptor_soft_limit,
    mcp_descriptor_policy as mcp_descriptor_policy,
    evaluate_mcp_descriptor_samples,
)

MCP_DEADLETTER_DRAIN_DEFAULT_S = 60.0
_mcp_next_deadletter_drain_at = 0.0
_mcp_deadletter_worker = None
_mcp_deadletter_schedule_lock = threading.Lock()
_mcp_deadletter_stop = threading.Event()   # cooperative release for an in-flight drain at interpreter exit
MCP_DEADLETTER_WORKER_NAME = "spendguard-mcp-deadletters"
MCP_LEDGER_FD_SAMPLES_DEFAULT = 3
MCP_LEDGER_FD_SAMPLE_SPACING_DEFAULT_S = 0.05


def _reset_mcp_deadletter_scheduler_in_child():
    global _mcp_deadletter_schedule_lock, _mcp_deadletter_worker, _mcp_next_deadletter_drain_at
    global _mcp_deadletter_stop
    _mcp_deadletter_schedule_lock = threading.Lock()
    _mcp_deadletter_worker = None
    _mcp_deadletter_stop = threading.Event()
    _mcp_next_deadletter_drain_at = 0.0


if hasattr(config.os, "register_at_fork"):
    config.os.register_at_fork(after_in_child=_reset_mcp_deadletter_scheduler_in_child)


def spend_deadletter_outcome_rotation_is_due(candidates):
    """Include a pending crash recovery segment even when the queue is empty."""
    # Queue work and outcome work are independent: a fully drained queue can
    # leave a large live journal or a closed segment awaiting compression.
    from spendguard.store.money_ledger import LEDGER_DEADLETTER_OUTCOME_PENDING_SUFFIX, spend_deadletter_outcome_path
    max_bytes = int(config._cfg_get("ledger", "deadletter_outcome_max_bytes",
                                    config.LEDGER_DEADLETTER_OUTCOME_MAX_BYTES))
    return any(
        (outcome := spend_deadletter_outcome_path(path)).exists() and outcome.stat().st_size >= max_bytes
        or outcome.with_name(outcome.name + LEDGER_DEADLETTER_OUTCOME_PENDING_SUFFIX).exists()
        for path in candidates)


def nonempty_spend_deadletter_retry_paths(candidates):
    """Read only queues with replay work for the next background pass."""
    # A zero-byte queue has no replay work, though its outcome journal may
    # still require a maintenance pass.
    return tuple(path for path in candidates if (path.exists() and path.stat().st_size)
                 or config.ordered_atomic_sidecar_paths(path, config.LEDGER_DEADLETTER_SIDE_SUFFIX))


def service_mcp_spend_deadletters():
    """Schedule at most one retry worker; never admit writes on the accept thread."""
    # This path only observes file sizes and launches the existing worker.
    # Replay and streamed rotation remain outside a charge's call path.
    global _mcp_next_deadletter_drain_at, _mcp_deadletter_worker
    interval = float(config._cfg_get(MCP_FD_CONFIG_SECTION, "deadletter_drain_interval_s",
                                     MCP_DEADLETTER_DRAIN_DEFAULT_S))
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("invalid MCP deadletter drain interval")
    deadline = float(config._cfg_get(MCP_FD_CONFIG_SECTION, "deadletter_drain_deadline_s",
                                    config.LEDGER_READ_TIME_BUDGET_S))
    if not math.isfinite(deadline) or deadline <= 0:
        raise ValueError("invalid MCP deadletter drain deadline")
    if not _mcp_deadletter_schedule_lock.acquire(blocking=False):
        return
    try:
        now = time.monotonic()
        if now < _mcp_next_deadletter_drain_at or (
                _mcp_deadletter_worker is not None and _mcp_deadletter_worker.is_alive()):
            return
        _mcp_next_deadletter_drain_at = now + interval
        from spendguard.manage.admission.admission_accessors import resolve_spend_event_retry_paths as spend_event_retry_paths
        candidates = tuple(spend_event_retry_paths())
        paths = nonempty_spend_deadletter_retry_paths(candidates)
        outcome_work = spend_deadletter_outcome_rotation_is_due(candidates)
        if not paths and not outcome_work:
            return
        _mcp_deadletter_worker = threading.Thread(
            target=_run_mcp_deadletter_drain, args=(paths, deadline, candidates),
            name=MCP_DEADLETTER_WORKER_NAME, daemon=True)
        from spendguard.store.configuration import (
            EXIT_PHASE_LEDGER_WORKERS, register_configured_package_exit_stop,
        )
        if not register_configured_package_exit_stop("mcp_deadletter_worker", EXIT_PHASE_LEDGER_WORKERS,
                                                     stop_mcp_deadletter_worker):
            _mcp_next_deadletter_drain_at = math.inf
            return
        _mcp_deadletter_worker.start()
    except OSError:
        MCP_FD_LOG.exception("MCP spend retry scheduling failed; retrying at the next interval")
    finally:
        _mcp_deadletter_schedule_lock.release()


def stop_mcp_deadletter_worker(deadline=None):
    """Let an admitted replay finish for at most the shared exit grace."""
    global _mcp_next_deadletter_drain_at
    _mcp_deadletter_stop.set()
    with _mcp_deadletter_schedule_lock:
        worker = _mcp_deadletter_worker
        _mcp_next_deadletter_drain_at = math.inf
    from spendguard.store.configuration import join_package_exit_thread
    join_package_exit_thread(worker, deadline)


def _run_mcp_deadletter_drain(paths, deadline, outcome_paths=None):
    """Bound writer admission; leave durable evidence for the next scheduled retry."""
    # Draining is step-limited and resumable across worker runs and restarts.
    # Rotation follows it in the same owner, including when no rows remain.
    from ..ledger_deadletter import drain_spend_deadletter_events
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_request_scope as ledger_request_scope
    try:
        report = {"errors": [], "retained": 0, "committed": 0}
        if paths:
            with ledger_request_scope(deadline_s=deadline):
                report = drain_spend_deadletter_events(paths)
        from spendguard.store.money_ledger import maintain_spend_deadletter_outcomes
        max_bytes = int(config._cfg_get("ledger", "deadletter_outcome_max_bytes",
                                        config.LEDGER_DEADLETTER_OUTCOME_MAX_BYTES))
        maintain_spend_deadletter_outcomes(paths if outcome_paths is None else outcome_paths, max_bytes)
    except Exception:
        MCP_FD_LOG.exception("MCP spend retry drain failed; scheduled retry will recheck durable evidence")
        return
    if report["errors"] or report["retained"]:
        MCP_FD_LOG.error("MCP spend retry gaps: %s", report)
    elif report["committed"]:
        MCP_FD_LOG.info("MCP spend retries committed: %s", report["committed"])


def attest_mcp_process_descriptors(pid, ledger_path=None, soft_limit=None, connection_counts_reader=None):
    """Bracket each descriptor sample with the daemon's live connection accounting."""
    try:
        target, fraction, _interval = mcp_descriptor_policy()
        if soft_limit == resource.RLIM_INFINITY:
            soft_limit = target
        if soft_limit is None or soft_limit <= 0:
            raise ValueError("daemon descriptor soft limit unavailable")
        samples = int(config._cfg_get(MCP_FD_CONFIG_SECTION, "ledger_fd_samples", MCP_LEDGER_FD_SAMPLES_DEFAULT))
        spacing = float(config._cfg_get(MCP_FD_CONFIG_SECTION, "ledger_fd_sample_spacing_s",
                                        MCP_LEDGER_FD_SAMPLE_SPACING_DEFAULT_S))
        if samples <= 0 or not math.isfinite(spacing) or spacing < 0:
            raise ValueError("invalid ledger descriptor sampling policy")
        process = psutil.Process(pid)
        ledger_path = Path(config.db_path() if ledger_path is None else ledger_path).resolve()
        return evaluate_mcp_descriptor_samples(
            process, ledger_path, connection_counts_reader, samples, spacing, soft_limit, fraction)
    except Exception as exc:
        return {"fd_ok": None, "reason": f"descriptor proof unavailable: {type(exc).__name__}: {exc}"}
