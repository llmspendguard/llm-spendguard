#!/usr/bin/env python3
"""Run isolated offline files in a bounded pool, streaming completed verdicts.

Use --sequential for the original chunk loop, --chunk i/N for a single CI subset,
or --write-manifest --shard-count N to promote complete local timing evidence.
Full runs atomically record durations without modifying the committed manifest.
"""
import argparse
import ast
import contextlib
import fcntl
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import glob
import hashlib
import json
import os
import pwd
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
TESTS = os.path.join(REPO, "tests")
sys.path.insert(0, TESTS)
sys.path.insert(0, HERE)

CATALOG_DATABASE_BUILDER_PATH = os.path.join(REPO, "scripts", "catalog", "build_catalog_db.py")


def ensure_reference_catalog_for_chunked_children():
    """Build the gitignored catalog.sqlite from seed BEFORE this module imports spendguard.

    The chunk children run as plain scripts, so tests/conftest.py's build hook never fires for them; the
    parent guarantees the disposable SQLite artifact once here. It must run before the ``spendguard.config``
    import below — a missing catalog floor makes spendguard unimportable (pricing.py reads the catalog at
    import time). Delegates to the single builder (build_catalog_db.ensure_catalog_database) — idempotent
    and atomic, a no-op once the file is fresh.
    """
    import importlib.util
    specification = importlib.util.spec_from_file_location(
        "spendguard_catalog_builder_for_chunked", CATALOG_DATABASE_BUILDER_PATH)
    builder_module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(builder_module)
    builder_module.ensure_catalog_database()


ensure_reference_catalog_for_chunked_children()

from _real_registry_guard import (  # noqa: E402
    assert_no_home_fleet_registry,
)
from spendguard.store.call_corpus.content_compression import COMPRESSED_READ_AUDIT_PATH_ENV  # noqa: E402
from spendguard.store.configuration.ledger_transient_connection import COMPRESSED_READ_DEBUG_ENV  # noqa: E402

RUNNER_COMPRESSED_READ_AUDIT_NAME = "compressed-read-audit.jsonl"
from _gate_shard_plan import (  # noqa: E402
    GATE_SHARD_MANIFEST_FILENAME, GATE_SHARD_MINIMUM_COUNT,
    GATE_SHARD_SCHEMA_VERSION, GateShardEvidenceError, validate_gate_shard_manifest,
)
from _runner_budget_calibration import (  # noqa: E402
    RUNNER_BUDGET_SCALE_ENV,
    measure_isolated_runner_budget_scale,
)
from _runner_script_verdict import runner_script_failed  # noqa: E402
from defined_case_reachability_guard import defined_case_reachability_failures  # noqa: E402
from spendguard.config import CLI_TEST_OFFLINE_ENVIRONMENT_KEY, CLI_TEST_OFFLINE_ENABLED_VALUE  # noqa: E402
from spendguard.manage.admission.budget_ledger_access import SPENDGUARD_STATE_APP_NAME  # noqa: E402
from platformdirs import user_cache_path  # noqa: E402
from spendguard.platform.host_scheduler_boundary import HOST_SCHEDULER_REDIRECT_ENV  # noqa: E402
from spendguard.store.configuration.capability_catalog_settings import CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY  # noqa: E402
from spendguard.store.configuration.isolated_sqlite_audit import (  # noqa: E402
    HOST_TEST_SLOTS_DIRECTORY, HOST_TEST_SLOT_FILE_TEMPLATE,
)

DEFAULT_MAX_PARALLEL = max(1, (os.cpu_count() or 2) - 2)
LOCAL_DURATION_CACHE = os.path.join(REPO, ".test_durations.local.json")
DEFAULT_CHUNK_COUNT = 6
SLOWEST_FILE_COUNT = 10
CHUNKED_DURATION_CACHE_OWNER = "spendguard.chunked_suite.duration_cache"
CHUNKED_NODEID_TEMPLATE = "tests/test_runner.py::test_script[{}]"
GATE_RUNNER_DISABLE_ENV_NAME = "GATE_DISABLE"
CHUNKED_CHAOS_DIRECTORY = os.path.join(TESTS, "chaos")
CHUNKED_CATALOG_DIRECTORY_PREFIX = "spendguard-suite-catalog-"
HOST_TEST_SLOTS_ENV = "SPENDGUARD_TEST_HOST_SLOTS"
HOST_TEST_POOL_OVERRIDE_ENV = "SPENDGUARD_TEST_HOST_SLOT_DIRECTORY"
HOST_TEST_INHERITED_SLOT_ENV = "SPENDGUARD_TEST_INHERITED_SLOT"
HOST_TEST_INHERITED_FD_ENV = "SPENDGUARD_TEST_INHERITED_SLOT_FD"
HOST_TEST_ACCOUNT_DIRECTORY = ".spendguard"
HOST_TEST_SLOT_POLL_SECONDS = 0.1
HOST_TEST_SLOT_REPORT_SECONDS = 10.0
HOST_TEST_TIMING_CONTEXT = threading.local()
HOST_TEST_POOL_WARNING_LOCK = threading.Lock()
HOST_TEST_POOL_WARNED_PATHS = set()
DEPENDENCY_MAP_ENV = "SPENDGUARD_TEST_DEPENDENCY_MAP"
SHADOW_RESULT_ENV = "SPENDGUARD_TEST_SHADOW_RESULT"
DEPENDENCY_RUN_STATE = None
DEPENDENCY_RUN_LOCK = threading.Lock()
DEPENDENCY_DYNAMIC_CALL_NAMES = frozenset(("exec", "eval", "compile"))
DEPENDENCY_RECORD_DIRECTORY_PREFIX = "test-dependency-records-"


