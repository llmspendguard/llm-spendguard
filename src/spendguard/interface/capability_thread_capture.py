"""Route capture output by thread; contested unowned writes go to host stderr.

The final exit leaves a stream alone if another library replaced our router.
CPython can deliver a main-thread interrupt at function entry before teardown
starts, just as with contextlib.redirect_stderr.__exit__ in the old capture.
The next capture boundary prunes handles whose owners have unwound. A retained
traceback or reference cycle can keep a handle alive until it is collected.
A fork performed inside a signal handler that interrupts an install or teardown
on the same thread, landing between a generation check and the following
assignment, remains outside these bounds.
"""
from contextlib import contextmanager
from threading import RLock, get_ident
import os
import sys
import weakref

from spendguard.interface.capability_capture_ownership import (
    CapabilityCaptureHandle, register_capability_reentrant_capture,
    unregister_capability_reentrant_capture, capability_capture_destinations,
    capability_capture_references, capability_capture_unowned,
    capability_capture_handle_registered,
    capability_capture_reentrant_installed,
)

_capability_capture_lock = RLock()
_capability_capture_streams = {}
# Writers read a single immutable snapshot without acquiring the lifecycle lock.
# Its fallback is populated only when exactly one capture exists. In that case
# worker output is indistinguishable from unrelated output, so both follow the
# pre-router single-call behavior. With overlapping captures, unowned output
# instead goes to the saved host stderr because stdout may be a protocol channel.
# The count includes nested captures even though the map holds one per thread.
_capability_capture_snapshot = ({}, None)
_capability_capture_count = 0
_capability_capture_installed = None
_capability_capture_transitions = []
_capability_capture_generation = 0
_CAPTURE_STDOUT_INDEX = 0
_CAPTURE_STDERR_INDEX = 1


def collect_capability_capture_owners():
    """Hold live owners while a lifecycle transition is prepared."""
    held = {}
    for thread_id, references in _capability_capture_streams.items():
        owners = list(filter(None, map(lambda reference: reference(), references)))
        if owners:
            held[thread_id] = owners
    return held


def reconcile_capability_capture_registry():
    """Prune dead owners and publish the surviving routing state."""
    global _capability_capture_count, _capability_capture_snapshot
    held = collect_capability_capture_owners()
    live = capability_capture_references(held)
    destinations = capability_capture_destinations(held)
    count = sum(map(len, live.values()))
    if not live:
        restore_capability_host_streams()
    host_err = (_capability_capture_installed[0][_CAPTURE_STDERR_INDEX]
                if _capability_capture_installed is not None else None)
    snapshot = (destinations, capability_capture_unowned(count, destinations, host_err))
    # A signal may interrupt between clearing and repopulating the registry.
    # The published snapshot and ownership registry must still describe the
    # same surviving captures, including when another capture remains active.
    # Finally blocks complete both publications before propagating the signal.
    try:
        _capability_capture_streams.clear()
    finally:
        try:
            _capability_capture_streams.update(live)
        finally:
            _capability_capture_count, _capability_capture_snapshot = count, snapshot
    return held


def reset_capability_capture_after_fork():
    """Reset inherited lifecycle state and withdraw any installed routers."""
    from spendguard.interface.capability_capture_fork_reset import reset_capability_capture_after_fork_in_module
    reset_capability_capture_after_fork_in_module(sys.modules[__name__])


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=reset_capability_capture_after_fork)


class CapabilityThreadStreamRouter:
    """Route stream operations to the current capture or the saved host stream."""

    def __init__(self, original, index):
        self.original = original
        self.index = index

    def __getattr__(self, name):
        return getattr(resolve_capability_capture_destination(self, get_ident()), name)


def restore_capability_host_streams():
    """Restore our routers independently, leaving foreign replacements alone."""
    if _capability_capture_installed is not None:
        restore_capability_owned_streams(*_capability_capture_installed)


def restore_capability_owned_streams(originals, routers):
    """Keep the routing state until both owned stream references are withdrawn."""
    from spendguard.interface.capability_capture_fork_reset import restore_capability_streams_with_fork_recovery
    restore_capability_streams_with_fork_recovery(sys.modules[__name__], originals, routers)


def capability_capture_stream_owned(generation, stream, router):
    return generation == _capability_capture_generation and stream is router


def capability_capture_restoration_complete(generation, routers):
    return generation == _capability_capture_generation and not any((sys.stdout is routers[0], sys.stderr is routers[1]))


def require_capability_capture_generation(generation):
    if generation != _capability_capture_generation:
        raise CapabilityCaptureForkInterrupted()


def install_capability_host_routers():
    """Expose routers only after their routing state has been published."""
    from spendguard.interface.capability_capture_fork_reset import install_capability_routers_with_fork_recovery
    install_capability_routers_with_fork_recovery(sys.modules[__name__])


class CapabilityCaptureForkInterrupted(Exception):
    """A lifecycle transition was inherited across a fork."""


def rollback_capability_capture_install(first, old_streams, old_count, old_snapshot):
    """Undo partial registration, including either partially installed router."""
    global _capability_capture_count, _capability_capture_snapshot
    try:
        if first and _capability_capture_installed is not None:
            restore_capability_host_streams()
    finally:
        _capability_capture_streams.clear()
        _capability_capture_streams.update(old_streams)
        _capability_capture_count, _capability_capture_snapshot = old_count, old_snapshot


def capability_capture_ownership(ownership):
    """Provide a private ownership record for direct registrations."""
    return ownership if ownership is not None else [None, False]


