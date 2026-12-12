"""A failed registration is retried, while success is cached until fork."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gate-registration-retry-after-failure-")
import os
import sys
import threading
from unittest import mock

from spendguard.manage.admission import gate
from spendguard.platform import platform_accessors

FAILURE_DIAGNOSTIC = "registration failed"
CHILD_SUCCESS = b"registered"
FAILURE_EXCEPTION = "registration exception"


def verify_gate_registration_retry_after_failure():
    attempts = []
    diagnostics = []

    def register_with_one_failure(*, diagnostic_stream):
        attempts.append(None)
        if len(attempts) == 1:
            print(FAILURE_DIAGNOSTIC, file=diagnostic_stream)
            return False
        return True

    def collect_registration_diagnostic(*, exception, captured_stderr):
        diagnostics.append((exception, captured_stderr))

    with mock.patch.object(platform_accessors, "resolve_register_enforcing_interpreter", register_with_one_failure), \
            mock.patch.object(platform_accessors, "resolve_record_enforcing_interpreter_registration_failure",
                              collect_registration_diagnostic):
        gate._reset_gate_registration_after_fork()
        gate.install()
        assert diagnostics == [(None, FAILURE_DIAGNOSTIC + "\n")], diagnostics
        gate.install()
        assert len(attempts) == 2, f"registration was not retried: {len(attempts)} attempts"
        gate.install()
        assert len(attempts) == 2, "successful registration was attempted again"
        if hasattr(os, "fork"):
            read_fd, write_fd = os.pipe()
            gate._gate_registration_lock.acquire()
            gate._gate_registration_owner = threading.get_ident()
            pid = os.fork()
            if pid == 0:
                try:
                    os.close(read_fd)
                    assert gate._gate_registration_owner is None
                    gate.install()
                    if len(attempts) == 3:
                        os.write(write_fd, CHILD_SUCCESS)
                finally:
                    os._exit(0)
            gate._gate_registration_owner = None
            gate._gate_registration_lock.release()
            os.close(write_fd)
            try:
                child_result = os.read(read_fd, len(CHILD_SUCCESS))
                _, status = os.waitpid(pid, 0)
            finally:
                os.close(read_fd)
            assert os.waitstatus_to_exitcode(status) == 0 and child_result == CHILD_SUCCESS, \
                "forked process did not register"


def verify_gate_registration_retry_after_exception():
    diagnostics = []
    failure = RuntimeError(FAILURE_EXCEPTION)
    with mock.patch.object(platform_accessors, "resolve_register_enforcing_interpreter",
                           side_effect=[failure, True]) as register, \
            mock.patch.object(platform_accessors, "resolve_record_enforcing_interpreter_registration_failure",
                              side_effect=lambda **kwargs: diagnostics.append(kwargs)):
        gate._reset_gate_registration_after_fork()
        gate.install()
        gate.install()
        gate.install()
        assert register.call_count == 2, f"exception retry count: {register.call_count}"
        assert diagnostics == [{"exception": failure, "captured_stderr": ""}], diagnostics


def verify_gate_registration_requires_confirmed_success():
    with mock.patch.object(platform_accessors, "resolve_register_enforcing_interpreter",
                           side_effect=[None, True]) as register:
        gate._reset_gate_registration_after_fork()
        gate.install()
        gate.install()
        gate.install()
        assert register.call_count == 2, f"unconfirmed registration retry count: {register.call_count}"


def sweep_gate_registration_claim_interruptions(target=None):
    """Interrupt each executed registration line before cleanup and check retryability."""
    original_trace = sys.gettrace()
    seen = []
    function = gate._register_interpreter_once_with_reentry_guard

    def trace_gate_registration_claim(frame, event, argument):
        if event == 'line' and frame.f_code is function.__code__:
            # Cleanup itself cannot protect against a second interruption.
            if frame.f_lineno >= cleanup_line:
                return trace_gate_registration_claim
            if frame.f_lineno not in seen:
                seen.append(frame.f_lineno)
            if frame.f_lineno == target:
                sys.settrace(None)
                raise KeyboardInterrupt('registration claim interruption')
        return trace_gate_registration_claim

    import ast
    import inspect
    import textwrap
    source, start = inspect.getsourcelines(function)
    tree = ast.parse(textwrap.dedent(''.join(source)))
    protected = next(node for node in ast.walk(tree) if isinstance(node, ast.Try))
    cleanup_line = start + protected.finalbody[0].lineno - 1 if protected.finalbody else start + len(source)
    gate._reset_gate_registration_after_fork()
    try:
        with mock.patch.object(gate, '_register_installing_enforcing_interpreter', return_value=True) as register:
            sys.settrace(trace_gate_registration_claim)
            try:
                function()
            except KeyboardInterrupt:
                assert target in seen
            finally:
                sys.settrace(original_trace)
            assert gate._gate_registration_owner is None, target
            function()
            assert gate._gate_registration_attempted and register.call_count >= 1, target
        return seen
    finally:
        sys.settrace(original_trace)
        gate._reset_gate_registration_after_fork()


def verify_gate_registration_protected_line_sweep():
    points = sweep_gate_registration_claim_interruptions()
    assert points
    for point in points:
        sweep_gate_registration_claim_interruptions(point)
    print(f'registration: {len(points)} line events, 0 violations')


if __name__ == "__main__":
    verify_gate_registration_retry_after_failure()
    verify_gate_registration_retry_after_exception()
    verify_gate_registration_requires_confirmed_success()
    verify_gate_registration_protected_line_sweep()
    print("gate registration retry and fork: PASS")