def dependency_dynamic_code_scope(source_root):
    """Count syntactically direct dynamic-code calls and report every unreadable file."""
    from pathlib import Path

    count = 0
    failures = []
    for path in Path(source_root).rglob("*.py"):
        try:
            tree = ast.parse(path.read_bytes(), filename=str(path))
        except (OSError, SyntaxError, UnicodeError, ValueError) as error:
            failures.append(f"{path}: {error}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                target = node.func
                if (isinstance(target, ast.Name) and target.id in DEPENDENCY_DYNAMIC_CALL_NAMES
                        or isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                        and target.value.id == "builtins" and target.attr in DEPENDENCY_DYNAMIC_CALL_NAMES):
                    count += 1
    return count, failures


def host_test_slot_is_locked(path):
    """Probe a slot through a fresh open file description."""
    fd = os.open(path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def inherited_host_test_slot():
    path = os.environ.get(HOST_TEST_INHERITED_SLOT_ENV)
    try:
        fd = int(os.environ.get(HOST_TEST_INHERITED_FD_ENV, ""))
        if path and os.path.samestat(os.stat(path), os.fstat(fd)) and host_test_slot_is_locked(path):
            return (fd,), path
    except (OSError, ValueError):
        pass
    return None


def set_host_test_slot_environment(env, slot_fds, slot_name):
    if slot_name:
        env[HOST_TEST_INHERITED_SLOT_ENV] = slot_name
        env[HOST_TEST_INHERITED_FD_ENV] = str(slot_fds[0])
    else:
        env.pop(HOST_TEST_INHERITED_SLOT_ENV, None)
        env.pop(HOST_TEST_INHERITED_FD_ENV, None)


def warn_unavailable_host_test_pool(path, error):
    with HOST_TEST_POOL_WARNING_LOCK:
        if str(path) not in HOST_TEST_POOL_WARNED_PATHS:
            HOST_TEST_POOL_WARNED_PATHS.add(str(path))
            print(f"[test slots] running uncapped: {path}: {error}", file=sys.stderr, flush=True)


def host_test_pool_holders(directory, count):
    holders = []
    for index in range(count):
        path = directory / HOST_TEST_SLOT_FILE_TEMPLATE.format(index)
        try:
            holders.append(f"{path}: {path.read_text().strip()}")
        except OSError as error:
            holders.append(f"{path}: {error}")
    return "; ".join(holders)


@contextlib.contextmanager
def host_test_subprocess_slot(test_name="unknown test"):
    """Hold a host-shared advisory slot for one test child, until it exits.

    Direct scripts on single-tenant CI are outside the runners' host-wide pool.
    """
    inherited = inherited_host_test_slot()
    if inherited:
        yield inherited
        return
    count = int(os.environ.get(HOST_TEST_SLOTS_ENV) or (os.cpu_count() or 1))
    if count < 1:
        raise ValueError(f"{HOST_TEST_SLOTS_ENV} must be a positive integer")
    from pathlib import Path
    directory = Path(os.environ.get(HOST_TEST_POOL_OVERRIDE_ENV) or
                     (Path(pwd.getpwuid(os.getuid()).pw_dir) / HOST_TEST_ACCOUNT_DIRECTORY /
                      HOST_TEST_SLOTS_DIRECTORY))
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        warn_unavailable_host_test_pool(directory, error)
        yield (), None
        return
    started = time.perf_counter()
    next_report = started
    while True:
        for index in range(count):
            path = directory / HOST_TEST_SLOT_FILE_TEMPLATE.format(index)
            try:
                fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            except OSError as error:
                warn_unavailable_host_test_pool(path, error)
                yield (), None
                return
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            except BaseException:
                os.close(fd)
                raise
            metadata = f"pid={os.getpid()} test={test_name}\n"
            try:
                os.ftruncate(fd, 0)
                os.write(fd, metadata.encode())
                yield (fd,), str(path)
            finally:
                os.close(fd)
                try:
                    if host_test_slot_is_locked(path) and path.read_text() == metadata:
                        print(f"[test slots] {test_name} left a process holding its slot", file=sys.stderr, flush=True)
                except OSError as error:
                    print(f"[test slots] cannot check {path}: {error}", file=sys.stderr, flush=True)
            return
        now = time.perf_counter()
        if now >= next_report:
            print(f"[test slots] waiting for {count} host slots; waited {now - started:.1f}s; "
                  f"holders: {host_test_pool_holders(directory, count)}", file=sys.stderr, flush=True)
            next_report = now + HOST_TEST_SLOT_REPORT_SECONDS
        time.sleep(HOST_TEST_SLOT_POLL_SECONDS)


def run_chunked_chaos_stage(runner_budget_scale):
    """Run the pytest-collected chaos tier under the same isolated offline environment."""
    with tempfile.TemporaryDirectory(prefix=SCRATCH_HOME_PREFIX, dir=GATE_SHORT_TMPDIR_BASE) as home:
        env = _child_env(home, home, runner_budget_scale)
        try:
            with host_test_subprocess_slot(CHUNKED_CHAOS_DIRECTORY) as (slot_fds, slot_name):
                set_host_test_slot_environment(env, slot_fds, slot_name)
                return subprocess.run([sys.executable, "-m", "pytest", "-q", CHUNKED_CHAOS_DIRECTORY],
                                      cwd=REPO, env=env, stdin=subprocess.DEVNULL, pass_fds=slot_fds).returncode
        finally:
            assert_no_home_fleet_registry(home)


def _chunked_manifest_payload(durations, shard_count):
    return validate_gate_shard_manifest({"schema_version": GATE_SHARD_SCHEMA_VERSION,
                                         "shard_count": shard_count, "durations": durations})


def _chunked_atomic_json(path, payload):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=os.path.dirname(path), delete=False) as stream:
            temporary = stream.name
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)



def _chunked_write_owned_duration_cache(path, payload):
    """Leave foreign or malformed cache files untouched and report the gap."""
    payload = dict(payload, owner=CHUNKED_DURATION_CACHE_OWNER)
    identity = None
    try:
        with open(path) as stream:
            identity = os.fstat(stream.fileno())
            existing = json.load(stream)
        if not isinstance(existing, dict) or existing.get("owner") != CHUNKED_DURATION_CACHE_OWNER:
            raise ValueError("ownership marker missing")
        if existing.get("schema_version") != GATE_SHARD_SCHEMA_VERSION:
            raise ValueError("unsupported schema")
        _chunked_manifest_payload(existing.get("durations"), GATE_SHARD_MINIMUM_COUNT)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, GateShardEvidenceError) as exc:
        print(f"WARNING duration_cache_ownership_gap: {path}: {exc}", file=sys.stderr)
        return
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=os.path.dirname(path), delete=False) as stream:
            temporary = stream.name
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
        if identity is None:
            os.link(temporary, path)
        else:
            current = os.stat(path, follow_symlinks=False)
            if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (
                identity.st_dev, identity.st_ino, identity.st_size, identity.st_mtime_ns
            ):
                raise ValueError("cache identity changed")
            # POSIX offers no compare-and-swap rename; the remaining race is accepted
            # for this developer-only, git-ignored timing cache.
            os.replace(temporary, path)
    except (OSError, ValueError) as exc:
        print(f"WARNING duration_cache_ownership_gap: {path}: {exc}", file=sys.stderr)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)

