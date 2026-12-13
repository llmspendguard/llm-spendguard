"""Record test-process dependencies and conservatively account for Python descendants."""
import atexit
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import uuid

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import _posixsubprocess
except ImportError:
    _posixsubprocess = None

DEPENDENCY_BYTECODE_ENV = "PYTHONDONTWRITEBYTECODE"
DEPENDENCY_BYTECODE_DISABLED = "1"
DEPENDENCY_RECORD_ENV = "SPENDGUARD_TEST_DEPENDENCY_MAP"
DEPENDENCY_PROCESS_DIR_ENV = "SPENDGUARD_TEST_DEPENDENCY_PROCESS_DIR"
DEPENDENCY_SUBPROCESS_MODULE_NAME = "subprocess"
DEPENDENCY_FORKPTY_LAUNCH = "forkpty"
DEPENDENCY_DESCRIPTOR_BUFFER_SIZE = 1024  # fcntl.fcntl's maximum byte-buffer size
DEPENDENCY_LINUX_DESCRIPTOR_DIR = "/proc/self/fd"
DEPENDENCY_REPO_ROOT = Path(__file__).resolve().parents[2]
DEPENDENCY_INTERPRETER_ROOTS = tuple(Path(prefix).resolve() for prefix in (sys.prefix, sys.base_prefix))
DEPENDENCY_START_SUFFIX = ".start.json"
DEPENDENCY_EXIT_SUFFIX = ".exit.json"
DEPENDENCY_SHIM_NAME = "sitecustomize.py"
DEPENDENCY_MODULE_NAME = "spendguard_test_dependency_startup"
DEPENDENCY_COVERAGE_CONFIG_NAME = "dependency_execution_coverage.ini"
DEPENDENCY_COVERAGE_ROOT_ENV = "SPENDGUARD_DEPENDENCY_COVERAGE_ROOT"
DEPENDENCY_COVERAGE_DATA_ENV = "SPENDGUARD_DEPENDENCY_COVERAGE_DATA"
DEPENDENCY_COVERAGE_CONFIG_ENV = "SPENDGUARD_TEST_DEPENDENCY_COVERAGE_CONFIG"
DEPENDENCY_COVERAGE_DATA_NAME = ".coverage"
DEPENDENCY_STARTUP_ERROR_SUFFIX = ".startup-error.json"
DEPENDENCY_PYTHON_NAME = re.compile(r"(?:python(?:\d+(?:\.\d+)?)?|pypy.*)", re.IGNORECASE)
DEPENDENCY_IDENTITY_FLAGS = ('isolated', 'no_site', 'ignore_environment', 'no_user_site', 'safe_path')
DEPENDENCY_REQUIRED_ENV = (DEPENDENCY_PROCESS_DIR_ENV, DEPENDENCY_COVERAGE_ROOT_ENV,
                           DEPENDENCY_COVERAGE_DATA_ENV, DEPENDENCY_COVERAGE_CONFIG_ENV,
                           'COVERAGE_PROCESS_START')


def dependency_interpreter_identity():
    return {'interpreter': sys.executable, 'argv': getattr(sys, 'orig_argv', None),
            'prefix': sys.prefix, 'base_prefix': sys.base_prefix,
            'flags': {name: getattr(sys.flags, name) for name in DEPENDENCY_IDENTITY_FLAGS
                      if hasattr(sys.flags, name)}}


def dependency_launch_details(kind, executable=None, argv=None, environment=None, *, shim_directory=None):
    def text_value(value):
        return os.fsdecode(value) if isinstance(value, (str, bytes, os.PathLike)) else str(value)

    if shim_directory is None:
        shim_present = recorder_present = 'unknown'
    else:
        env = {os.fsdecode(key): value for key, value in
               (os.environ if environment is None else environment).items()}
        shim = os.path.realpath(shim_directory)
        pythonpath = env.get('PYTHONPATH', '')
        shim_present = 'PYTHONPATH' in env and any(
            os.path.realpath(entry or os.curdir) == shim
            for entry in os.fsdecode(pythonpath).split(os.pathsep))
        recorder_present = all(key in env for key in DEPENDENCY_REQUIRED_ENV)
    return {'kind': kind, 'executable': text_value(executable) if executable is not None else None,
            'argv': ([text_value(item) for item in argv] if isinstance(argv, (list, tuple))
                     else text_value(argv) if argv is not None else None),
            'pythonpath_shim': shim_present, 'recorder_environment': recorder_present}


