"""Discard inherited capture ownership and restore streams in a fork child."""
from threading import RLock
import sys

from spendguard.interface.capability_capture_ownership import unwind_capability_fork_stream


def reset_capability_capture_after_fork_in_module(capture):
    """Replace inherited locks and unwind each router without overwriting foreign streams."""
    capture._capability_capture_generation += 1
    capture._capability_capture_lock = RLock()
    installed = capture._capability_capture_installed
    if installed is not None:
        for name, router in zip(('stdout', 'stderr'), installed[1]):
            unwind_capability_fork_stream(name, router, capture.CapabilityThreadStreamRouter)
    capture._capability_capture_streams = {}
    capture._capability_capture_snapshot = ({}, None)
    capture._capability_capture_count = 0
    capture._capability_capture_installed = None
    capture._capability_capture_transitions = []


def install_capability_routers_with_fork_recovery(capture):
    """Publish both routers while guarding against inherited transitions."""
    generation = capture._capability_capture_generation
    originals, routers = capture._capability_capture_installed
    try:
        capture.require_capability_capture_generation(generation)
        sys.stderr = routers[1]
        capture.require_capability_capture_generation(generation)
        sys.stdout = routers[0]
        capture.require_capability_capture_generation(generation)
    except capture.CapabilityCaptureForkInterrupted:
        capture.restore_capability_owned_streams(originals, routers)
        raise


def restore_capability_streams_with_fork_recovery(capture, originals, routers):
    """Withdraw both owned routers unless a fork invalidates this transition."""
    generation = capture._capability_capture_generation
    try:
        if capture.capability_capture_stream_owned(generation, sys.stderr, routers[1]):
            sys.stderr = originals[1]
    finally:
        try:
            if capture.capability_capture_stream_owned(generation, sys.stdout, routers[0]):
                sys.stdout = originals[0]
        finally:
            if capture.capability_capture_restoration_complete(generation, routers):
                capture._capability_capture_installed = None


def register_capability_capture_with_fork_recovery(capture, thread_id, output, errors, ownership):
    """Retry a registration interrupted by a fork in the lifecycle thread."""
    ownership = capture.capability_capture_ownership(ownership)
    while True:
        generation = capture._capability_capture_generation
        try:
            with capture._capability_capture_lock:
                handle = capture.register_capability_capture_locked(thread_id, output, errors, ownership)
            if generation == capture._capability_capture_generation:
                return handle
        except BaseException:
            if generation == capture._capability_capture_generation:
                raise
        capture.reset_capability_capture_after_fork()
        ownership[:] = [None, False]


def unregister_capability_capture_with_fork_recovery(capture, thread_id, previous):
    """Discard inherited teardown state when a fork interrupts unregistration."""
    generation = capture._capability_capture_generation
    try:
        capture.unregister_capability_capture_owned(thread_id, previous)
    except BaseException:
        if generation == capture._capability_capture_generation:
            raise
    finally:
        if generation != capture._capability_capture_generation:
            capture.reset_capability_capture_after_fork()
