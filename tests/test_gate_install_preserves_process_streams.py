"""Exercise overlapping gate registration without a provider or a real ledger."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gate-install-preserves-process-streams-")
import concurrent.futures
import atexit
import ast
import contextlib
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import traceback
import types
from unittest.mock import patch

THREAD_COUNT = 8
WAIT_SECONDS = 20
STDOUT_SENTINEL = "gate-registration-stdout-survives"
STDERR_SENTINEL = "gate-registration-stderr-survives"
CHILD_FLAG = "--registration-child"
PUBLIC_CHILD_FLAG = "--public-gate-child"
ORIGIN_GATE_ENV = "SPENDGUARD_TEST_ORIGIN_GATE"
REGISTRATION_CROSSING_WAIT_SECONDS = 2
METERED_RESPONSE = types.SimpleNamespace(id="transport-stub-response")
METERED_MODEL = "gpt-5.5"
METERED_TOKEN_LIMIT = 10

isolated_home = tempfile.mkdtemp(prefix="spendguard-agent-registration-")
os.environ["SPENDGUARD_HOME"] = isolated_home
atexit.register(shutil.rmtree, isolated_home)


def load_origin_registration_if_requested(gate):
    """Exercise the exact original function in the same surrounding gate module."""
    source_path = os.environ.get(ORIGIN_GATE_ENV)
    if source_path:
        with open(source_path, encoding="utf-8") as source:
            tree = ast.parse(source.read(), filename=source_path)
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name in {"_register_installing_enforcing_interpreter", "install"}]
        assert len(functions) == 2
        gate.__dict__["contextlib"] = contextlib
        exec(compile(ast.Module(body=functions, type_ignores=[]), source_path, "exec"), gate.__dict__)


def exercise_public_concurrent_first_calls():
    import spendguard
    from openai.resources import files

    gate = importlib.import_module("spendguard.manage.admission.gate")
    fleet = importlib.import_module("spendguard.platform.platform_accessors")
    load_origin_registration_if_requested(gate)
    if hasattr(gate, "_gate_registration_attempted"):
        gate._gate_registration_attempted = False
    original_stdout, original_stderr = sys.stdout, sys.stderr
    barrier = threading.Barrier(THREAD_COUNT)
    first_entered, second_entered = threading.Event(), threading.Event()
    release_first, release_second, first_completed = threading.Event(), threading.Event(), threading.Event()
    entry_lock = threading.Lock()
    entry_count = 0

    def stub_registration(*args, **kwargs):
        nonlocal entry_count
        with entry_lock:
            entry_count += 1
            entry = entry_count
        if entry == 1:
            first_entered.set()
            assert release_first.wait(WAIT_SECONDS)
        elif entry == 2:
            second_entered.set()
            assert release_second.wait(WAIT_SECONDS)
        return True

    def stub_transport(*args, **kwargs):
        return METERED_RESPONSE

    fleet.resolve_register_enforcing_interpreter = stub_registration
    files.Files.create = stub_transport
    register = gate._register_installing_enforcing_interpreter

    def observed_registration():
        result = register()
        first_completed.set()
        return result

    gate._register_installing_enforcing_interpreter = observed_registration

    def first_gated_call():
        barrier.wait(timeout=WAIT_SECONDS)
        spendguard.require()
        assert getattr(files.Files.create, "_spend_gated", False)
        request = {"body": {"model": METERED_MODEL, "messages": [], "max_tokens": METERED_TOKEN_LIMIT}}
        payload = io.BytesIO(json.dumps(request).encode())
        assert files.Files.create(None, file=payload, purpose="batch") == METERED_RESPONSE

    with concurrent.futures.ThreadPoolExecutor(max_workers=THREAD_COUNT) as executor:
        futures = [executor.submit(first_gated_call) for _ in range(THREAD_COUNT)]
        assert first_entered.wait(WAIT_SECONDS)
        second_entered.wait(REGISTRATION_CROSSING_WAIT_SECONDS)
        release_first.set()
        assert first_completed.wait(WAIT_SECONDS)
        release_second.set()
        for future in futures:
            future.result(timeout=WAIT_SECONDS)
    assert sys.stderr is original_stderr, "public gated calls replaced process stderr"
    assert sys.stdout is original_stdout, "public gated calls replaced process stdout"
    print(STDOUT_SENTINEL, flush=True)
    print(STDERR_SENTINEL, file=sys.stderr, flush=True)


def exercise_simultaneous_registration_streams():
    gate = importlib.import_module("spendguard.manage.admission.gate")
    fleet = importlib.import_module("spendguard.platform.platform_accessors")
    original_stdout, original_stderr = sys.stdout, sys.stderr
    barrier = threading.Barrier(THREAD_COUNT)

    def concurrent_registration():
        barrier.wait(timeout=WAIT_SECONDS)
        gate._register_installing_enforcing_interpreter()

    fleet.resolve_register_enforcing_interpreter = lambda **kwargs: None
    with concurrent.futures.ThreadPoolExecutor(max_workers=THREAD_COUNT) as executor:
        futures = [executor.submit(concurrent_registration) for _ in range(THREAD_COUNT)]
        for future in futures:
            future.result(timeout=WAIT_SECONDS)
    assert sys.stderr is original_stderr
    assert sys.stdout is original_stdout


def exercise_crossed_registration_streams():
    gate = importlib.import_module("spendguard.manage.admission.gate")
    load_origin_registration_if_requested(gate)
    fleet = importlib.import_module("spendguard.platform.platform_accessors")
    original_stdout, original_stderr = sys.stdout, sys.stderr
    first_entered, second_entered = threading.Event(), threading.Event()
    release_first, release_second = threading.Event(), threading.Event()
    entry_lock = threading.Lock()
    entry_count = 0

    def controlled_registration(*args, **kwargs):
        nonlocal entry_count
        with entry_lock:
            entry_count += 1
            entry = entry_count
        if entry == 1:
            first_entered.set()
            assert release_first.wait(WAIT_SECONDS)
        else:
            second_entered.set()
            assert release_second.wait(WAIT_SECONDS)

    fleet.resolve_register_enforcing_interpreter = controlled_registration
    with concurrent.futures.ThreadPoolExecutor(max_workers=THREAD_COUNT) as executor:
        first = executor.submit(gate._register_installing_enforcing_interpreter)
        assert first_entered.wait(WAIT_SECONDS)
        second = executor.submit(gate._register_installing_enforcing_interpreter)
        assert second_entered.wait(WAIT_SECONDS)
        release_first.set()
        first.result(timeout=WAIT_SECONDS)
        release_second.set()
        second.result(timeout=WAIT_SECONDS)
    assert sys.stderr is original_stderr, "gate registration replaced process stderr"
    assert sys.stdout is original_stdout, "gate registration replaced process stdout"
    print(STDOUT_SENTINEL, flush=True)
    print(STDERR_SENTINEL, file=sys.stderr, flush=True)


def verify_registration_diagnostics_use_explicit_stream():
    gate = importlib.import_module("spendguard.manage.admission.gate")
    fleet = importlib.import_module("spendguard.platform.platform_accessors")
    diagnostic = "registration diagnostic"
    failures = []

    def report_registration_diagnostic(*, diagnostic_stream):
        print(diagnostic, file=diagnostic_stream)

    fleet.resolve_register_enforcing_interpreter = report_registration_diagnostic
    fleet.resolve_record_enforcing_interpreter_registration_failure = lambda **details: failures.append(details)
    gate._register_installing_enforcing_interpreter()
    assert len(failures) == 1
    assert failures[0]["exception"] is None
    assert failures[0]["captured_stderr"].strip() == diagnostic


def verify_registration_callee_marker_stays_in_diagnostics():
    gate = importlib.import_module("spendguard.manage.admission.gate")
    fleet = importlib.import_module("spendguard.platform.platform_accessors")
    marker = "registration-callee-marker"
    failures = []
    process_stdout, process_stderr = io.StringIO(), io.StringIO()

    def write_registration_marker(**kwargs):
        print(marker, file=kwargs.get("diagnostic_stream") or sys.stderr)

    with patch.object(fleet, "resolve_register_enforcing_interpreter", write_registration_marker), \
            patch.object(fleet, "resolve_record_enforcing_interpreter_registration_failure",
                         lambda **details: failures.append(details)), \
            contextlib.redirect_stdout(process_stdout), contextlib.redirect_stderr(process_stderr):
        gate._register_installing_enforcing_interpreter()
    assert failures[0]["captured_stderr"].strip() == marker
    assert not process_stdout.getvalue() and not process_stderr.getvalue()


def verify_fleet_registration_diagnostic_reaches_doctor():
    gate = importlib.import_module("spendguard.manage.admission.gate")
    accessors = importlib.import_module("spendguard.platform.platform_accessors")
    fleet = importlib.import_module("spendguard.platform.fleet")
    original = sys.stderr
    diagnostic = "fleet registration unavailable"
    with patch.object(fleet, "_fleet_db", side_effect=OSError(diagnostic)), \
            patch.object(accessors, "resolve_register_enforcing_interpreter", fleet.register_enforcing_interpreter), \
            patch.object(accessors, "resolve_record_enforcing_interpreter_registration_failure",
                         fleet.record_enforcing_interpreter_registration_failure):
        gate._register_installing_enforcing_interpreter()
        assert diagnostic in fleet.enforcing_interpreter_registration_status()["error"]
        assert sys.stderr is original


def verify_registration_child_streams(child_flag):
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-streams-") as home:
        env = os.environ.copy()
        env["SPENDGUARD_HOME"] = home
        result = subprocess.run([sys.executable, __file__, child_flag], env=env, capture_output=True, text=True,
                                timeout=WAIT_SECONDS * THREAD_COUNT, check=False)
        assert result.returncode == 0, f"child failed: {result.stderr}\n{result.stdout}"
        assert STDOUT_SENTINEL in result.stdout
        assert STDERR_SENTINEL in result.stderr
        assert "fleet registration unavailable" not in result.stderr


if __name__ == "__main__":
    if CHILD_FLAG in sys.argv or PUBLIC_CHILD_FLAG in sys.argv:
        try:
            if PUBLIC_CHILD_FLAG in sys.argv:
                exercise_public_concurrent_first_calls()
            else:
                exercise_crossed_registration_streams()
                verify_registration_diagnostics_use_explicit_stream()
                verify_registration_callee_marker_stays_in_diagnostics()
                verify_fleet_registration_diagnostic_reaches_doctor()
        except BaseException:
            traceback.print_exc(file=sys.__stderr__)
            raise
    else:
        verify_registration_child_streams(PUBLIC_CHILD_FLAG)
        verify_registration_child_streams(CHILD_FLAG)
        print("gate registration streams: PASS")