def dependency_launch_flags(argv):
    flags = {name: False for name in DEPENDENCY_IDENTITY_FLAGS}
    if not isinstance(argv, list):
        return 'unknown'
    switches = {'I': ('isolated', 'ignore_environment', 'no_user_site', 'safe_path'),
                'S': ('no_site',), 'E': ('ignore_environment',), 's': ('no_user_site',),
                'P': ('safe_path',)}
    for argument in argv[1:]:
        if not argument.startswith('-') or argument in ('-', '--'):
            break
        if argument.startswith('--'):
            continue
        for switch in argument[1:]:
            if switch in ('c', 'm', 'W', 'X'):
                return flags
            for name in switches.get(switch, ()):
                flags[name] = True
    return flags


def dependency_valid_launch_record(item):
    if isinstance(item, str):
        return True
    if not isinstance(item, dict) or set(item) != {'kind', 'executable', 'argv',
                                                   'pythonpath_shim', 'recorder_environment'}:
        return False
    return (isinstance(item['kind'], str)
            and (item['executable'] is None or isinstance(item['executable'], str))
            and (item['argv'] is None or isinstance(item['argv'], str)
                 or isinstance(item['argv'], list) and all(isinstance(value, str) for value in item['argv']))
            and all(type(item[key]) is bool or item[key] == 'unknown'
                    for key in ('pythonpath_shim', 'recorder_environment')))

def require_dependency_coverage_startup():
    """Verify the launched interpreter's distribution-owned startup hook in isolation."""
    import importlib.metadata
    import site
    import subprocess
    import tempfile

    try:
        distribution = importlib.metadata.distribution('coverage')
        site_paths = site.getsitepackages()
        if site.ENABLE_USER_SITE:
            site_paths.append(site.getusersitepackages())
        site_roots = {Path(path).resolve() for path in site_paths}
        hooks = [Path(distribution.locate_file(entry)) for entry in distribution.files or ()
                 if entry.suffix == '.pth' and Path(distribution.locate_file(entry)).parent.resolve() in site_roots]
        if not hooks:
            raise RuntimeError('coverage distribution has no installed startup .pth hook')
        with tempfile.TemporaryDirectory(prefix='sg-dependency-hook-check-') as scratch:
            root = Path(scratch)
            for hook in hooks:
                shutil.copyfile(hook, root / hook.name)
            config = Path(__file__).with_name(DEPENDENCY_COVERAGE_CONFIG_NAME)
            env = dict(os.environ, COVERAGE_PROCESS_START=str(config))
            env[DEPENDENCY_BYTECODE_ENV] = DEPENDENCY_BYTECODE_DISABLED
            env[DEPENDENCY_COVERAGE_ROOT_ENV] = str(DEPENDENCY_REPO_ROOT)
            env[DEPENDENCY_COVERAGE_DATA_ENV] = str(root / DEPENDENCY_COVERAGE_DATA_NAME)
            env.pop('COVERAGE_PROCESS_CONFIG', None)
            env.pop('COVERAGE_FILE', None)
            probe = ('import json, site, sys; sys.path[:] = json.loads(sys.argv[1]); '
                     'site.addsitedir(sys.argv[2]); import coverage; '
                     'assert coverage.Coverage.current() is not None, "coverage startup did not start tracing"')
            result = subprocess.run([sys.executable, '-S', '-c', probe, json.dumps(sys.path), str(root)],
                                    env=env, capture_output=True, text=True)
            if result.returncode or result.stderr:
                raise RuntimeError(f'coverage startup hook failed: {result.stderr.strip()}')
    except (importlib.metadata.PackageNotFoundError, OSError, RuntimeError) as error:
        raise RuntimeError(f'dependency recording refused for interpreter {sys.executable}: {error}') from error