def _chunked_promote_cache(files, shard_count):
    with open(LOCAL_DURATION_CACHE) as stream:
        cache = json.load(stream)
    if type(cache.get("coverage")) is not bool or cache["coverage"] != (os.environ.get("SPENDGUARD_COVERAGE") == "1"):
        raise GateShardEvidenceError("cache coverage regime differs from requested regime")
    if cache.get("schema_version") != GATE_SHARD_SCHEMA_VERSION:
        raise GateShardEvidenceError("unsupported cache schema")
    manifest = _chunked_manifest_payload(cache.get("durations"), shard_count)
    if set(manifest["durations"]) != {CHUNKED_NODEID_TEMPLATE.format(os.path.basename(path)) for path in files}:
        raise GateShardEvidenceError("cache inventory differs from complete suite")
    _chunked_atomic_json(os.path.join(REPO, GATE_SHARD_MANIFEST_FILENAME), manifest)


def _chunked_timed_file(path, runner_budget_scale):
    HOST_TEST_TIMING_CONTEXT.elapsed = None
    started = time.perf_counter()
    result = _run_one(path, runner_budget_scale)
    elapsed = HOST_TEST_TIMING_CONTEXT.elapsed
    return result, time.perf_counter() - started if elapsed is None else elapsed

TIMEOUT_DUMP_GRACE_S = 5
TIMEOUT_DUMP_SIGNAL = signal.SIGUSR1
TIMEOUT_CHILD_BOOTSTRAP = (
    "import faulthandler, os, runpy, signal, sys; "
    "faulthandler.register(getattr(signal, sys.argv.pop(1)), all_threads=True); "
    "script = sys.argv.pop(1); sys.argv[0] = script; "
    "sys.path[0] = os.path.dirname(script); runpy.run_path(script, run_name='__main__')"
)
TIMEOUT_KILL_GRACE_S = 5
FILE_BUDGET_S = 600                      # per-file timeout — MIRROR tests/test_runner.py's `timeout=600` (they must stay
#                                          in step). 120 here silently diverged and false-failed `spendguard deploy` when a
#                                          slow-but-correct test (e.g. test_resources_gpu) ran on a loaded machine; 600
#                                          still catches real sleeps / runaway loops.
# Credentials are recognised by the ending of the variable name, so a vendor added later is covered too. A list of
# names let the host's other vendor keys through, and a test then passed in CI and failed on that host.
CREDENTIAL_ENV_NAME_ENDINGS = ("_API_KEY", "_ADMIN_KEY", "_TOKEN", "_TOKEN_ID", "_SECRET")
GATE_GIT_LOCAL_ENV_COMMAND = ("git", "rev-parse", "--local-env-vars")


def _test_files():
    return sorted(f for f in glob.glob(os.path.join(TESTS, "test_*.py"))
                  if os.path.basename(f) != "test_runner.py")


CHUNKED_SELECTION_FILE_ENV = "SPENDGUARD_TEST_SELECTION_FILE"


def chunked_apply_test_selection(files, selection_path):
    """Validate the shared selection against the actual executable inventory."""
    from pathlib import Path
    selection = json.loads(Path(selection_path).read_text())
    names = selection["tests"]
    if (not isinstance(names, list) or not names or not all(isinstance(name, str) for name in names)
            or len(names) != len(set(names)) or not isinstance(selection["full"], bool)
            or not isinstance(selection["reason"], str)):
        raise ValueError("invalid test selection")
    inventory = {Path(path).relative_to(REPO).as_posix(): path for path in files}
    if not set(names) <= inventory.keys() or (selection["full"] and set(names) != inventory.keys()):
        raise ValueError("test selection does not match runner inventory")
    print(f'selected {len(names)} of {len(files)} tests; reason {selection["reason"]}', flush=True)
    return [inventory[name] for name in names]


GATE_ISOLATED_HOME_ENV_NAMES = ("HOME",)
GATE_STATE_HOME_ENV_NAME = "SPENDGUARD_HOME"
GATE_STATE_HOME_DIRECTORY_NAME = "state"
GATE_ISOLATED_TMPDIR_ENV_NAME = "TMPDIR"
GATE_DURABLE_RETRY_ROOT_ENV_NAME = "SPENDGUARD_DURABLE_RETRY_SPOOL_ROOT"
GATE_DURABLE_RETRY_ROOT_DIRECTORY_NAME = "durable-retry-spool"
GATE_TIKTOKEN_CACHE_ENV_NAME = "TIKTOKEN_CACHE_DIR"
GATE_TIKTOKEN_CACHE_DIRECTORY_NAME = "data-gym-cache"
GATE_AMBIENT_TMPDIR = tempfile.gettempdir()
GATE_AMBIENT_TIKTOKEN_CACHE_DIRECTORY = os.environ.get(GATE_TIKTOKEN_CACHE_ENV_NAME)
GATE_TIKTOKEN_CACHE_DIRECTORY = user_cache_path(SPENDGUARD_STATE_APP_NAME) / GATE_TIKTOKEN_CACHE_DIRECTORY_NAME
CHUNKED_TIKTOKEN_LOCK_FILENAME = ".preparation.lock"
CHUNKED_TIKTOKEN_LOADER_CODE = "import tiktoken; [tiktoken.get_encoding(name) for name in tiktoken.list_encoding_names()]"
CHUNKED_TIKTOKEN_PREPARATION_LOCK = threading.Lock()
CHUNKED_TIKTOKEN_PREPARED_PATHS = set()
GATE_RUNNER_TMPDIR_BASE_ENV = "SPENDGUARD_GATE_TMPDIR_BASE"
GATE_SHORT_TMPDIR_BASE = os.path.realpath(os.environ.get(GATE_RUNNER_TMPDIR_BASE_ENV, GATE_AMBIENT_TMPDIR))
DARWIN_AF_UNIX_SUN_PATH_CAPACITY_BYTES = 104
AF_UNIX_PATH_TERMINATOR_BYTES = 1
GATE_BROKER_NESTED_TMPDIR_PREFIX = "sgc-"
GATE_BROKER_NESTED_TMPDIR_RANDOM_SUFFIX = "XXXXXXXX"
GATE_BROKER_TEST_SOCKET_FILENAME = "gate.sock"
GATE_BROKER_DEFAULT_SOCKET_FILENAME = "codex-daemon.sock"
GATE_TEST_ISOLATED_ENV = "SPENDGUARD_TEST_ISOLATED"
GATE_TEST_ENABLED = "1"


