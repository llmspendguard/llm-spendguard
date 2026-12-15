
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-capture-transition-interleavings-")
import contextlib
"""Exercise lifecycle state transitions with interruption and unowned writes."""
import importlib
import io
import sys
import threading

from spendguard.interface import capability_thread_capture as capture

_TRANSITION_TEXT = "unowned transition write"
_ACTIVE_TEXT = "unowned active write"
_AFTER_TEXT = "unowned after capture write"


def capture_transition_state(ownerships):
    """Return identities and values whose publication changes routing."""
    return (sys.stdout, sys.stderr, capture._capability_capture_installed,
            capture._capability_capture_count, tuple(capture._capability_capture_streams.items()),
            capture._capability_capture_snapshot, tuple(tuple(owner) for owner in ownerships))


def run_capture_transition_case(phase, ordinal=None, interrupt=False, existing=False):
    """Discover transitions, or inject once at the selected transition."""
    saved_stdout, saved_stderr, saved_trace = sys.stdout, sys.stderr, sys.gettrace()
    host_stdout, host_stderr = io.StringIO(), io.StringIO()
    output, errors = io.StringIO(), io.StringIO()
    seen, injected, exposed = [], False, False
    prior = None
    active_phase = None
    first_ownership, second_ownership = [None, False], [None, False]
    ownerships = (first_ownership, second_ownership)
    sys.stdout, sys.stderr = host_stdout, host_stderr

    def trace_capture_transition(frame, event, arg):
        nonlocal prior, injected, exposed
        if frame.f_globals is not capture.__dict__:
            return trace_capture_transition
        frame.f_trace_opcodes = True
        if event not in ("opcode", "return"):
            return trace_capture_transition
        state = capture_transition_state(ownerships)
        if active_phase == phase and prior is not None and state != prior:
            seen.append((frame.f_code.co_name, frame.f_lineno))
            if ordinal == len(seen) - 1:
                injected = True
                exposed = isinstance(sys.stdout, capture.CapabilityThreadStreamRouter)
                if interrupt:
                    raise KeyboardInterrupt("injected transition interruption")
                worker = threading.Thread(target=lambda: sys.stdout.write(_TRANSITION_TEXT))
                worker.start()
                worker.join()
        prior = state
        return trace_capture_transition

    try:
        if existing:
            capture.register_capability_capture(threading.get_ident(), output, errors, first_ownership)
        sys.settrace(trace_capture_transition)
        try:
            active_phase = "install"
            previous = capture.register_capability_capture(threading.get_ident(), output, errors, second_ownership)
            host_before_active = host_stdout.getvalue()
            worker = threading.Thread(target=lambda: sys.stdout.write(_ACTIVE_TEXT))
            worker.start()
            worker.join()
            assert host_stdout.getvalue() == host_before_active
            assert _ACTIVE_TEXT in (host_stderr.getvalue() if existing else output.getvalue())
            active_phase = "teardown"
            if existing:
                capture.unregister_capability_capture(threading.get_ident(), first_ownership[0])
            else:
                capture.unregister_capability_capture(threading.get_ident(), previous)
            active_phase = None
            if existing:
                capture.unregister_capability_capture(threading.get_ident(), previous)
            worker = threading.Thread(target=lambda: sys.stdout.write(_AFTER_TEXT))
            worker.start()
            worker.join()
            assert host_stdout.getvalue().endswith(_AFTER_TEXT)
        except KeyboardInterrupt:
            active_phase = None
            if not injected or not interrupt:
                raise
        finally:
            sys.settrace(saved_trace)
        if existing:
            held = capture.collect_capability_capture_owners()
            for owner in held.get(threading.get_ident(), ()):
                capture.unregister_capability_capture(threading.get_ident(), owner)
        if ordinal is not None:
            assert injected, (phase, ordinal, seen)
            assert sys.stdout is host_stdout and sys.stderr is host_stderr, (phase, ordinal, seen)
            assert capture._capability_capture_count == len(capture._capability_capture_streams) == 0
            if not interrupt:
                destinations = (output.getvalue(), errors.getvalue(), host_stdout.getvalue(), host_stderr.getvalue())
                assert sum(value.count(_TRANSITION_TEXT) for value in destinations) == 1, destinations
                if exposed and not existing:
                    assert _TRANSITION_TEXT not in host_stdout.getvalue(), (phase, ordinal, destinations)
        return seen
    finally:
        sys.settrace(saved_trace)
        sys.stdout, sys.stderr = saved_stdout, saved_stderr
        importlib.reload(capture)


