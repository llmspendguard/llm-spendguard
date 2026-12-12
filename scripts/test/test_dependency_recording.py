"""Record test-process dependencies and conservatively account for Python descendants."""
import atexit
import configparser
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
DEPENDENCY_INTERPRETER_ROOTS = tuple(Path(prefix).resolve() for prefix in (sys.prefix, sys.base_prefix))
DEPENDENCY_START_SUFFIX = ".start.json"
DEPENDENCY_EXIT_SUFFIX = ".exit.json"
DEPENDENCY_SHIM_NAME = "sitecustomize.py"
DEPENDENCY_MODULE_NAME = "spendguard_test_dependency_startup"
DEPENDENCY_COVERAGE_CONFIG_NAME = "coverage.ini"
DEPENDENCY_COVERAGE_DATA_NAME = ".coverage"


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
    config = configparser.ConfigParser()
    config["run"] = {"parallel": "true", "source": str(DEPENDENCY_REPO_ROOT),
                     "data_file": str((Path(env.get("TMPDIR") or directory) / DEPENDENCY_COVERAGE_DATA_NAME).resolve())}
    coverage_config = directory / DEPENDENCY_COVERAGE_CONFIG_NAME
    with coverage_config.open("w") as stream:
        config.write(stream)
    child_env = dict(env)
    child_env.pop("COVERAGE_FILE", None)
    child_env.pop("COVERAGE_PROCESS_CONFIG", None)
    child_env["COVERAGE_PROCESS_START"] = str(coverage_config.resolve())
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
        for prefix in DEPENDENCY_INTERPRETER_ROOTS:
            if path.is_relative_to(prefix):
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
    import coverage
    tracer = coverage.Coverage.current()
    startup_gap = tracer is None
    if tracer is None:
        tracer = coverage.Coverage(config_file=False, data_file=None, source=[str(DEPENDENCY_REPO_ROOT)])
        tracer.start()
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
        data = tracer.get_data()
        executed_lines = {}
        for filename in data.measured_files():
            path = dependency_repository_path(filename)
            if path:
                executed_lines[path] = sorted(data.lines(filename) or [])
        state["exit_path"].write_text(json.dumps(
            {"pid": os.getpid(), "paths": sorted(modules | state["opened"]),
             "opened_paths": sorted(state["opened"]), "launches": state["launches"],
             "executed_lines": executed_lines, "startup_execution_gap": startup_gap}) + "\n")

    sys.addaudithook(dependency_process_audit)
    if hasattr(os, "register_at_fork"):
        os.register_at_fork(after_in_child=begin_dependency_process_record)
    atexit.register(dump_dependency_process_record)


def merge_dependency_process_records(record_dir, root_pid=None):
    """Merge process evidence and mark missing dumps or Python starts incomplete."""
    directory = Path(record_dir)
    paths, opened, reasons = set(), set(), []
    lines_by_path = {}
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
            if record.get("startup_execution_gap") is not False:
                reasons.append(f"execution startup before sitecustomize is unverified {token}")
            execution = record.get("executed_lines")
            if not isinstance(execution, dict) or any(
                not isinstance(path, str) or not isinstance(lines, list)
                or any(type(line) is not int for line in lines) for path, lines in execution.items()
            ):
                reasons.append(f"missing or unreadable execution data {token}")
            else:
                for path, lines in execution.items():
                    lines_by_path.setdefault(path, set()).update(lines)
            if len(record["launches"]) > child_counts.get(start["pid"], 0):
                reasons.append(f"Python launch without START from pid {start['pid']}")
        except (OSError, ValueError, KeyError, TypeError) as error:
            reasons.append(f"START without readable exit record {token}: {error}")
    if __package__:
        from .test_dependency_map_reader import execution_units_for_lines
    else:
        from test_dependency_map_reader import execution_units_for_lines
    units = {}
    for path, lines in lines_by_path.items():
        try:
            source = (DEPENDENCY_REPO_ROOT / path).read_text()
            units[path] = sorted(execution_units_for_lines(source, lines))
        except (OSError, UnicodeError, SyntaxError, ValueError) as error:
            reasons.append(f"unreadable execution source {path}: {error}")
    return {"paths": sorted(paths), "opened_paths": sorted(opened), "units": units,
            "complete": not reasons, "reasons": reasons}
