"""Own what the package does when the process forks and when it exits.

Fork side: create process-owned synchronization state with its child reset
attached. Exit side: order package thread shutdown around the ledger writer's
final drain. Both hooks are process-lifecycle seams, so this module stays a
leaf: it imports nothing from the package, statically or lazily.
"""

import atexit
import math
import os
import sys
import threading
import time


def new_fork_reset_ledger_state(module_namespace, state_name, state_factory):
    """Replace the owning global in a child without touching inherited locks.

    Registration accompanies construction, so adding a ledger lock through this
    factory cannot omit its fork reset. Factories may also rebuild state owners
    whose worker references and lock-protected data must start fresh together.
    """
    initial_state = state_factory()

    def replace_registered_ledger_state_in_child():
        module_namespace[state_name] = state_factory()

    if hasattr(os, "register_at_fork"):
        os.register_at_fork(after_in_child=replace_registered_ledger_state_in_child)
    return initial_state


EXIT_PHASE_PRODUCERS = "producers"
EXIT_PHASE_LEDGER_WORKERS = "ledger_workers"
EXIT_PHASE_LEDGER_CLOSE = "ledger_close"
EXIT_PHASE_WAITERS = "waiters"
PACKAGE_EXIT_PHASE_ORDER = (
    EXIT_PHASE_PRODUCERS, EXIT_PHASE_LEDGER_WORKERS,
    EXIT_PHASE_LEDGER_CLOSE, EXIT_PHASE_WAITERS,
)

_package_exit_lock = threading.RLock()
_package_exit_stops = {}
_package_exit_registered = False
_package_exit_stopped = False
_package_exit_grace_reader = None
_package_exit_grace_default = None


def _reset_package_exit_coordinator_in_child():
    global _package_exit_lock, _package_exit_stops, _package_exit_registered, _package_exit_stopped
    _package_exit_lock = threading.RLock()
    _package_exit_stops = {
        name: entry for name, entry in _package_exit_stops.items() if entry[2]
    }
    # The inherited atexit registration remains in the child. Dynamic owners
    # register again after their own fork reset starts a fresh thread.
    _package_exit_registered = bool(_package_exit_registered)
    _package_exit_stopped = False


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_package_exit_coordinator_in_child)


def register_package_exit_stop(name, phase, stop, *, persistent=False):
    """Register an idempotent stop; persistent owners reset their state after fork."""
    global _package_exit_registered
    if phase not in PACKAGE_EXIT_PHASE_ORDER:
        raise ValueError(f"Unknown package exit phase: {phase}")
    with _package_exit_lock:
        if _package_exit_stopped:
            return False
        _package_exit_stops[name] = (phase, stop, persistent)
        if not _package_exit_registered:
            atexit.register(run_package_exit_stops)
            _package_exit_registered = True
    return True


def register_package_exit_grace_reader(reader, default):
    """Install the existing configuration reader without a reverse import edge."""
    global _package_exit_grace_reader, _package_exit_grace_default
    _package_exit_grace_reader = reader
    _package_exit_grace_default = default


def _package_exit_deadline():
    # This module is a leaf: the grace reader ARRIVES from above. Every configured
    # stop registration resolves through the configuration surface to the
    # platform-side registration seam, which installs the reader via
    # register_package_exit_grace_reader first — so a missing reader means no
    # configured owner ever registered and the grace is zero.
    if _package_exit_grace_reader is None:
        return time.monotonic()
    default = _package_exit_grace_default
    try:
        grace = float(_package_exit_grace_reader()) if _package_exit_grace_reader is not None else default
    except (TypeError, ValueError, OSError):
        grace = default
    if not math.isfinite(grace) or grace < 0:
        grace = default
    return time.monotonic() + grace


def remaining_package_exit_grace(deadline):
    return max(0.0, deadline - time.monotonic())


def join_package_exit_thread(thread, deadline=None):
    """Join a started thread for at most the remaining shared exit grace."""
    if thread is None or thread.ident is None or thread is threading.current_thread():
        return
    if deadline is None:
        deadline = _package_exit_deadline()
    thread.join(timeout=remaining_package_exit_grace(deadline))


def run_package_exit_stops():
    """Run each phase once; one failed owner cannot skip the ledger close."""
    global _package_exit_stopped
    with _package_exit_lock:
        if _package_exit_stopped:
            return
        _package_exit_stopped = True
        entries = tuple(_package_exit_stops.items())
    deadline = _package_exit_deadline()
    for phase in PACKAGE_EXIT_PHASE_ORDER:
        for name, (registered_phase, stop, _persistent) in entries:
            if registered_phase != phase:
                continue
            try:
                stop(deadline)
            except Exception as error:
                print(f"[spendguard] package exit stop {name} failed: {error!r}", file=sys.stderr)