def dependency_recording_environment(env, record_dir):
    """Prepare isolated startup injection for a test and its inheriting descendants."""
    directory = Path(record_dir)
    directory.mkdir(parents=True, exist_ok=True)
    shim = directory / DEPENDENCY_SHIM_NAME
    shim.write_text(
        "import importlib.util, importlib.machinery, os, sys\n"
        "try:\n"
        f" if os.environ.get({DEPENDENCY_PROCESS_DIR_ENV!r}):\n"
        "  import coverage\n"
        "  _tracer = coverage.Coverage.current()\n"
        "  _startup_gap = _tracer is None or __name__ != 'sitecustomize'\n"
        f"  _spec = importlib.util.spec_from_file_location({DEPENDENCY_MODULE_NAME!r}, {__file__!r})\n"
        "  _recorder = importlib.util.module_from_spec(_spec)\n"
        f"  sys.modules[{DEPENDENCY_MODULE_NAME!r}] = _recorder\n"
        "  _spec.loader.exec_module(_recorder)\n"
        "  _recorder.start_dependency_process_record(_tracer, _startup_gap)\n"
        "except BaseException as _error:\n"
        " try:\n"
        "  import json\n"
        f"  _identity = {{'interpreter': sys.executable, 'argv': getattr(sys, 'orig_argv', None), 'prefix': sys.prefix, 'base_prefix': sys.base_prefix, 'flags': {{n: getattr(sys.flags, n) for n in {DEPENDENCY_IDENTITY_FLAGS!r} if hasattr(sys.flags, n)}}}}\n"
        f"  open(os.path.join(os.path.dirname(__file__), str(os.getpid()) + {DEPENDENCY_STARTUP_ERROR_SUFFIX!r}), 'w').write(json.dumps({{'error': str(_error), 'identity': _identity}}))\n"
        " except BaseException: pass\n"
        "finally:\n"
        " _dir = os.path.realpath(os.path.dirname(__file__))\n"
        " _paths = [p for p in sys.path if os.path.realpath(p or os.curdir) != _dir]\n"
        " _original = importlib.machinery.PathFinder.find_spec('sitecustomize', _paths)\n"
        " if _original is not None and _original.loader is not None:\n"
        "  _module = importlib.util.module_from_spec(_original)\n"
        "  sys.modules['sitecustomize'] = _module\n"
        "  _original.loader.exec_module(_module)\n"
        " elif __name__ == 'sitecustomize':\n"
        "  _previous_profile = sys.getprofile()\n"
        "  def _hide_dependency_shim(frame, event, arg):\n"
        "   if _previous_profile is not None: _previous_profile(frame, event, arg)\n"
        "   if event == 'return' and frame.f_code.co_name == 'execsitecustomize' and frame.f_globals.get('__name__') == 'site':\n"
        "    sys.modules.pop('sitecustomize', None)\n"
        "    sys.setprofile(_previous_profile)\n"
        "  sys.setprofile(_hide_dependency_shim)\n"
    )
    child_env = dict(env)
    child_env[DEPENDENCY_BYTECODE_ENV] = DEPENDENCY_BYTECODE_DISABLED
    child_env.pop(DEPENDENCY_RECORD_ENV, None)
    child_env.pop("COVERAGE_FILE", None)
    child_env.pop("COVERAGE_PROCESS_CONFIG", None)
    coverage_config = Path(__file__).with_name(DEPENDENCY_COVERAGE_CONFIG_NAME)
    child_env["COVERAGE_PROCESS_START"] = str(coverage_config)
    child_env[DEPENDENCY_COVERAGE_ROOT_ENV] = str(DEPENDENCY_REPO_ROOT)
    child_env[DEPENDENCY_COVERAGE_DATA_ENV] = str((directory / DEPENDENCY_COVERAGE_DATA_NAME).resolve())
    child_env[DEPENDENCY_COVERAGE_CONFIG_ENV] = str(coverage_config)
    previous_directory = child_env.get(DEPENDENCY_PROCESS_DIR_ENV)
    child_env[DEPENDENCY_PROCESS_DIR_ENV] = str(directory.resolve())
    existing = child_env.get("PYTHONPATH")
    if existing and previous_directory:
        existing = os.pathsep.join(entry for entry in existing.split(os.pathsep)
                                   if os.path.realpath(entry or os.curdir) != os.path.realpath(previous_directory))
    child_env["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(directory.resolve()), existing))
    )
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
    """Identify interpreter images and conventionally named Python executables."""
    if not isinstance(executable, (str, bytes, os.PathLike)):
        return False
    candidate = os.fsdecode(executable)
    resolved = shutil.which(candidate)
    if resolved is None:
        return False
    try:
        real = os.path.realpath(resolved)
        return (bool(DEPENDENCY_PYTHON_NAME.fullmatch(os.path.basename(real)))
                or os.path.samefile(resolved, sys.executable)
                or os.path.samefile(resolved, getattr(sys, '_base_executable', sys.executable))
                )
    except OSError:
        return False