class GateTestEnvironmentError(RuntimeError):
    """The runner refused an environment that could reach real user state."""



class ChunkedTiktokenPreparationError(RuntimeError):
    """The runner could not prepare the encodings required by offline children."""


def load_chunked_tiktoken_encodings(cache_directory):
    environment = os.environ.copy()
    environment[GATE_TIKTOKEN_CACHE_ENV_NAME] = str(cache_directory)
    return subprocess.run([sys.executable, "-c", CHUNKED_TIKTOKEN_LOADER_CODE],
                          env=environment, capture_output=True, text=True, check=True)


def prepare_chunked_tiktoken_cache(cache_directory, loader=None):
    """Prepare all registered encodings once per cache path and process."""
    cache_directory = os.path.realpath(cache_directory)
    with CHUNKED_TIKTOKEN_PREPARATION_LOCK:
        if cache_directory in CHUNKED_TIKTOKEN_PREPARED_PATHS and os.path.isdir(cache_directory):
            return
        try:
            os.makedirs(cache_directory, exist_ok=True)
            with open(os.path.join(cache_directory, CHUNKED_TIKTOKEN_LOCK_FILENAME), "a") as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX)
                (loader or load_chunked_tiktoken_encodings)(cache_directory)
        except (OSError, subprocess.CalledProcessError) as error:
            stderr = getattr(error, "stderr", None) or str(error)
            raise ChunkedTiktokenPreparationError(
                f"Cannot prepare tiktoken cache {cache_directory}:\n{stderr}\n"
                "Rerun once with network, or run python scripts/test/chunked_suite.py "
                "--prepare-tiktoken-cache with network, or set TIKTOKEN_CACHE_DIR to an already-populated cache."
            ) from error
        CHUNKED_TIKTOKEN_PREPARED_PATHS.add(cache_directory)

