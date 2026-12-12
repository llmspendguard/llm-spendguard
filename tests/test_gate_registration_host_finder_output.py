"""Registration preserves host finder output and collects its own failure diagnostic."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gate-registration-host-finder-output-")
import contextlib
import importlib
import io
import subprocess
import sys
import threading
from unittest.mock import patch

FINDER_MARKER = "host distribution finder marker"
FAILURE_MARKER = "registration database failure marker"
REENTRY_CHILD_ARG = "--reentry-child"
REENTRY_TIMEOUT_SECONDS = 15
WORKER_CHILD_ARG = "--worker-child"


class RegistrationHostFinder:
    def find_distributions(self, context):
        print(FINDER_MARKER, file=sys.stderr)
        return iter(())


class RegistrationReenteringFinder:
    def __init__(self):
        self.reentered = False

    def find_distributions(self, context):
        from spendguard.manage.admission import gate
        if getattr(gate, "_gate_registration_owner", threading.get_ident()) is not None and not self.reentered:
            self.reentered = True
            gate.install()
        return iter(())


class RegistrationJoiningFinder:
    def __init__(self):
        self.joined = False
        self.completed = False

    def find_distributions(self, context):
        from spendguard.manage.admission import gate
        if gate._gate_registration_owner is not None and not self.joined:
            self.joined = True
            worker = threading.Thread(target=gate.require, daemon=True)
            worker.start()
            worker.join(REENTRY_TIMEOUT_SECONDS / 3)
            self.completed = not worker.is_alive()
        return iter(())


def verify_registration_reentering_finder():
    result = subprocess.run([sys.executable, __file__, REENTRY_CHILD_ARG], capture_output=True,
                            text=True, timeout=REENTRY_TIMEOUT_SECONDS)
    assert result.returncode == 0, result.stderr


def exercise_registration_reentering_finder():
    from spendguard.manage.admission import gate
    from spendguard.platform import fleet, platform_accessors

    gate._reset_gate_registration_after_fork()
    finder = RegistrationReenteringFinder()
    with patch.object(sys, "meta_path", [finder, *sys.meta_path]), \
            patch.object(fleet, "_fleet_db", side_effect=OSError(FAILURE_MARKER)), \
            patch.object(platform_accessors, "resolve_register_enforcing_interpreter", fleet.register_enforcing_interpreter):
        gate.install()
    assert finder.reentered


def verify_registration_joining_finder():
    result = subprocess.run([sys.executable, __file__, WORKER_CHILD_ARG], capture_output=True,
                            text=True, timeout=REENTRY_TIMEOUT_SECONDS)
    assert result.returncode == 0, result.stderr


def exercise_registration_joining_finder():
    from spendguard.manage.admission import gate
    from spendguard.platform import fleet, platform_accessors

    gate._reset_gate_registration_after_fork()
    finder = RegistrationJoiningFinder()
    with patch.object(sys, "meta_path", [finder, *sys.meta_path]), \
            patch.object(gate, "_enforcement_armed", return_value=True), \
            patch.object(fleet, "_fleet_db", side_effect=OSError(FAILURE_MARKER)), \
            patch.object(platform_accessors, "resolve_register_enforcing_interpreter", fleet.register_enforcing_interpreter):
        gate.install()
    assert finder.joined and finder.completed, "finder worker blocked in require"


def verify_registration_preserves_host_finder_output():
    gate = importlib.import_module("spendguard.manage.admission.gate")
    fleet = importlib.import_module("spendguard.platform.fleet")
    accessors = importlib.import_module("spendguard.platform.platform_accessors")
    process_stderr = io.StringIO()
    with contextlib.redirect_stderr(process_stderr), \
            patch.object(sys, "meta_path", [RegistrationHostFinder(), *sys.meta_path]), \
            patch.object(fleet, "_fleet_db", side_effect=OSError(FAILURE_MARKER)), \
            patch.object(accessors, "resolve_register_enforcing_interpreter", fleet.register_enforcing_interpreter), \
            patch.object(accessors, "resolve_record_enforcing_interpreter_registration_failure",
                         fleet.record_enforcing_interpreter_registration_failure):
        gate._register_installing_enforcing_interpreter()
        assert FAILURE_MARKER in fleet.enforcing_interpreter_registration_status()["error"]
    assert FINDER_MARKER in process_stderr.getvalue()
    assert FAILURE_MARKER not in process_stderr.getvalue()


if __name__ == "__main__":
    if REENTRY_CHILD_ARG in sys.argv:
        exercise_registration_reentering_finder()
    elif WORKER_CHILD_ARG in sys.argv:
        exercise_registration_joining_finder()
    else:
        verify_registration_preserves_host_finder_output()
        verify_registration_reentering_finder()
        verify_registration_joining_finder()
        print("registration host finder output and reentry: PASS")
