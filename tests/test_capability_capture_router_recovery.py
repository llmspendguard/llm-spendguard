"""Router installation and ownership recover without corrupting host streams."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-capture-router-recovery-")
import importlib
import io
import sys
from contextlib import contextmanager
from types import ModuleType
from unittest.mock import patch

from spendguard.interface import capability_thread_capture as capture

_CAPTURE_FIRST_THREAD = -1
_CAPTURE_SECOND_THREAD = -2
_CAPTURE_TEXT = "unowned output"


@contextmanager
def capture_interruption_injection(failure_point, stream_type, capture_map):
    if failure_point == "between_streams":
        original_type = sys.__class__
        sys.__class__ = stream_type
        try:
            yield
        finally:
            sys.__class__ = original_type
    else:
        with patch.object(capture, "_capability_capture_streams", capture_map):
            yield


def capture_install_interrupt_case(failure_point):
    original_out, original_err = sys.stdout, sys.stderr
    class InterruptingCaptureMap(dict):
        def __setitem__(self, key, value):
            super().__setitem__(key, value)
            raise KeyboardInterrupt("capture map interrupted")

    class InterruptingStreamModule(ModuleType):
        def __setattr__(self, name, value):
            if name == "stderr" and isinstance(value, capture.CapabilityThreadStreamRouter):
                raise KeyboardInterrupt("second router interrupted")
            super().__setattr__(name, value)

    try:
        with capture_interruption_injection(failure_point, InterruptingStreamModule, InterruptingCaptureMap()):
            try:
                capture.register_capability_capture(_CAPTURE_FIRST_THREAD, io.StringIO(), io.StringIO())
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError("injected interruption did not occur")
            assert sys.stdout is original_out and sys.stderr is original_err
            assert capture._capability_capture_count == 0
            assert not capture._capability_capture_streams
    finally:
        sys.stdout, sys.stderr = original_out, original_err
        importlib.reload(capture)


def capture_registration_handoff_interrupt_case():
    original_out, original_err = sys.stdout, sys.stderr
    original_trace = sys.gettrace()

    def interrupt_capture_handoff(frame, event, argument):
        if (event == "line" and frame.f_code is capture.route_capability_thread_streams.__wrapped__.__code__
                and isinstance(sys.stdout, capture.CapabilityThreadStreamRouter)):
            sys.settrace(None)
            raise KeyboardInterrupt("registration handoff interrupted")
        return interrupt_capture_handoff

    try:
        sys.settrace(interrupt_capture_handoff)
        try:
            with capture.route_capability_thread_streams(io.StringIO(), io.StringIO()):
                pass
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("injected handoff interruption did not occur")
        assert sys.stdout is original_out and sys.stderr is original_err
        assert capture._capability_capture_count == 0
    finally:
        sys.settrace(original_trace)
        sys.stdout, sys.stderr = original_out, original_err
        importlib.reload(capture)


def capture_foreign_stream_case(stream_name):
    original_out, original_err = sys.stdout, sys.stderr
    foreign = io.StringIO()
    try:
        previous = capture.register_capability_capture(_CAPTURE_FIRST_THREAD, io.StringIO(), io.StringIO())
        setattr(sys, stream_name, foreign)
        capture.unregister_capability_capture(_CAPTURE_FIRST_THREAD, previous)
        assert getattr(sys, stream_name) is foreign
        other = original_err if stream_name == "stdout" else original_out
        assert getattr(sys, "stderr" if stream_name == "stdout" else "stdout") is other
    finally:
        sys.stdout, sys.stderr = original_out, original_err
        importlib.reload(capture)


def capture_restoration_failure_case(stream_name):
    original_out, original_err = sys.stdout, sys.stderr

    class FailingRestoreModule(ModuleType):
        def __setattr__(self, name, value):
            if name == stream_name and value is (original_out if name == "stdout" else original_err):
                raise RuntimeError("stream restoration failed")
            super().__setattr__(name, value)

    try:
        previous = capture.register_capability_capture(_CAPTURE_FIRST_THREAD, io.StringIO(), io.StringIO())
        original_type = sys.__class__
        sys.__class__ = FailingRestoreModule
        try:
            try:
                capture.unregister_capability_capture(_CAPTURE_FIRST_THREAD, previous)
            except RuntimeError:
                pass
            else:
                raise AssertionError("injected restoration failure did not occur")
        finally:
            sys.__class__ = original_type
        other = original_err if stream_name == "stdout" else original_out
        assert getattr(sys, "stderr" if stream_name == "stdout" else "stdout") is other
        assert capture._capability_capture_count == 0
    finally:
        sys.stdout, sys.stderr = original_out, original_err
        importlib.reload(capture)


def capture_contention_host_stderr_case():
    original_out, original_err = sys.stdout, sys.stderr
    host_out, host_err = io.StringIO(), io.StringIO()
    sys.stdout, sys.stderr = host_out, host_err
    try:
        first = capture.register_capability_capture(_CAPTURE_FIRST_THREAD, io.StringIO(), io.StringIO())
        second = capture.register_capability_capture(_CAPTURE_SECOND_THREAD, io.StringIO(), io.StringIO())
        sys.stdout.write(_CAPTURE_TEXT)
        sys.stderr.write(_CAPTURE_TEXT)
        capture.unregister_capability_capture(_CAPTURE_SECOND_THREAD, second)
        capture.unregister_capability_capture(_CAPTURE_FIRST_THREAD, first)
        assert host_out.getvalue() == ""
        assert host_err.getvalue() == _CAPTURE_TEXT * 2
    finally:
        sys.stdout, sys.stderr = original_out, original_err
        importlib.reload(capture)


if __name__ == "__main__":
    cases = {
        "between_streams": lambda: capture_install_interrupt_case("between_streams"),
        "before_count": lambda: capture_install_interrupt_case("before_count"),
        "handoff": capture_registration_handoff_interrupt_case,
        "foreign_stdout": lambda: capture_foreign_stream_case("stdout"),
        "foreign_stderr": lambda: capture_foreign_stream_case("stderr"),
        "restore_stdout": lambda: capture_restoration_failure_case("stdout"),
        "restore_stderr": lambda: capture_restoration_failure_case("stderr"),
        "contention": capture_contention_host_stderr_case,
    }
    for case in sys.argv[1:] or cases:
        cases[case]()
        print(f"capture router recovery {case} passed")