def _resolve_gate_git_repository_local_env_names():
    """Ask Git which inherited variables can redirect operations to another repository."""
    try:
        result = subprocess.run(GATE_GIT_LOCAL_ENV_COMMAND, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise GateTestEnvironmentError(f"cannot determine git repository-local environment variables: {exc}") from exc
    names = tuple(name for name in result.stdout.splitlines() if name)
    if not names:
        raise GateTestEnvironmentError("git reported no repository-local environment variables")
    return names


# Git reports a property of its binary, fixed for this process; resolve before callers can patch subprocess.
GATE_GIT_REPOSITORY_LOCAL_ENV_NAMES = _resolve_gate_git_repository_local_env_names()


def validate_gate_child_environment(env, scratch_home, scratch_tmpdir):
    """Require the canonical per-file roots immediately before child startup."""
    leaked_git_names = sorted(name for name in GATE_GIT_REPOSITORY_LOCAL_ENV_NAMES if name in env)
    if leaked_git_names:
        raise GateTestEnvironmentError(
            "test isolation violated: git repository-local variable(s) leaked: " + ", ".join(leaked_git_names)
        )
    expected_home = os.path.realpath(scratch_home)
    for root_name in GATE_ISOLATED_HOME_ENV_NAMES:
        root_value = env.get(root_name)
        if not root_value or os.path.realpath(root_value) != expected_home:
            raise GateTestEnvironmentError(f"test isolation violated: {root_name} escaped scratch home")
    expected_state_home = os.path.realpath(os.path.join(scratch_home, GATE_STATE_HOME_DIRECTORY_NAME))
    if os.path.realpath(env.get(GATE_STATE_HOME_ENV_NAME, "")) != expected_state_home:
        raise GateTestEnvironmentError("test isolation violated: SPENDGUARD_HOME escaped scratch state home")
    expected_tmpdir = os.path.realpath(scratch_tmpdir)
    tmpdir_value = env.get(GATE_ISOLATED_TMPDIR_ENV_NAME)
    if not tmpdir_value or os.path.realpath(tmpdir_value) != expected_tmpdir:
        raise GateTestEnvironmentError("test isolation violated: TMPDIR escaped per-file temp directory")
    expected_retry_root = os.path.realpath(os.path.join(scratch_tmpdir, GATE_DURABLE_RETRY_ROOT_DIRECTORY_NAME))
    if os.path.realpath(env.get(GATE_DURABLE_RETRY_ROOT_ENV_NAME, "")) != expected_retry_root:
        raise GateTestEnvironmentError("test isolation violated: durable retry root escaped per-file temp directory")
    tiktoken_cache_value = env.get(GATE_TIKTOKEN_CACHE_ENV_NAME)
    if not tiktoken_cache_value or not os.path.isdir(tiktoken_cache_value):
        raise GateTestEnvironmentError("test isolation violated: stable tiktoken cache missing")
    if os.path.realpath(env.get(HOST_SCHEDULER_REDIRECT_ENV, "")) != expected_tmpdir:
        raise GateTestEnvironmentError("test isolation violated: scheduler redirect escaped per-file temp directory")
    if env.get(GATE_TEST_ISOLATED_ENV) != GATE_TEST_ENABLED:
        raise GateTestEnvironmentError("test isolation violated: isolated test signal missing")
    if env.get(CLI_TEST_OFFLINE_ENVIRONMENT_KEY) != CLI_TEST_OFFLINE_ENABLED_VALUE:
        raise GateTestEnvironmentError("test isolation violated: CLI offline signal missing")


def _child_env(scratch_home, scratch_tmpdir, runner_budget_scale, parent_env=None):
    env = dict(os.environ if parent_env is None else parent_env)
    env.pop(GATE_RUNNER_DISABLE_ENV_NAME, None)
    # Selection applies to this runner's inventory, not nested runners in test scripts.
    env.pop(CHUNKED_SELECTION_FILE_ENV, None)
    env[COMPRESSED_READ_DEBUG_ENV] = "1"
    env[COMPRESSED_READ_AUDIT_PATH_ENV] = os.path.join(scratch_tmpdir, RUNNER_COMPRESSED_READ_AUDIT_NAME)
    for root_name in GATE_ISOLATED_HOME_ENV_NAMES:
        env[root_name] = os.path.realpath(scratch_home)
    env[GATE_STATE_HOME_ENV_NAME] = os.path.realpath(os.path.join(scratch_home, GATE_STATE_HOME_DIRECTORY_NAME))
    os.makedirs(env[GATE_STATE_HOME_ENV_NAME], exist_ok=True)
    env[GATE_ISOLATED_TMPDIR_ENV_NAME] = os.path.realpath(scratch_tmpdir)
    env[GATE_DURABLE_RETRY_ROOT_ENV_NAME] = os.path.realpath(
        os.path.join(scratch_tmpdir, GATE_DURABLE_RETRY_ROOT_DIRECTORY_NAME)
    )
    env[GATE_RUNNER_TMPDIR_BASE_ENV] = GATE_SHORT_TMPDIR_BASE
    env[GATE_TIKTOKEN_CACHE_ENV_NAME] = (
        GATE_AMBIENT_TIKTOKEN_CACHE_DIRECTORY or os.path.realpath(GATE_TIKTOKEN_CACHE_DIRECTORY)
    )
    prepare_chunked_tiktoken_cache(env[GATE_TIKTOKEN_CACHE_ENV_NAME])
    env[HOST_SCHEDULER_REDIRECT_ENV] = os.path.realpath(scratch_tmpdir)
    env[GATE_TEST_ISOLATED_ENV] = GATE_TEST_ENABLED
    env[CLI_TEST_OFFLINE_ENVIRONMENT_KEY] = CLI_TEST_OFFLINE_ENABLED_VALUE
    env[RUNNER_BUDGET_SCALE_ENV] = str(runner_budget_scale)
    # Mirror test_runner.py so offline runners stay in step: deterministic short recovery schedules; chaos sets its own timing explicitly.
    env["SPENDGUARD_LANE_BACKOFF_S"] = "0"
    env["SPENDGUARD_SDK_MAX_RETRIES"] = "0"
    env["SPENDGUARD_LANE_QUEUE_DEADLINE_S"] = "0"
    # OFFLINE, ENFORCED — identical to test_runner.py: a dead proxy makes any external call fail in ms (loud,
    # not slow); localhost servers a test spins up itself stay reachable via no_proxy. Real keys are stripped.
    env["http_proxy"] = env["https_proxy"] = env["HTTP_PROXY"] = env["HTTPS_PROXY"] = "http://127.0.0.1:9"
    env["no_proxy"] = env["NO_PROXY"] = "localhost,127.0.0.1"
    for name in [name for name in env if name.endswith(CREDENTIAL_ENV_NAME_ENDINGS)]:
        env.pop(name)
    # Hooks, rebase --exec, and bisect run export these; children could otherwise mutate the real repo.
    for name in GATE_GIT_REPOSITORY_LOCAL_ENV_NAMES:
        env.pop(name, None)
    validate_gate_child_environment(env, scratch_home, scratch_tmpdir)
    return env


# These compact leaf names preserve enough sockaddr_un capacity when this runner
# is itself executed beneath the pytest runner's isolated TMPDIR. Ownership is
# established by the exact paths returned from mkdtemp, never by this prefix.
SCRATCH_HOME_PREFIX = "h-"
GATE_SCRATCH_TMPDIR_PREFIX = "t-"


def validate_gate_broker_socket_path_capacity(scratch_home, scratch_tmpdir):
    """Keep every broker socket exercised by the gate within Darwin's sockaddr_un.sun_path."""
    if not hasattr(socket, "AF_UNIX") or sys.platform != "darwin":
        return
    nested_test_socket = os.path.join(
        scratch_tmpdir,
        GATE_BROKER_NESTED_TMPDIR_PREFIX + GATE_BROKER_NESTED_TMPDIR_RANDOM_SUFFIX,
        GATE_BROKER_TEST_SOCKET_FILENAME,
    )
    default_broker_socket = os.path.join(scratch_home, GATE_BROKER_DEFAULT_SOCKET_FILENAME)
    longest_socket_path = max((nested_test_socket, default_broker_socket), key=lambda path: len(os.fsencode(path)))
    required_bytes = len(os.fsencode(longest_socket_path)) + AF_UNIX_PATH_TERMINATOR_BYTES
    if required_bytes > DARWIN_AF_UNIX_SUN_PATH_CAPACITY_BYTES:
        raise GateTestEnvironmentError(
            f"test isolation violated: broker socket needs {required_bytes} bytes, "
            f"Darwin sun_path holds {DARWIN_AF_UNIX_SUN_PATH_CAPACITY_BYTES}"
        )


def _run_one(path, runner_budget_scale):
    with host_test_subprocess_slot(path) as (slot_fds, slot_name):
        started = time.perf_counter()
        try:
            return _run_one_with_host_slot(path, runner_budget_scale, slot_fds, slot_name)
        finally:
            HOST_TEST_TIMING_CONTEXT.elapsed = time.perf_counter() - started


def _run_one_with_host_slot(path, runner_budget_scale, slot_fds, slot_name):
    # Only files under tests/ are ever spawned (symlink-resolved), so a stray path can never escape the repo.
    real = os.path.realpath(path)
    tests_root = os.path.realpath(TESTS) + os.sep
    if not real.startswith(tests_root):
        return 2, "", f"refused: {path} is not under {TESTS}"
    scratch_home = tempfile.mkdtemp(prefix=SCRATCH_HOME_PREFIX, dir=GATE_SHORT_TMPDIR_BASE)
    scratch_tmpdir = scratch_home
    try:
        validate_gate_broker_socket_path_capacity(scratch_home, scratch_tmpdir)
        env = _child_env(scratch_home, scratch_tmpdir, runner_budget_scale)
        if DEPENDENCY_RUN_STATE is not None:
            from test_dependency_recording import dependency_recording_environment
            key = os.path.relpath(real, REPO)
            digest = hashlib.sha256(os.fsencode(key)).hexdigest()
            record_dir = os.path.join(DEPENDENCY_RUN_STATE["directory"], digest)
            with DEPENDENCY_RUN_LOCK:
                DEPENDENCY_RUN_STATE["tests"][key] = record_dir
            env = dependency_recording_environment(env, record_dir)
        set_host_test_slot_environment(env, slot_fds, slot_name)
        command = [sys.executable, "-X", "faulthandler", "-c", TIMEOUT_CHILD_BOOTSTRAP,
                   TIMEOUT_DUMP_SIGNAL.name, real]
        process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
                                   pass_fds=slot_fds)
        if DEPENDENCY_RUN_STATE is not None:
            with DEPENDENCY_RUN_LOCK:
                DEPENDENCY_RUN_STATE["roots"][key] = process.pid
        try:
            stdout, stderr = process.communicate(timeout=FILE_BUDGET_S)
            audit_path = os.path.join(scratch_tmpdir, RUNNER_COMPRESSED_READ_AUDIT_NAME)
            if os.path.exists(audit_path):
                with open(audit_path) as audit_file:
                    violations = audit_file.read()
                if violations:
                    return 1, stdout, stderr + "\ncompressed reads outside accessor:\n" + violations
            return process.returncode, stdout, stderr
        except subprocess.TimeoutExpired:
            try:
                process.send_signal(TIMEOUT_DUMP_SIGNAL)
            except ProcessLookupError:
                pass  # The child exited between the timeout and the signal.
            try:
                process.communicate(timeout=TIMEOUT_DUMP_GRACE_S)
            except subprocess.TimeoutExpired:
                pass  # Give the handler time to write before killing the whole group.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                stdout, stderr = process.communicate(timeout=TIMEOUT_KILL_GRACE_S)
            except subprocess.TimeoutExpired as held:
                stdout = held.output or b""
                stderr = held.stderr or b""
                stdout = stdout.decode(errors="replace") if isinstance(stdout, bytes) else stdout
                stderr = stderr.decode(errors="replace") if isinstance(stderr, bytes) else stderr
                for pipe in (process.stdout, process.stderr):
                    if pipe:
                        pipe.close()
                stderr += "\npipe held by descendant"
            return 124, stdout, (f"TIMEOUT after {FILE_BUDGET_S}s; pid={process.pid}; "
                                 f"command={command!r}\n{stderr}")
    finally:
        try:
            assert_no_home_fleet_registry(scratch_home)
        finally:
            shutil.rmtree(scratch_home, ignore_errors=True)
        # The scratch home is per-file and disposable. Without this, every suite run left ~90 dirs behind
        # (some 0.5GB each — the codex/claudecode state tests write a ~110MB json plus its rotated backups);
        # measured 2026-09-14: 7,794 dirs / 29.9GB in $TMPDIR with the disk at 100%.


