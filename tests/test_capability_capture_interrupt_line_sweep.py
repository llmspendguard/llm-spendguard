"""Sweep protected capture lifecycle line events and document entry limits."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-capture-interrupt-line-sweep-")
import ast
import contextlib
import importlib
import inspect
import io
import os
import signal
import sys
import textwrap
import threading

from spendguard.interface import capability_thread_capture as capture
from spendguard.interface import capability_capture_ownership as ownership_module
from spendguard.interface import capability_capture_fork_reset as fork_reset


def capture_protected_body_lines(function):
    source, start = inspect.getsourcelines(function)
    tree = ast.parse(textwrap.dedent(''.join(source)))
    node = next(item for item in ast.walk(tree) if isinstance(item, ast.Try))
    return set(range(start + node.body[0].lineno - 1, start + node.body[-1].end_lineno))


def capture_line_sweep_case(phase, target=None):
    original_out, original_err, original_trace = sys.stdout, sys.stderr, sys.gettrace()
    host_out, host_err = io.StringIO(), io.StringIO()
    sys.stdout, sys.stderr = host_out, host_err
    seen = []
    active = False
    function = (capture.register_capability_capture_transition if phase == 'install'
                else capture.unregister_capability_capture_transition)
    protected = capture_protected_body_lines(function)
    helpers = ({capture.install_capability_host_routers.__code__,
                capture.capability_capture_unowned.__code__} if phase == 'install' else
               {capture.restore_capability_final_capture.__code__,
                capture.restore_capability_host_streams.__code__,
                capture.restore_capability_owned_streams.__code__})

    def trace_capture_protected_line(frame, event, argument):
        nonlocal active
        if event != 'line':
            return trace_capture_protected_line
        if frame.f_code is function.__code__ and frame.f_lineno in protected:
            active = True
        if active and (frame.f_code is function.__code__ and frame.f_lineno in protected
                       or frame.f_code in helpers):
            point = (frame.f_code.co_name, frame.f_lineno)
            if point not in seen:
                seen.append(point)
                if point == target:
                    sys.settrace(None)
                    raise KeyboardInterrupt('protected line interruption')
        return trace_capture_protected_line

    try:
        if phase == 'teardown':
            previous = capture.register_capability_capture(threading.get_ident(), io.StringIO(), io.StringIO())
        sys.settrace(trace_capture_protected_line)
        try:
            if phase == 'install':
                capture.register_capability_capture(threading.get_ident(), io.StringIO(), io.StringIO())
            else:
                capture.unregister_capability_capture(threading.get_ident(), previous)
        except KeyboardInterrupt:
            if target is None:
                raise
        finally:
            sys.settrace(original_trace)
        if target is not None:
            assert target in seen, target
            assert not capture._capability_capture_streams, target
            assert capture._capability_capture_count == 0, target
            assert sys.stdout is host_out and sys.stderr is host_err, target
        return seen
    finally:
        sys.settrace(original_trace)
        sys.stdout, sys.stderr = original_out, original_err
        importlib.reload(capture)


def test_capability_protected_interrupt_sweep():
    for phase in ('install', 'teardown'):
        points = capture_line_sweep_case(phase)
        assert points, phase
        for point in points:
            capture_line_sweep_case(phase, point)
        print(f'{phase}: {len(points)} protected line events, 0 violations')


def test_stdlib_redirect_exit_entry_interrupt():
    original = sys.stderr
    redirect = contextlib.redirect_stderr(io.StringIO())
    redirect.__enter__()
    original_trace = sys.gettrace()

    def interrupt_redirect_exit_entry(frame, event, argument):
        if frame.f_code is redirect.__exit__.__func__.__code__ and event == 'call':
            sys.settrace(None)
            raise KeyboardInterrupt('redirect exit entry')
        return interrupt_redirect_exit_entry

    try:
        sys.settrace(interrupt_redirect_exit_entry)
        try:
            redirect.__exit__(None, None, None)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('exit entry was not interrupted')
        assert sys.stderr is redirect._new_target
    finally:
        sys.settrace(original_trace)
        sys.stderr = original


def test_capture_empty_registry_router_self_heals():
    original_out, original_err = sys.stdout, sys.stderr
    original_trace = sys.gettrace()

    def interrupt_router_restore_entry(frame, event, argument):
        if frame.f_code is capture.restore_capability_host_streams.__code__ and event == 'call':
            sys.settrace(None)
            raise KeyboardInterrupt('router restore entry')
        return interrupt_router_restore_entry

    try:
        capture.register_capability_capture(threading.get_ident(), io.StringIO(), io.StringIO())
        # Model final registry withdrawal and interrupt at restoration entry.
        capture._capability_capture_streams.clear()
        capture._capability_capture_count = 0
        sys.settrace(interrupt_router_restore_entry)
        try:
            capture.restore_capability_host_streams()
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('router restoration entry was not interrupted')
        assert isinstance(sys.stdout, capture.CapabilityThreadStreamRouter)
        with capture.route_capability_thread_streams(io.StringIO(), io.StringIO()):
            pass
        assert sys.stdout is original_out and sys.stderr is original_err
    finally:
        sys.settrace(original_trace)
        sys.stdout, sys.stderr = original_out, original_err
        importlib.reload(capture)


def test_capture_inherited_and_router_destinations():
    outer_out, outer_err, inner_err = io.StringIO(), io.StringIO(), io.StringIO()
    with capture.route_capability_thread_streams(outer_out, outer_err):
        with capture.route_capability_thread_streams(None, inner_err):
            print('inherited')
            print('inner error', file=sys.stderr)
        with capture.route_capability_thread_streams(sys.stderr, None):
            print('redirected')
    assert outer_out.getvalue() == 'inherited\n'
    assert inner_err.getvalue() == 'inner error\n'
    assert outer_err.getvalue() == 'redirected\n'


def test_capture_cleanup_entry_heals():
    """An interrupted context exit loses its handle and the next boundary heals."""
    original_out, original_err, original_trace = sys.stdout, sys.stderr, sys.gettrace()
    source, start = inspect.getsourcelines(capture.unregister_capability_capture_transition)
    node = next(item for item in ast.walk(ast.parse(textwrap.dedent(''.join(source))))
                if isinstance(item, ast.Try))
    cleanup_line = start + node.finalbody[0].lineno - 1
    interrupted = False

    def interrupt_cleanup_entry(frame, event, argument):
        nonlocal interrupted
        if (event == 'line' and frame.f_code is capture.unregister_capability_capture_transition.__code__
                and frame.f_lineno == cleanup_line):
            interrupted = True
            sys.settrace(None)
            raise KeyboardInterrupt('cleanup entry')
        return interrupt_cleanup_entry

    try:
        sys.settrace(interrupt_cleanup_entry)
        try:
            with capture.route_capability_thread_streams(io.StringIO(), io.StringIO()):
                pass
        except KeyboardInterrupt:
            pass
        assert interrupted and capture._capability_capture_streams
        with capture.route_capability_thread_streams(io.StringIO(), io.StringIO()):
            pass
        assert not capture._capability_capture_streams
        assert capture._capability_capture_count == 0
        assert sys.stdout is original_out and sys.stderr is original_err
        print('cleanup entry: next capture restored streams and emptied registry')
    finally:
        sys.settrace(original_trace)
        sys.stdout, sys.stderr = original_out, original_err
        importlib.reload(capture)


def capture_pruning_interrupt_case(target=None):
    """Interrupt each pruning line and retry at the next capture boundary."""
    original_out, original_err, original_trace = sys.stdout, sys.stderr, sys.gettrace()
    seen = []
    active = False
    helpers = {capture.collect_capability_capture_owners.__code__,
               capture.capability_capture_references.__code__,
               capture.capability_capture_destinations.__code__,
               capture.capability_capture_unowned.__code__,
               capture.restore_capability_host_streams.__code__,
               capture.restore_capability_owned_streams.__code__}

    def trace_capture_pruning(frame, event, argument):
        nonlocal active
        if frame.f_code is capture.reconcile_capability_capture_registry.__code__ and event == 'call':
            active = True
        if active and event == 'line' and (frame.f_code is capture.reconcile_capability_capture_registry.__code__
                                          or frame.f_code in helpers):
            point = (frame.f_code.co_name, frame.f_lineno)
            if point not in seen:
                seen.append(point)
                if point == target:
                    sys.settrace(None)
                    raise KeyboardInterrupt('pruning interruption')
        return trace_capture_pruning

    try:
        handle = capture.register_capability_capture(threading.get_ident(), io.StringIO(), io.StringIO())
        del handle
        sys.settrace(trace_capture_pruning)
        try:
            with capture.route_capability_thread_streams(io.StringIO(), io.StringIO()):
                pass
        except KeyboardInterrupt:
            assert target in seen
        finally:
            sys.settrace(original_trace)
        with capture.route_capability_thread_streams(io.StringIO(), io.StringIO()):
            pass
        assert not capture._capability_capture_streams
        assert capture._capability_capture_count == 0
        assert sys.stdout is original_out and sys.stderr is original_err
        return seen
    finally:
        sys.settrace(original_trace)
        sys.stdout, sys.stderr = original_out, original_err
        importlib.reload(capture)


def test_capture_pruning_interrupt_sweep():
    points = capture_pruning_interrupt_case()
    assert points
    for point in points:
        capture_pruning_interrupt_case(point)
    print(f'pruning: {len(points)} line events, 0 violations')


def capture_signal_fork_line_case(phase, target=None):
    """Fork from a signal handler on the lifecycle thread at a traced line."""
    host_out, host_err = sys.stdout, sys.stderr
    previous_trace = sys.gettrace()
    previous_signal = signal.getsignal(signal.SIGUSR1)
    points = []
    child = False
    child_status = None
    traced_files = {capture.__file__, ownership_module.__file__, fork_reset.__file__}

    def fork_capture_signal_handler(signum, frame):
        nonlocal child, child_status
        pid = os.fork()
        if pid == 0:
            child = True
            sys.settrace(None)
        else:
            _, child_status = os.waitpid(pid, 0)

    def trace_capture_signal_fork(frame, event, argument):
        if event == 'line' and frame.f_code.co_filename in traced_files:
            point = (frame.f_code.co_name, frame.f_lineno)
            points.append(point)
            if len(points) - 1 == target:
                os.kill(os.getpid(), signal.SIGUSR1)
        return trace_capture_signal_fork

    signal.signal(signal.SIGUSR1, fork_capture_signal_handler)
    try:
        handle = None
        if phase == 'teardown':
            handle = capture.register_capability_capture(threading.get_ident(), io.StringIO(), io.StringIO())
        sys.settrace(trace_capture_signal_fork)
        try:
            if phase == 'install':
                handle = capture.register_capability_capture(threading.get_ident(), io.StringIO(), io.StringIO())
            else:
                capture.unregister_capability_capture(threading.get_ident(), handle)
        finally:
            sys.settrace(previous_trace)
        if phase == 'install':
            if child:
                installed = capture._capability_capture_installed
                originals = sys.stdout is host_out and sys.stderr is host_err
                owned = (installed is not None and sys.stdout is installed[1][0]
                         and sys.stderr is installed[1][1]
                         and capture.capability_capture_handle_registered(
                             capture._capability_capture_streams, threading.get_ident(), handle))
                assert originals or owned
            capture.unregister_capability_capture(threading.get_ident(), handle)
        if child:
            assert sys.stdout is host_out and sys.stderr is host_err
            os._exit(0)
        if target is not None:
            assert child_status is not None and os.waitstatus_to_exitcode(child_status) == 0, (phase, target, points[target], child_status)
        return points
    except BaseException:
        if child:
            import traceback
            traceback.print_exc(file=host_err)
            os._exit(1)
        raise
    finally:
        sys.settrace(previous_trace)
        signal.signal(signal.SIGUSR1, previous_signal)
        sys.stdout, sys.stderr = host_out, host_err
        importlib.reload(capture)


def test_capture_signal_handler_fork_line_sweep():
    if not hasattr(os, 'fork'):
        print('signal fork sweep unavailable: os.fork missing')
        return
    for phase in ('install', 'teardown'):
        points = capture_signal_fork_line_case(phase)
        assert points
        for index in range(len(points)):
            capture_signal_fork_line_case(phase, index)
        print(f'{phase} signal fork: {len(points)} line events, 0 uncovered line events; residual: check-to-assignment bytecodes')


if __name__ == '__main__':
    test_capability_protected_interrupt_sweep()
    test_stdlib_redirect_exit_entry_interrupt()
    test_capture_empty_registry_router_self_heals()
    test_capture_inherited_and_router_destinations()
    test_capture_cleanup_entry_heals()
    test_capture_pruning_interrupt_sweep()
    test_capture_signal_handler_fork_line_sweep()
    print('capture interruption entry and recovery passed')


def capture_recovery_signal_fork_case(phase, first_target, target=None):
    """Fork once to enter recovery and again at each recovered child line."""
    import json
    original_out, original_err, original_trace = sys.stdout, sys.stderr, sys.gettrace()
    original_signal = signal.getsignal(signal.SIGUSR1)
    read_fd, write_fd = os.pipe()
    traced_files = {capture.__file__, ownership_module.__file__, fork_reset.__file__}
    depth, nested_status = 0, None
    points = []
    initial_seen = 0

    def fork_capture_recovery_handler(signum, frame):
        nonlocal depth, nested_status
        pid = os.fork()
        if pid == 0:
            depth += 1
        else:
            _, status = os.waitpid(pid, 0)
            if depth == 1:
                nested_status = status
            else:
                assert os.waitstatus_to_exitcode(status) == 0, (phase, target, status)

    def trace_capture_recovery_fork(frame, event, argument):
        nonlocal initial_seen
        if event != 'line':
            return trace_capture_recovery_fork
        if not depth and frame.f_code.co_filename in traced_files:
            if initial_seen == first_target:
                os.kill(os.getpid(), signal.SIGUSR1)
            initial_seen += 1
        elif depth == 1 and frame.f_code.co_filename in traced_files:
            point = (frame.f_code.co_name, frame.f_lineno)
            points.append(point)
            if len(points) - 1 == target:
                os.kill(os.getpid(), signal.SIGUSR1)
        return trace_capture_recovery_fork

    signal.signal(signal.SIGUSR1, fork_capture_recovery_handler)
    try:
        handle = None
        if phase == 'teardown':
            handle = capture.register_capability_capture(threading.get_ident(), io.StringIO(), io.StringIO())
        sys.settrace(trace_capture_recovery_fork)
        if phase == 'install':
            handle = capture.register_capability_capture(threading.get_ident(), io.StringIO(), io.StringIO())
            capture.unregister_capability_capture(threading.get_ident(), handle)
        else:
            capture.unregister_capability_capture(threading.get_ident(), handle)
        sys.settrace(original_trace)
        assert sys.stdout is original_out and sys.stderr is original_err
        assert not capture._capability_capture_streams and capture._capability_capture_count == 0
        if depth == 2:
            os._exit(0)
        if depth == 1:
            if target is not None:
                assert nested_status is not None and os.waitstatus_to_exitcode(nested_status) == 0, (phase, target, nested_status)
            os.write(write_fd, json.dumps(points).encode())
            os._exit(0)
        os.close(write_fd)
        write_fd = None
        with os.fdopen(read_fd, 'rb') as result:
            read_fd = None
            return json.load(result)
    except BaseException:
        if depth:
            import traceback
            traceback.print_exc(file=original_err)
            os._exit(1)
        raise
    finally:
        sys.settrace(original_trace)
        signal.signal(signal.SIGUSR1, original_signal)
        sys.stdout, sys.stderr = original_out, original_err
        if read_fd is not None:
            os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)
        importlib.reload(capture)


def test_capture_recovery_signal_fork_line_sweep():
    if not hasattr(os, 'fork'):
        print('recovery signal fork sweep unavailable: os.fork missing')
        return
    for phase in ('install', 'teardown'):
        initial_points = capture_signal_fork_line_case(phase)
        cases = {}
        for first_index in range(len(initial_points)):
            points = capture_recovery_signal_fork_case(phase, first_index)
            for index, point in enumerate(points):
                cases.setdefault(tuple(point), (first_index, index))
        assert any(name == 'reset_capability_capture_after_fork_in_module' for name, line in cases)
        for first_index, index in cases.values():
            capture_recovery_signal_fork_case(phase, first_index, index)
        print(f'{phase} recovery signal fork: {len(cases)} distinct line events, 0 violations')


if __name__ == '__main__':
    test_capture_recovery_signal_fork_line_sweep()


def test_capture_unrelated_error_fork_at_reraise():
    """The unrelated-error branches propagate their exception across a fork."""
    if not hasattr(os, 'fork'):
        return
    for phase in ('install', 'teardown'):
        name = ('register_capability_capture_locked' if phase == 'install'
                else 'unregister_capability_capture_owned')
        function = (fork_reset.register_capability_capture_with_fork_recovery if phase == 'install'
                    else fork_reset.unregister_capability_capture_with_fork_recovery)
        source, start = inspect.getsourcelines(function)
        tree = ast.parse(textwrap.dedent(''.join(source)))
        raise_line = start + next(node for node in ast.walk(tree)
                                  if isinstance(node, ast.Raise) and node.exc is None).lineno - 1
        original, original_trace = getattr(capture, name), sys.gettrace()
        original_signal = signal.getsignal(signal.SIGUSR1)
        child, status = False, None
        handle = (capture.register_capability_capture(threading.get_ident(), io.StringIO(), io.StringIO())
                  if phase == 'teardown' else None)

        def raise_capture_unrelated_error(*args):
            raise LookupError('independent capture failure')

        def fork_capture_error_handler(signum, frame):
            nonlocal child, status
            pid = os.fork()
            if pid == 0:
                child = True
            else:
                _, status = os.waitpid(pid, 0)

        def trace_capture_unrelated_reraise(frame, event, argument, code=function.__code__, line=raise_line):
            if event == 'line' and frame.f_code is code and frame.f_lineno == line:
                sys.settrace(None)
                os.kill(os.getpid(), signal.SIGUSR1)
            return trace_capture_unrelated_reraise

        setattr(capture, name, raise_capture_unrelated_error)
        signal.signal(signal.SIGUSR1, fork_capture_error_handler)
        try:
            sys.settrace(trace_capture_unrelated_reraise)
            try:
                if phase == 'install':
                    capture.register_capability_capture(threading.get_ident(), io.StringIO(), io.StringIO())
                else:
                    capture.unregister_capability_capture(threading.get_ident(), handle)
            except LookupError:
                pass
            else:
                raise AssertionError('unrelated failure was swallowed')
            finally:
                sys.settrace(original_trace)
            if child:
                os._exit(0)
            assert status is not None and os.waitstatus_to_exitcode(status) == 0, (phase, status)
        except BaseException:
            if child:
                os._exit(1)
            raise
        finally:
            setattr(capture, name, original)
            signal.signal(signal.SIGUSR1, original_signal)
            if handle is not None:
                capture.unregister_capability_capture(threading.get_ident(), handle)
    print('unrelated error re-raise: both fork injection points passed')


if __name__ == '__main__':
    test_capture_unrelated_error_fork_at_reraise()
