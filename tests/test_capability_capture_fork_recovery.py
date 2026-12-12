"""Forked children discard all inherited capture lifecycle state."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-capture-fork-recovery-")
import ast
import io
import multiprocessing
import os
import sys
import threading
from pathlib import Path

from spendguard.interface import capability_thread_capture as capture
from spendguard.interface import capability_capture_fork_reset as fork_reset

_CAPTURE_FORK_WATCHDOG_SECONDS = 5
_CAPTURE_CHILD_MARKER = 'child capture output'


def check_capture_fork_state_coverage():
    trees = [ast.parse(Path(module.__file__).read_text()) for module in (capture, fork_reset)]
    state = set()
    reset = None
    for tree in trees:
        for node in tree.body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                state.update(target.id for target in targets if isinstance(target, ast.Name)
                             and (not target.id.isupper() or not isinstance(node.value, ast.Constant)))
            if isinstance(node, ast.FunctionDef) and node.name == 'reset_capability_capture_after_fork_in_module':
                reset = node
        state.update(name for node in ast.walk(tree) if isinstance(node, ast.Global) for name in node.names)
    assert reset is not None
    assigned = {node.attr for node in ast.walk(reset) if isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name) and node.value.id == 'capture'
                and isinstance(node.ctx, ast.Store)}
    assert state == assigned, (state, assigned)


def probe_capture_fork_child(original_stdout, original_stderr, boundary, original):
    if boundary:
        setattr(capture, boundary, original)
    assert capture._capability_capture_count == 0
    assert not capture._capability_capture_transitions
    assert sys.stdout is original_stdout and sys.stderr is original_stderr
    entered, release = threading.Event(), threading.Event()
    outputs = [io.StringIO(), io.StringIO()]
    def second_capture():
        with capture.route_capability_thread_streams(outputs[1], io.StringIO()):
            entered.set()
            assert release.wait(_CAPTURE_FORK_WATCHDOG_SECONDS)
            print(_CAPTURE_CHILD_MARKER)
    with capture.route_capability_thread_streams(outputs[0], io.StringIO()):
        thread = threading.Thread(target=second_capture)
        thread.start()
        assert entered.wait(_CAPTURE_FORK_WATCHDOG_SECONDS)
    release.set()
    thread.join(_CAPTURE_FORK_WATCHDOG_SECONDS)
    assert not thread.is_alive()
    assert outputs[1].getvalue().strip() == _CAPTURE_CHILD_MARKER
    assert sys.stdout is original_stdout and sys.stderr is original_stderr


def exercise_capture_fork_at_boundary(boundary):
    original_stdout, original_stderr = sys.stdout, sys.stderr
    entered, release = threading.Event(), threading.Event()
    other_entered = threading.Event()
    original = getattr(capture, boundary) if boundary else None
    def pause_transition(*args):
        entered.set()
        assert release.wait(_CAPTURE_FORK_WATCHDOG_SECONDS)
        return original(*args)
    def owner_capture(ready):
        with capture.route_capability_thread_streams(io.StringIO(), io.StringIO()):
            if boundary is None:
                ready.set()
                assert release.wait(_CAPTURE_FORK_WATCHDOG_SECONDS)
    if boundary:
        setattr(capture, boundary, pause_transition)
    owner = threading.Thread(target=owner_capture, args=(entered,))
    other = threading.Thread(target=owner_capture, args=(other_entered,)) if boundary is None else None
    child = multiprocessing.get_context('fork').Process(
        target=probe_capture_fork_child, args=(original_stdout, original_stderr, boundary, original))
    owner.start()
    try:
        assert entered.wait(_CAPTURE_FORK_WATCHDOG_SECONDS)
        if other is not None:
            other.start()
            assert other_entered.wait(_CAPTURE_FORK_WATCHDOG_SECONDS)
        child.start()
        child.join(_CAPTURE_FORK_WATCHDOG_SECONDS)
        assert not child.is_alive(), 'child blocked on inherited capture lock'
        assert child.exitcode == 0, child.exitcode
    finally:
        if child.pid is not None and child.is_alive():
            child.kill()
            child.join(_CAPTURE_FORK_WATCHDOG_SECONDS)
        release.set()
        owner.join(_CAPTURE_FORK_WATCHDOG_SECONDS)
        if other is not None and other.ident is not None:
            other.join(_CAPTURE_FORK_WATCHDOG_SECONDS)
        if boundary:
            setattr(capture, boundary, original)


def test_capture_fork_recovery():
    check_capture_fork_state_coverage()
    if not hasattr(os, 'fork'):
        return
    for boundary in ('install_capability_host_routers', 'restore_capability_final_capture', None):
        exercise_capture_fork_at_boundary(boundary)


if __name__ == '__main__':
    test_capture_fork_recovery()
    print('capture fork recovery passed')