def chunked_catalog_directory_scope(run_suite):
    """Share a disposable catalogue among every child of one suite run."""
    from functools import wraps

    @wraps(run_suite)
    def wrapped_chunked_catalog_scope(argv=None):
        prior = os.environ.get(CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY)
        with tempfile.TemporaryDirectory(prefix=CHUNKED_CATALOG_DIRECTORY_PREFIX, dir=GATE_SHORT_TMPDIR_BASE) as catalog:
            os.environ[CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY] = catalog
            try:
                return run_suite(argv)
            finally:
                if prior is None:
                    os.environ.pop(CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY, None)
                else:
                    os.environ[CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY] = prior

    return wrapped_chunked_catalog_scope


def chunked_recording_survivors(test_directories):
    """Treat unreadable START records and uncertain process probes as live."""
    from test_dependency_recording import DEPENDENCY_EXIT_SUFFIX, DEPENDENCY_START_SUFFIX

    survivors = []
    for test_name, directory in sorted(test_directories.items()):
        try:
            names = os.listdir(directory)
        except OSError:
            survivors.append(test_name)
            continue
        for name in names:
            if not name.endswith(DEPENDENCY_START_SUFFIX):
                continue
            exit_name = name.removesuffix(DEPENDENCY_START_SUFFIX) + DEPENDENCY_EXIT_SUFFIX
            if exit_name in names:
                continue
            try:
                with open(os.path.join(directory, name)) as stream:
                    pid = json.load(stream)['pid']
                if type(pid) is not int or pid <= 0:
                    raise ValueError('invalid process id')
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except (OSError, ValueError, TypeError, KeyError, OverflowError):
                pass
            survivors.append(test_name)
    return survivors


def chunked_dependency_map_envelope(records, commit, dirty):
    """Build the shared serial and shard map format."""
    from test_dependency_map_reader import (DEPENDENCY_GENERATED_INSTALL_METADATA, DEPENDENCY_INSTALL_CONFIGURATION,
                                            dependency_install_source_paths, dependency_is_reviewed_test_artifact,
                                            dependency_tracked_source_paths)

    tracked_paths = dependency_tracked_source_paths()
    for test_path, record in records.items():
        test_directory = os.path.dirname(test_path)
        test_is_artifact = dependency_is_reviewed_test_artifact(test_path, tracked_paths)
        for field in ('paths', 'opened_paths'):
            record[field] = [path for path in record[field]
                             if (test_is_artifact and path.startswith(test_directory + '/'))
                             or not dependency_is_reviewed_test_artifact(path, tracked_paths)]
        record['paths'] = sorted(dependency_install_source_paths(record['paths'], tracked_paths)
                                 | DEPENDENCY_INSTALL_CONFIGURATION)
        record['opened_paths'] = [path for path in record['opened_paths']
                                  if path not in DEPENDENCY_GENERATED_INSTALL_METADATA or path in tracked_paths]
        record['units'] = {path: units for path, units in record['units'].items()
                           if (test_is_artifact and path.startswith(test_directory + '/'))
                           or not dependency_is_reviewed_test_artifact(path, tracked_paths)}
    dynamic_calls, scan_failures = dependency_dynamic_code_scope(os.path.join(REPO, "src"))
    return {
        "commit": commit, "dirty": dirty,
        "scope": ("Python processes only; non-Python children are outside this map's claim. "
                  "Launches through non-Python intermediaries, other interpreter images, "
                  "or a child-specific PATH may escape launch accounting. "
                  "Process creation by native code that bypasses the interpreter's own launch functions "
                  "(ctypes, extension modules) is not observable and is outside launch accounting. Dynamic exec/eval "
                  "strings and generated code are outside the line-execution claim; aliases "
                  "and indirect calls are not counted by the static scan."),
        "dynamic_code_direct_call_sites": dynamic_calls,
        "dynamic_code_scan_failures": scan_failures,
        "tests": records,
    }