def resolve_capability_capture_destination(stream, thread_id):
    """Resolve a router before publishing a nested capture to avoid recursion."""
    if isinstance(stream, CapabilityThreadStreamRouter):
        captures, unowned = _capability_capture_snapshot
        destinations = captures.get(thread_id, unowned)
        return destinations[stream.index] if destinations is not None else stream.original
    return stream


def prepare_capability_capture_destinations(thread_id, output, errors):
    """Heal orphaned routers and resolve inherited destinations."""
    if not _capability_capture_streams:
        restore_capability_host_streams()
    output = resolve_capability_capture_destination(sys.stdout if output is None else output, thread_id)
    errors = resolve_capability_capture_destination(sys.stderr if errors is None else errors, thread_id)
    return output, errors


@contextmanager
def guard_capability_capture_transition():
    """Mark an in-progress transition for same-thread re-entry."""
    token = object()
    try:
        _capability_capture_transitions.append(token)
        yield
    finally:
        if token in _capability_capture_transitions:
            _capability_capture_transitions.remove(token)


def register_capability_capture(thread_id, output, errors, ownership=None):
    from spendguard.interface.capability_capture_fork_reset import register_capability_capture_with_fork_recovery
    return register_capability_capture_with_fork_recovery(sys.modules[__name__], thread_id, output, errors, ownership)


def register_capability_capture_locked(thread_id, output, errors, ownership):
    if _capability_capture_transitions:
        return register_capability_reentrant_capture(sys.modules[__name__], thread_id, output, errors, ownership)
    with guard_capability_capture_transition():
        return register_capability_capture_transition(thread_id, output, errors, ownership)


def register_capability_capture_transition(thread_id, output, errors, ownership=None):
    """Publish routing state before exposing the first routers."""
    global _capability_capture_count, _capability_capture_snapshot, _capability_capture_installed
    ownership = capability_capture_ownership(ownership)
    with _capability_capture_lock:
        held_owners = reconcile_capability_capture_registry()
        output, errors = prepare_capability_capture_destinations(thread_id, output, errors)
        handle = CapabilityCaptureHandle(output, errors)
        ownership[0] = handle
        old_streams = _capability_capture_streams.copy()
        old_count, old_snapshot = _capability_capture_count, _capability_capture_snapshot
        first = not _capability_capture_streams
        try:
            if first:
                originals = (sys.stdout, sys.stderr)
                routers = (CapabilityThreadStreamRouter(originals[0], _CAPTURE_STDOUT_INDEX),
                           CapabilityThreadStreamRouter(originals[1], _CAPTURE_STDERR_INDEX))
                _capability_capture_installed = (originals, routers)
            host_err = _capability_capture_installed[0][_CAPTURE_STDERR_INDEX]
            held_owners.setdefault(thread_id, []).append(handle)
            destinations = capability_capture_destinations(held_owners)
            _capability_capture_snapshot = (
                destinations, capability_capture_unowned(_capability_capture_count + 1, destinations, host_err),
            )
            if first:
                install_capability_host_routers()
            _capability_capture_streams[thread_id] = (*_capability_capture_streams.get(thread_id, ()), weakref.ref(handle))
            _capability_capture_count += 1
            ownership[1] = True
            return handle
        except BaseException:
            ownership[1] = False
            rollback_capability_capture_install(first, old_streams, old_count, old_snapshot)
            raise


def restore_capability_final_capture(remaining):
    """Withdraw routers before removing the final routing snapshot."""
    if not remaining:
        restore_capability_host_streams()


def unregister_capability_capture(thread_id, previous):
    from spendguard.interface.capability_capture_fork_reset import unregister_capability_capture_with_fork_recovery
    unregister_capability_capture_with_fork_recovery(sys.modules[__name__], thread_id, previous)


def unregister_capability_capture_owned(thread_id, previous):
    with _capability_capture_lock:
        # A fork clears inherited handles. Their eventual context-manager exit
        # must not restore stale state over a new capture in the child.
        if hasattr(previous, "suspended"):
            if capability_capture_reentrant_installed(_capability_capture_installed, previous):
                unregister_capability_reentrant_capture(sys.modules[__name__], previous)
        elif capability_capture_handle_registered(_capability_capture_streams, thread_id, previous):
            with guard_capability_capture_transition():
                unregister_capability_capture_transition(thread_id, previous)


def unregister_capability_capture_transition(thread_id, previous):
    """Restore nested ownership and remove routers after the final capture."""
    global _capability_capture_count, _capability_capture_snapshot, _capability_capture_installed
    with _capability_capture_lock:
        held_owners = collect_capability_capture_owners()
        held_owners[thread_id].remove(previous)
        if not held_owners[thread_id]:
            del held_owners[thread_id]
        remaining = capability_capture_references(held_owners)
        count = sum(map(len, remaining.values()))
        destinations = capability_capture_destinations(held_owners)
        host_err = _capability_capture_installed[0][_CAPTURE_STDERR_INDEX]
        unowned = capability_capture_unowned(count, destinations, host_err)
        snapshot = (destinations, unowned)
        try:
            restore_capability_final_capture(remaining)
        finally:
            try:
                restore_capability_final_capture(remaining)
            finally:
                try:
                    _capability_capture_streams.clear()
                finally:
                    try:
                        _capability_capture_streams.update(remaining)
                    finally:
                        try:
                            _capability_capture_count = count
                        finally:
                            _capability_capture_snapshot = snapshot



@contextmanager
def route_capability_thread_streams(output, errors):
    """Install routers only while at least one capture is active, including nesting."""
    thread_id = get_ident()
    ownership = [None, False]
    try:
        register_capability_capture(thread_id, output, errors, ownership)
        yield
    finally:
        if ownership[1]:
            unregister_capability_capture(thread_id, ownership[0])
