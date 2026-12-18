"""A daemon admission prompt must not crash interpreter shutdown with a real TTY."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-daemon-admission-shutdown-pty-")
import os
import pty
import select
import subprocess
import sys
import threading
from unittest.mock import patch

from _runner_budget_calibration import effective_runner_budget_scale

CHILD_OUTPUT_READ_BYTES = 4096
SHUTDOWN_WAIT_SECONDS = 15 * effective_runner_budget_scale()
EXPECTED_SHUTDOWN_EXIT = 23
CHILD_MODE = "--shutdown-child"
OLD_PREDICATE_MODE = "--old-predicate"
FIXED_READY = b"DAEMON_REFUSED_READY\n"
PROMPT_READY = b"type 'yes' to proceed: "
ACKNOWLEDGEMENT = b"x"


def run_daemon_admission_shutdown_child(ack_descriptor, use_old_predicate):
    from spendguard.analyze.measurement import guard
    from spendguard.manage.admission import gate
    from spendguard.manage.token_operations import current_durable_execution_id

    ready = threading.Event()
    original_input = input

    def signal_real_daemon_input(prompt):
        ready.set()
        return original_input(prompt)

    def invoke_daemon_shutdown_admission():
        try:
            gate._decide({"provider": "test-provider", "model": "test-model", "requests": 1,
                          "in_tok": 1, "out_tok": 1, "out_basis": "measured", "cost": 1.0})
        except gate.SpendGateRefused:
            os.write(sys.stdout.fileno(), FIXED_READY)
            ready.set()

    def original_admission_interactive_predicate():
        return bool(sys.stdin is not None and sys.stdin.isatty()
                    and current_durable_execution_id() is None)

    with patch.object(gate, "_cap", return_value=0.0), \
            patch.object(gate, "_allow", return_value=False), \
            patch.object(gate, "_refuse_metered_active", return_value=False), \
            patch.object(gate, "_calibrate_est", return_value=None), \
            patch.object(gate, "_log"), patch.object(gate, "_submit_receipt"), \
            patch.object(guard, "record_saving"), \
            patch("builtins.input", signal_real_daemon_input):
        if use_old_predicate:
            gate.admission_prompt_is_interactive = original_admission_interactive_predicate
        assert sys.stdin.isatty()
        threading.Thread(target=invoke_daemon_shutdown_admission, daemon=True).start()
        assert ready.wait(SHUTDOWN_WAIT_SECONDS), "daemon did not reach admission decision"
        assert select.select([ack_descriptor], [], [], SHUTDOWN_WAIT_SECONDS)[0], "parent did not acknowledge"
        assert os.read(ack_descriptor, len(ACKNOWLEDGEMENT)) == ACKNOWLEDGEMENT
        raise SystemExit(EXPECTED_SHUTDOWN_EXIT)


def verify_daemon_shutdown_with_pty(use_old_predicate):
    master, slave = pty.openpty()
    ack_read, ack_write = os.pipe()
    command = [sys.executable, __file__, CHILD_MODE, str(ack_read)]
    if use_old_predicate:
        command.append(OLD_PREDICATE_MODE)
    try:
        child = subprocess.Popen(command, stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 pass_fds=(ack_read,))
        os.close(slave)
        os.close(ack_read)
        expected_ready = PROMPT_READY if use_old_predicate else FIXED_READY
        output = b""
        while expected_ready not in output:
            assert select.select([child.stdout], [], [], SHUTDOWN_WAIT_SECONDS)[0], "child readiness timed out"
            chunk = os.read(child.stdout.fileno(), CHILD_OUTPUT_READ_BYTES)
            assert chunk, f"child exited before readiness: {child.stderr.read()!r}"
            output += chunk
        os.write(ack_write, ACKNOWLEDGEMENT)
        remaining, errors = child.communicate(timeout=SHUTDOWN_WAIT_SECONDS)
        return child.returncode, output + remaining, errors
    finally:
        os.close(master)
        os.close(ack_write)


if __name__ == "__main__":
    if CHILD_MODE in sys.argv:
        run_daemon_admission_shutdown_child(int(sys.argv[2]), OLD_PREDICATE_MODE in sys.argv)
    else:
        old_mode = OLD_PREDICATE_MODE in sys.argv
        exit_code, stdout, stderr = verify_daemon_shutdown_with_pty(old_mode)
        if old_mode:
            print(f"old exit={exit_code}; fatal={'Fatal Python error' in stderr.decode(errors='replace')}")
        assert exit_code == EXPECTED_SHUTDOWN_EXIT, (exit_code, stdout, stderr)
        print(f"passed: daemon admission shutdown exits {exit_code} with PTY stdin")