def chunked_dependency_recording_scope(run_suite):
    """Collect one map after the run, without changing ordinary child startup."""
    from functools import wraps

    @wraps(run_suite)
    def wrapped_dependency_recording_scope(argv=None):
        global DEPENDENCY_RUN_STATE
        output = os.environ.get(DEPENDENCY_MAP_ENV)
        if not output:
            return run_suite(argv)
        if os.environ.get("SPENDGUARD_COVERAGE") == "1":
            raise ValueError("dependency recording cannot run with SPENDGUARD_COVERAGE=1")
        from test_dependency_recording import merge_dependency_process_records, require_dependency_coverage_startup
        require_dependency_coverage_startup()
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
        dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=REPO, text=True))
        previous = DEPENDENCY_RUN_STATE
        directory = tempfile.mkdtemp(prefix=DEPENDENCY_RECORD_DIRECTORY_PREFIX)
        test_directories = {}
        try:
            DEPENDENCY_RUN_STATE = {"directory": directory, "tests": test_directories, "roots": {}}
            try:
                return run_suite(argv)
            finally:
                try:
                    source_scope_cache = {}
                    records = {key: merge_dependency_process_records(
                                   path, DEPENDENCY_RUN_STATE["roots"].get(key),
                                   source_scope_cache=source_scope_cache)
                               for key, path in sorted(DEPENDENCY_RUN_STATE["tests"].items())}
                    _chunked_atomic_json(os.path.abspath(output), chunked_dependency_map_envelope(records, commit, dirty))
                finally:
                    DEPENDENCY_RUN_STATE = previous
        finally:
            survivors = chunked_recording_survivors(test_directories)
            if survivors:
                print(f"Dependency recording kept {directory}: {len(survivors)} live or unknown process(es); tests: {', '.join(sorted(set(survivors)))}")
            else:
                shutil.rmtree(directory)

    return wrapped_dependency_recording_scope


def chunked_write_shadow_progress(failures, completed):
    result_path = os.environ.get(SHADOW_RESULT_ENV)
    if result_path:
        try:
            _chunked_atomic_json(result_path, {"completed": completed, "failing_files": [
                name if name.startswith("tests/") else f"tests/{name}" for name, _, _, _ in failures
            ]})
        except (OSError, ValueError, TypeError) as error:
            print(f"[shadow] result unavailable: {error}", file=sys.stderr, flush=True)


