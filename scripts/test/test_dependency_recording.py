"""Record test-process dependencies and conservatively account for Python descendants."""
import atexit
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import uuid

DEPENDENCY_RECORD_ENV = "SPENDGUARD_TEST_DEPENDENCY_MAP"
DEPENDENCY_REPO_ROOT = Path(__file__).resolve().parents[2]
DEPENDENCY_START_SUFFIX = ".start.json"
DEPENDENCY_EXIT_SUFFIX = ".exit.json"
DEPENDENCY_SHIM_NAME = "sitecustomize.py"
DEPENDENCY_MODULE_NAME = "spendguard_test_dependency_startup"


def dependency_recording_environment(env, record_dir):
    """Prepare isolated startup injection for a test and its inheriting descendants."""
    directory = Path(record_dir)
    directory.mkdir(parents=True, exist_ok=True)
    shim = directory / DEPENDENCY_SHIM_NAME
    shim.write_text(
        "import importlib.util\n"
        f"_spec = importlib.util.spec_from_file_location({DEPENDENCY_MODULE_NAME!r}, {__file__!r})\n"
        "_recorder = importlib.util.module_from_spec(_spec)\n"
        "_spec.loader.exec_module(_recorder)\n"
        "_recorder.start_dependency_process_record()\n"
        "_recorder.chain_dependency_sitecustomize(__file__)\n"
    )
    child_env = dict(env)
    child_env[DEPENDENCY_RECORD_ENV] = str(directory.resolve())
    existing = child_env.get("PYTHONPATH")
    child_env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(directory.resolve()), existing)))
    return child_env


def chain_dependency_sitecustomize(shim_path):
    """Execute the startup module Python would have found without our shim."""
    shim_dir = os.path.realpath(os.path.dirname(shim_path))
    other_paths = [entry for entry in sys.path if os.path.realpath(entry or os.curdir) != shim_dir]
    spec = importlib.machinery.PathFinder.find_spec("sitecustomize", other_paths)
    if spec is not None and spec.loader is not None:
        original = importlib.util.module_from_spec(spec)
        sys.modules["sitecustomize"] = original
        spec.loader.exec_module(original)


def dependency_repository_path(value):
    """Return a repository-relative path, excluding interpreter installations."""
    if not isinstance(value, (str, bytes, os.PathLike)):
        return None
    try:
        path = Path(os.fsdecode(value)).resolve()
        for prefix in (sys.prefix, sys.base_prefix):
            if path.is_relative_to(Path(prefix).resolve()):
                return None
        return path.relative_to(DEPENDENCY_REPO_ROOT).as_posix()
    except (OSError, ValueError, RuntimeError):
        return None


def dependency_is_python_executable(executable):
    """Identify this interpreter image; different Python images are not identified."""
    if not isinstance(executable, (str, bytes, os.PathLike)):
        return False
    candidate = os.fsdecode(executable)
    resolved = shutil.which(candidate)
    if resolved is None:
        return False
    try:
        return os.path.samefile(resolved, sys.executable)
    except OSError:
        return False


def start_dependency_process_record():
    """Write START, install the audit hook, and dump this process's evidence at exit."""
    directory = Path(os.environ[DEPENDENCY_RECORD_ENV])
    state = {"opened": set(), "launches": [], "active": True}

    def begin_dependency_process_record():
        token = f"{os.getpid()}-{uuid.uuid4().hex}"
        state["exit_path"] = directory / (token + DEPENDENCY_EXIT_SUFFIX)
        state["opened"] = set()
        state["launches"] = []
        state["active"] = True
        start_path = directory / (token + DEPENDENCY_START_SUFFIX)
        start_path.write_text(json.dumps({"pid": os.getpid(), "parent_pid": os.getppid()}) + "\n")

    begin_dependency_process_record()

    def dependency_process_audit(event, args):
        if not state["active"]:
            return
        if event == "open" and args:
            path = dependency_repository_path(args[0])
            if path:
                state["opened"].add(path)
        elif event == "subprocess.Popen" and args and dependency_is_python_executable(args[0]):
            state["launches"].append(os.fsdecode(args[0]))
        elif event == "os.fork":
            state["launches"].append("fork")
        elif event in ("os.exec", "os.posix_spawn") and args and dependency_is_python_executable(args[0]):
            # subprocess emits its own Popen audit before calling os.posix_spawn.
            frame = sys._getframe(1)
            if event != "os.posix_spawn" or frame.f_globals.get("__name__") != "subprocess":
                state["launches"].append(os.fsdecode(args[0]))

    def dump_dependency_process_record():
        state["active"] = False
        modules = set()
        for module in tuple(sys.modules.values()):
            filename = getattr(module, "__file__", None)
            if filename:
                if filename.endswith((".pyc", ".pyo")):
                    try:
                        filename = importlib.util.source_from_cache(filename)
                    except ValueError:
                        pass
                path = dependency_repository_path(filename)
                if path:
                    modules.add(path)
        state["exit_path"].write_text(json.dumps(
            {"pid": os.getpid(), "paths": sorted(modules | state["opened"]),
             "opened_paths": sorted(state["opened"]), "launches": state["launches"]}) + "\n")

    sys.addaudithook(dependency_process_audit)
    if hasattr(os, "register_at_fork"):
        os.register_at_fork(after_in_child=begin_dependency_process_record)
    atexit.register(dump_dependency_process_record)


def merge_dependency_process_records(record_dir, root_pid=None):
    """Merge process evidence and mark missing dumps or Python starts incomplete."""
    directory = Path(record_dir)
    paths, opened, reasons = set(), set(), []
    starts = {}
    for path in sorted(directory.glob("*" + DEPENDENCY_START_SUFFIX)):
        token = path.name.removesuffix(DEPENDENCY_START_SUFFIX)
        try:
            starts[token] = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            reasons.append(f"unreadable START {path.name}: {error}")
    if not starts:
        reasons.append("no START record")
    elif root_pid is not None and not any(start["pid"] == root_pid for start in starts.values()):
        reasons.append(f"test process {root_pid} has no START record")
    child_counts = {}
    for start in starts.values():
        parent = start["parent_pid"]
        child_counts[parent] = child_counts.get(parent, 0) + 1
    for token, start in starts.items():
        exit_path = directory / (token + DEPENDENCY_EXIT_SUFFIX)
        try:
            record = json.loads(exit_path.read_text())
            paths.update(record["paths"])
            opened.update(record["opened_paths"])
            if len(record["launches"]) > child_counts.get(start["pid"], 0):
                reasons.append(f"Python launch without START from pid {start['pid']}")
        except (OSError, ValueError, KeyError, TypeError) as error:
            reasons.append(f"START without readable exit record {token}: {error}")
    return {"paths": sorted(paths), "opened_paths": sorted(opened),
            "complete": not reasons, "reasons": reasons}