def dependency_descriptor_path(descriptor):
    """Resolve a directory descriptor using the operating system's descriptor facility."""
    try:
        if fcntl is not None and hasattr(fcntl, 'F_GETPATH'):
            value = fcntl.fcntl(descriptor, fcntl.F_GETPATH, bytes(DEPENDENCY_DESCRIPTOR_BUFFER_SIZE))
            path = os.fsdecode(value.split(b'\0', 1)[0])
        elif sys.platform.startswith('linux'):
            path = os.readlink(os.path.join(DEPENDENCY_LINUX_DESCRIPTOR_DIR, str(descriptor)))
        else:
            return None
        return path if os.path.isabs(path) and os.path.isdir(path) else None
    except (OSError, ValueError):
        return None


def start_dependency_process_record(tracer, startup_gap):
    """Write START, install the audit hook, and dump this process's evidence at exit."""
    directory = Path(os.environ[DEPENDENCY_PROCESS_DIR_ENV])
    state = {"opened": set(), "launches": [], "non_python_launches": [], "gaps": set(), "active": True}
    open_context = threading.local()
    original_open = os.open

    def dependency_open_with_descriptor(path, flags, mode=0o777, *, dir_fd=None):
        open_context.dir_fd = dir_fd
        try:
            return original_open(path, flags, mode, dir_fd=dir_fd)
        finally:
            open_context.dir_fd = None

    if original_open in os.supports_dir_fd:
        os.supports_dir_fd.add(dependency_open_with_descriptor)
    os.open = dependency_open_with_descriptor

    if _posixsubprocess is not None:
        original_fork_exec = _posixsubprocess.fork_exec

        def dependency_fork_exec_with_launch_record(*arguments):
            child_pid = original_fork_exec(*arguments)
            if state["active"] and sys._getframe(1).f_globals.get("__name__") != DEPENDENCY_SUBPROCESS_MODULE_NAME:
                candidates = arguments[1]
                target = (state["launches"] if any(dependency_is_python_executable(candidate)
                                                    for candidate in candidates)
                          else state["non_python_launches"])
                encoded_env = arguments[5]
                child_env = (None if encoded_env is None else
                             dict(entry.split(b'=', 1) for entry in encoded_env))
                target.append(dependency_launch_details('_posixsubprocess.fork_exec', candidates[0],
                                                        arguments[0], child_env, shim_directory=directory))
            return child_pid

        _posixsubprocess.fork_exec = dependency_fork_exec_with_launch_record

    def begin_dependency_process_record():
        if not directory.is_dir():
            state['active'] = False
            return
        token = f"{os.getpid()}-{uuid.uuid4().hex}"
        state["exit_path"] = directory / (token + DEPENDENCY_EXIT_SUFFIX)
        state["opened"] = set()
        state["launches"] = []
        state["non_python_launches"] = []
        state["gaps"] = set()
        state["active"] = True
        start_path = directory / (token + DEPENDENCY_START_SUFFIX)
        try:
            start_path.write_text(json.dumps({"pid": os.getpid(), "parent_pid": os.getppid(),
                                              'identity': dependency_interpreter_identity()}) + "\n")
        except FileNotFoundError:
            state['active'] = False

    begin_dependency_process_record()

    def dependency_process_audit(event, args):
        if not state["active"]:
            return
        if event == "open" and args:
            value = args[0]
            if isinstance(value, (str, bytes, os.PathLike)) and not os.path.isabs(value):
                descriptor = getattr(open_context, 'dir_fd', None)
                try:
                    base = dependency_descriptor_path(descriptor) if descriptor is not None else os.getcwd()
                except OSError:
                    base = None
                if base is None:
                    state['gaps'].add('relative open not resolvable')
                    return
                value = os.path.join(base, os.fsdecode(value))
            path = dependency_repository_path(value)
            if path:
                state["opened"].add(path)
        elif event == "subprocess.Popen" and args:
            target = state["launches"] if dependency_is_python_executable(args[0]) else state["non_python_launches"]
            target.append(dependency_launch_details(event, args[0], args[1], args[3], shim_directory=directory))
        elif event == "os.fork":
            state["launches"].append(dependency_launch_details(event, shim_directory=directory))
        elif event == "os.forkpty":
            state["launches"].append(dependency_launch_details(event, shim_directory=directory))
        elif event == "os.system" and args:
            state["non_python_launches"].append(dependency_launch_details(event, args[0], shim_directory=directory))
        elif event in ("os.exec", "os.posix_spawn") and args:
            # subprocess emits its own Popen audit before calling os.posix_spawn.
            frame = sys._getframe(1)
            if event != "os.posix_spawn" or frame.f_globals.get("__name__") != DEPENDENCY_SUBPROCESS_MODULE_NAME:
                target = state["launches"] if dependency_is_python_executable(args[0]) else state["non_python_launches"]
                target.append(dependency_launch_details(event, args[0], args[1], args[2], shim_directory=directory))

    def dump_dependency_process_record():
        if not state['active'] or not directory.is_dir():
            return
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
        executed_lines = {}
        data = tracer.get_data() if tracer is not None else None
        for filename in data.measured_files() if data is not None else ():
            path = dependency_repository_path(filename)
            if path:
                executed_lines[path] = sorted(data.lines(filename) or [])
        try:
            state["exit_path"].write_text(json.dumps(
                {"pid": os.getpid(), "paths": sorted(modules | state["opened"]),
                 "opened_paths": sorted(state["opened"]), "launches": state["launches"],
                 "non_python_launches": state["non_python_launches"], "gaps": sorted(state["gaps"]),
                 "executed_lines": executed_lines, "startup_execution_gap": startup_gap}) + "\n")
        except FileNotFoundError:
            pass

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
    non_python_launches = 0
    for path in sorted(directory.glob('*' + DEPENDENCY_STARTUP_ERROR_SUFFIX)):
        try:
            detail = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            detail = f"unreadable error: {error}"
        reasons.append(f'dependency coverage recorder startup failed {path.name}: {detail}')
    for path in sorted(directory.glob("*" + DEPENDENCY_START_SUFFIX)):
        token = path.name.removesuffix(DEPENDENCY_START_SUFFIX)
        try:
            start = json.loads(path.read_text())
            if (not isinstance(start, dict)
                    or set(start) not in ({'pid', 'parent_pid'}, {'pid', 'parent_pid', 'identity'})
                    or any(type(start[key]) is not int for key in ('pid', 'parent_pid'))
                    or ('identity' in start and not isinstance(start['identity'], dict))):
                raise ValueError('invalid START shape')
            starts[token] = start
        except (OSError, ValueError, TypeError) as error:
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
            expected = {'pid', 'paths', 'opened_paths', 'launches', 'non_python_launches',
                        'gaps', 'executed_lines', 'startup_execution_gap'}
            if (not isinstance(record, dict) or set(record) != expected
                    or type(record['pid']) is not int or record['pid'] != start['pid']
                    or type(record['startup_execution_gap']) is not bool
                    or any(not isinstance(record[key], list)
                           or any(not isinstance(item, str) for item in record[key])
                           for key in ('paths', 'opened_paths', 'gaps'))
                    or any(not isinstance(record[key], list)
                           or any(not dependency_valid_launch_record(item) for item in record[key])
                           for key in ('launches', 'non_python_launches'))):
                raise ValueError('invalid exit shape or missing execution data')
            execution = record['executed_lines']
            if not isinstance(execution, dict) or any(
                not isinstance(name, str) or not isinstance(numbers, list)
                or any(type(number) is not int for number in numbers) for name, numbers in execution.items()
            ):
                raise ValueError('invalid execution data')
            paths.update(record["paths"])
            opened.update(record["opened_paths"])
            non_python_launches += len(record['non_python_launches'])
            reasons.extend(record['gaps'])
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
                details = [dict(item, flags=dependency_launch_flags(item.get('argv')))
                           if isinstance(item, dict) else item for item in record['launches']]
                reasons.append(f"Python launch without START from pid {start['pid']}: launches={details}")
        except (OSError, ValueError, KeyError, TypeError) as error:
            again = sum(other['pid'] == start['pid'] for other in starts.values()) > 1
            reasons.append(f"START without readable exit record {exit_path.name}: {error}; "
                           f"identity={start.get('identity', 'unknown')}; same PID started again={again}")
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
            "complete": not reasons, "reasons": reasons, "non_python_launches": non_python_launches}