@chunked_dependency_recording_scope
@chunked_catalog_directory_scope
def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--prepare-tiktoken-cache", action="store_true", help="prepare all tiktoken encodings and exit")
    ap.add_argument("--chunks", type=int, default=DEFAULT_CHUNK_COUNT, help="how many chunks to split the suite into")
    ap.add_argument("--chunk", default=None, help="run ONLY chunk i/N (e.g. 2/6), for parallel shells")
    ap.add_argument("--max-parallel", type=int, default=DEFAULT_MAX_PARALLEL)
    ap.add_argument("--sequential", action="store_true", help="use the sequential chunk loop")
    ap.add_argument("--write-manifest", action="store_true", help="promote the complete local cache without running tests")
    ap.add_argument("--shard-count", type=int)
    a = ap.parse_args(argv)
    if a.max_parallel < GATE_SHARD_MINIMUM_COUNT:
        ap.error("--max-parallel must be positive")
    if a.write_manifest and (a.chunk or a.shard_count is None):
        ap.error("--write-manifest requires --shard-count and cannot use --chunk")

    if a.prepare_tiktoken_cache:
        try:
            prepare_chunked_tiktoken_cache(GATE_AMBIENT_TIKTOKEN_CACHE_DIRECTORY or GATE_TIKTOKEN_CACHE_DIRECTORY)
        except ChunkedTiktokenPreparationError as error:
            print(f"tiktoken cache preparation refused: {error}", file=sys.stderr)
            return 1
        return 0

    files = _test_files()
    all_files = files
    selection_path = os.environ.get(CHUNKED_SELECTION_FILE_ENV)
    if selection_path:
        try:
            files = chunked_apply_test_selection(files, selection_path)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"invalid test selection: {error}", file=sys.stderr)
            return 1
    selected_run = set(files) != set(all_files)
    if selected_run and a.write_manifest:
        print("selected runs cannot promote full-suite timing evidence", file=sys.stderr)
        return 1
    if not files:
        print("no test files found", file=sys.stderr)
        return 2
    if a.write_manifest:
        try:
            _chunked_promote_cache(files, a.shard_count)
        except (OSError, ValueError, GateShardEvidenceError) as error:
            print(f"manifest refused: {error}", file=sys.stderr)
            return 1
        return 0

    try:
        prepare_chunked_tiktoken_cache(GATE_AMBIENT_TIKTOKEN_CACHE_DIRECTORY or GATE_TIKTOKEN_CACHE_DIRECTORY)
    except ChunkedTiktokenPreparationError as error:
        print(f"tiktoken cache preparation refused: {error}", file=sys.stderr)
        return 1

    reachability_failures = defined_case_reachability_failures(TESTS)
    if reachability_failures:
        for path, cases in sorted(reachability_failures.items()):
            print(f"[defined-case reachability] FAIL: {path}: {', '.join(cases)}", file=sys.stderr)
        return 1
    print("[defined-case reachability] ok", flush=True)

    _, runner_budget_scale = measure_isolated_runner_budget_scale()

    # LINT GATE FIRST — mirror CI (`ruff check src tests`), so "green locally" means "green in the release build".
    # A suite that passes but fails lint still fails the release; this catches it in seconds instead of at the tag.
    try:
        lint = subprocess.run([sys.executable, "-m", "ruff", "check", "--no-cache", "src", "tests"], cwd=REPO,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True)
        if lint.returncode == 0:
            print("[lint] ok: ruff check src tests", flush=True)
        else:
            print("[lint] FAIL: ruff check src tests — fix ruff before the suite (mirrors the release build).", flush=True)
            print("\n".join((lint.stdout or "").splitlines()[-20:]), flush=True)
            return 1                                     # lint is the first gate; stop here (it runs in seconds)
    except FileNotFoundError:
        print("[lint] SKIPPED: ruff not installed (pip install ruff) — CI still enforces it", flush=True)

    n = max(1, a.chunks)
    chunks = [files[i::n] for i in range(n)]     # round-robin → each chunk a representative mix, similar wall-time
    only = None
    if a.chunk:
        i, _, tot = a.chunk.partition("/")
        only, n2 = int(i), int(tot or n)
        if n2 < GATE_SHARD_MINIMUM_COUNT or not GATE_SHARD_MINIMUM_COUNT <= only <= n2:
            ap.error("--chunk must select a valid i/N")
        if n2 != n:
            chunks = [files[j::n2] for j in range(n2)]

    total_fail, total_run = [], 0
    chunked_write_shadow_progress(total_fail, False)
    durations = {}
    suite_started = time.perf_counter()
    if not a.sequential and only is None:
        with ThreadPoolExecutor(max_workers=a.max_parallel) as pool:
            pending = {
                pool.submit(_chunked_timed_file, path, runner_budget_scale): path
                for path in files
            }
            for future in as_completed(pending):
                path = pending[future]
                (rc, out, err), elapsed = future.result()
                name = os.path.basename(path)
                durations[CHUNKED_NODEID_TEMPLATE.format(name)] = elapsed
                total_run += 1
                failed = runner_script_failed(rc, out)
                print(f"[file] {'FAIL' if failed else 'PASS'}: {name} ({elapsed:.2f}s)", flush=True)
                if failed:
                    total_fail.append((name, rc, out, err))
                    chunked_write_shadow_progress(total_fail, False)
                    print(f"    exit {rc}\n{out}\n    stderr: {err}", flush=True)
    for idx, chunk in enumerate(chunks if a.sequential or only is not None else [], 1):
        if only is not None and idx != only:
            continue
        t0 = time.time()
        fails = []
        for path in chunk:
            (rc, out, err), elapsed = _chunked_timed_file(path, runner_budget_scale)
            durations[CHUNKED_NODEID_TEMPLATE.format(os.path.basename(path))] = elapsed
            total_run += 1
            if runner_script_failed(rc, out):
                fails.append((os.path.basename(path), rc, out, err))
                total_fail.append(fails[-1])
                chunked_write_shadow_progress(total_fail, False)
        tag = "FAIL" if fails else "ok"
        print(f"[chunk {idx}/{len(chunks)}] {tag}: {len(chunk) - len(fails)}/{len(chunk)} passed "
              f"({time.time() - t0:.0f}s)", flush=True)
        for name, rc, out, err in fails:
            tail = "\n".join((out or "").splitlines()[-6:])
            print(f"    ✗ {name} (exit {rc})\n{tail}\n    stderr: {err or ''}", flush=True)

    if only is None:
        chaos_rc = run_chunked_chaos_stage(runner_budget_scale)
        total_run += 1
        print(f"[chaos] {'FAIL' if chaos_rc else 'PASS'}: {CHUNKED_CHAOS_DIRECTORY}", flush=True)
        if chaos_rc:
            total_fail.append((os.path.relpath(CHUNKED_CHAOS_DIRECTORY, REPO), chaos_rc, '', ''))
            chunked_write_shadow_progress(total_fail, False)

    wall_s = time.perf_counter() - suite_started
    if only is None and not selected_run:
        expected = {CHUNKED_NODEID_TEMPLATE.format(os.path.basename(path)) for path in _test_files()}
        if total_run != len(files) + 1 or set(durations) != expected:
            raise GateShardEvidenceError("full suite timing inventory is incomplete")
        _chunked_manifest_payload(durations, GATE_SHARD_MINIMUM_COUNT)
        _chunked_write_owned_duration_cache(LOCAL_DURATION_CACHE, {
            "schema_version": GATE_SHARD_SCHEMA_VERSION,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "coverage": os.environ.get("SPENDGUARD_COVERAGE") == "1",
            "wall_s": wall_s, "max_parallel": GATE_SHARD_MINIMUM_COUNT if a.sequential else a.max_parallel,
            "durations": durations,
        })
        print(f"[timing] total wall {wall_s:.2f}s; CPU sum (file wall-times) {sum(durations.values()):.2f}s", flush=True)
        print(f"[timing] TOP {SLOWEST_FILE_COUNT} slowest files:", flush=True)
        for nodeid, elapsed in sorted(durations.items(), key=lambda item: (-item[1], item[0]))[:SLOWEST_FILE_COUNT]:
            print(f"    {nodeid}: {elapsed:.2f}s", flush=True)

    chunked_write_shadow_progress(total_fail, True)
    print(f"\n{'FAIL' if total_fail else 'OK'}: {total_run - len(total_fail)}/{total_run} files passed"
          f"{' — ' + ', '.join(f[0] for f in total_fail) if total_fail else ''}")
    return 1 if total_fail else 0


if __name__ == "__main__":
    result = main()
    if os.environ.get(DEPENDENCY_MAP_ENV) and os.environ.get(SHADOW_RESULT_ENV):
        progress_path = os.environ[SHADOW_RESULT_ENV]
        with open(progress_path) as progress_stream:
            progress = json.load(progress_stream)
        progress['recording_completed'] = True
        _chunked_atomic_json(progress_path, progress)
    sys.exit(result)
