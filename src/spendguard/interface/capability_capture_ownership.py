"""Pure ownership records and routing snapshots for thread captures."""
import sys
import weakref


def unwind_capability_fork_stream(name, router, router_type):
    """Withdraw an installed router even during a nested partial teardown."""
    # A transition can be interrupted after either stream assignment. Nested
    # transitions can also expose an earlier router from the same chain.
    # Follow the entire chain to identify those owned routers, then restore
    # its host stream. Leave replacements installed by other code untouched.
    installed = getattr(sys, name)
    chain = []
    while isinstance(router, router_type):
        chain.append(router)
        router = router.original
    if any(installed is owned for owned in chain):
        setattr(sys, name, router)


def capability_capture_handle_registered(streams, thread_id, handle):
    """Ignore cleanup of a capture discarded by the child fork reset."""
    return any(reference() is handle for reference in streams.get(thread_id, ()))


def capability_capture_reentrant_installed(installed, handle):
    """Check that a reentrant handle still owns the installed routers."""
    return installed is not None and installed[1] is handle.suspended[3]


class CapabilityCaptureHandle:
    """Own one capture's destinations for the lifetime of its context."""

    def __init__(self, output, errors):
        self.destinations = (output, errors)


def capability_capture_references(held):
    """Keep only weak references in the shared registry."""
    return {key: tuple(map(weakref.ref, owners)) for key, owners in held.items()}


def capability_capture_destinations(held):
    """Select the innermost live destination for each thread."""
    return {key: owners[-1].destinations for key, owners in held.items()}


def capability_capture_unowned(count, streams, host_err):
    """Choose the unowned destination for a published capture snapshot."""
    if not count:
        return None
    return next(iter(streams.values())) if count == 1 else (host_err, host_err)



def register_capability_reentrant_capture(capture, thread_id, output, errors, ownership):
    """Temporarily isolate re-entry from the suspended lifecycle transition."""
    output = capture.resolve_capability_capture_destination(sys.stdout if output is None else output, thread_id)
    errors = capture.resolve_capability_capture_destination(sys.stderr if errors is None else errors, thread_id)
    handle = capture.CapabilityCaptureHandle(output, errors)
    originals = (sys.stdout, sys.stderr)
    routers = (capture.CapabilityThreadStreamRouter(originals[0], capture._CAPTURE_STDOUT_INDEX),
               capture.CapabilityThreadStreamRouter(originals[1], capture._CAPTURE_STDERR_INDEX))
    handle.suspended = (capture._capability_capture_installed, capture._capability_capture_snapshot, originals, routers)
    ownership[0] = handle
    try:
        previous_destinations, _ = capture._capability_capture_snapshot
        destinations = {**previous_destinations, thread_id: handle.destinations}
        host_errors = (capture._capability_capture_installed[0][capture._CAPTURE_STDERR_INDEX]
                       if capture._capability_capture_installed is not None else originals[1])
        fallback = capture.capability_capture_unowned(len(previous_destinations) + 1, destinations, host_errors)
        capture._capability_capture_installed = (originals, routers)
        capture._capability_capture_snapshot = (destinations, fallback)
        capture.install_capability_host_routers()
        ownership[1] = True
        return handle
    except BaseException:
        unregister_capability_reentrant_capture(capture, handle)
        raise


def unregister_capability_reentrant_capture(capture, handle):
    """Restore precisely the stream and routing state interrupted by re-entry."""
    installed, snapshot, originals, routers = handle.suspended
    try:
        capture.restore_capability_owned_streams(originals, routers)
    finally:
        capture._capability_capture_installed = installed
        capture._capability_capture_snapshot = snapshot