def test_capture_transition_interleavings():
    for existing in (False, True):
        for phase in ("install", "teardown"):
            points = run_capture_transition_case(phase, existing=existing)
            for ordinal in range(len(points)):
                for interrupt in (False, True):
                    run_capture_transition_case(phase, ordinal, interrupt, existing)
            print(f"{phase} existing={existing}: {len(points)} transition points passed")


if __name__ == "__main__":
    test_capture_transition_interleavings()


def capture_reentrant_line_case(phase, target=None):
    """Inject a complete nested capture at each lifecycle line."""
    saved_stdout, saved_stderr, saved_trace = sys.stdout, sys.stderr, sys.gettrace()
    host_stdout, host_stderr = io.StringIO(), io.StringIO()
    outer_out, outer_err = io.StringIO(), io.StringIO()
    points = []
    selected = False
    active = False
    sys.stdout, sys.stderr = host_stdout, host_stderr

    def trace_capture_reentrant_line(frame, event, arg):
        nonlocal selected
        if active and event == 'line' and (frame.f_globals is capture.__dict__
                or frame.f_globals is capture.capability_capture_unowned.__globals__):
            point = (frame.f_code.co_name, frame.f_lineno)
            if point not in points:
                points.append(point)
                if point == target:
                    selected = True
                    nested_out, nested_err = io.StringIO(), io.StringIO()
                    with capture.route_capability_thread_streams(nested_out, nested_err):
                        print(_TRANSITION_TEXT)
                        print(_TRANSITION_TEXT, file=sys.stderr)
                    assert nested_out.getvalue() == _TRANSITION_TEXT + '\n', point
                    assert nested_err.getvalue() == _TRANSITION_TEXT + '\n', point
        return trace_capture_reentrant_line

    try:
        if phase == 'teardown':
            owner = capture.register_capability_capture(threading.get_ident(), outer_out, outer_err)
        with (capture.guard_capability_capture_transition() if phase.startswith('nested_')
              else contextlib.nullcontext()):
            if phase == 'nested_teardown':
                owner = capture.register_capability_capture(threading.get_ident(), outer_out, outer_err)
            sys.settrace(trace_capture_reentrant_line)
            active = True
            if phase in ('install', 'nested_install'):
                owner = capture.register_capability_capture(threading.get_ident(), outer_out, outer_err)
            else:
                capture.unregister_capability_capture(threading.get_ident(), owner)
            active = False
            sys.settrace(saved_trace)
        if phase in ('install', 'nested_install'):
            capture.unregister_capability_capture(threading.get_ident(), owner)
        assert target is None or selected, target
        assert sys.stdout is host_stdout and sys.stderr is host_stderr, target
        return points
    finally:
        sys.settrace(saved_trace)
        sys.stdout, sys.stderr = saved_stdout, saved_stderr
        importlib.reload(capture)


def test_capture_reentrant_lifecycle_lines():
    for phase in ('install', 'teardown', 'nested_install', 'nested_teardown'):
        points = capture_reentrant_line_case(phase)
        for point in points:
            capture_reentrant_line_case(phase, point)
        print(f'{phase}: {len(points)} reentrant line events passed')


def test_capture_reentrant_preserves_other_thread():
    ready, write, finished = threading.Event(), threading.Event(), threading.Event()
    peer_out, peer_err = io.StringIO(), io.StringIO()

    def capture_peer_output():
        with capture.route_capability_thread_streams(peer_out, peer_err):
            ready.set()
            write.wait()
            print(_ACTIVE_TEXT)
            finished.set()

    peer = threading.Thread(target=capture_peer_output)
    peer.start()
    ready.wait()
    nested_out, nested_err = io.StringIO(), io.StringIO()
    try:
        with capture._capability_capture_lock, capture.guard_capability_capture_transition():
            with capture.route_capability_thread_streams(nested_out, nested_err):
                write.set()
                assert finished.wait(timeout=threading.TIMEOUT_MAX)
                print(_TRANSITION_TEXT)
        assert peer_out.getvalue() == _ACTIVE_TEXT + '\n'
        assert nested_out.getvalue() == _TRANSITION_TEXT + '\n'
    finally:
        write.set()
        peer.join()


if __name__ == '__main__':
    test_capture_reentrant_lifecycle_lines()
    test_capture_reentrant_preserves_other_thread()
