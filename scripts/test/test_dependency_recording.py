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


def load_dependency_recorder_part(name):
    """Load a sibling by path: a recorded child has neither this package nor its folder."""
    qualified = 'spendguard_test_' + name
    if qualified not in sys.modules:
        spec = importlib.util.spec_from_file_location(qualified, Path(__file__).with_name(name + '.py'))
        module = importlib.util.module_from_spec(spec)
        sys.modules[qualified] = module
        spec.loader.exec_module(module)
    return sys.modules[qualified]


dependency_process_journal = load_dependency_recorder_part('dependency_process_journal')
dependency_child_observation = load_dependency_recorder_part('dependency_child_observation')

DEPENDENCY_BYTECODE_ENV = "PYTHONDONTWRITEBYTECODE"
DEPENDENCY_BYTECODE_DISABLED = "1"
DEPENDENCY_RECORD_ENV = "SPENDGUARD_TEST_DEPENDENCY_MAP"
DEPENDENCY_PROCESS_DIR_ENV = "SPENDGUARD_TEST_DEPENDENCY_PROCESS_DIR"
DEPENDENCY_SUBPROCESS_MODULE_NAME = "subprocess"
DEPENDENCY_LISTING_EVENTS = frozenset({'os.listdir', 'os.scandir'})
# Import machinery lists every sys.path entry to find modules and distributions;
# that says nothing about what a test reads, and it would tie every test to tests/.
DEPENDENCY_IMPORT_LISTING_MODULES = frozenset({
    'importlib._bootstrap_external', '_frozen_importlib_external', 'importlib.metadata',
})
DEPENDENCY_FORKPTY_LAUNCH = "forkpty"
# A module's source is executed when the import system reads it to compile it.
DEPENDENCY_IMPORT_LOADER_MODULES = frozenset({'importlib._bootstrap_external', '_frozen_importlib_external'})
DEPENDENCY_IMPORT_COMPILER = 'get_code'
DEPENDENCY_PROGRAM_RUNNER_MODULE = 'runpy'
DEPENDENCY_TEXT_LIST_FIELDS = frozenset({'paths', 'opened_paths', 'listed_directories', 'gaps', 'executed_files'})
# The start-up shim names its own directory here, so a child started without the
# recorder's environment variables still writes to the right place.
DEPENDENCY_ACTIVE_RECORD = {'directory': None}
DEPENDENCY_DESCRIPTOR_BUFFER_SIZE = 1024  # fcntl.fcntl's maximum byte-buffer size
DEPENDENCY_LINUX_DESCRIPTOR_DIR = "/proc/self/fd"
DEPENDENCY_REPO_ROOT = Path(__file__).resolve().parents[2]
DEPENDENCY_INTERPRETER_ROOTS = tuple(Path(prefix).resolve() for prefix in (sys.prefix, sys.base_prefix))
DEPENDENCY_DETAIL_SEPARATOR = ' :: '
DEPENDENCY_WRITER_LIVENESS_PREFIX = "writer-live-"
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
# Cache hits and misses, cyclic finalization and deadline-worker scheduling can
# execute different scopes in the same file in otherwise equivalent test runs.
DEPENDENCY_CATALOG_CONNECTION = 'src/spendguard/interface/capability_catalog_connection.py'
DEPENDENCY_CATALOG_OPEN_UNIT = 'open_capability_catalog'
DEPENDENCY_CATALOG_COMPILER_FILES = frozenset({
    'src/spendguard/interface/capability_ast_source_extraction.py',
    'src/spendguard/interface/capability_catalog_regeneration.py',
    'src/spendguard/interface/capability_sqlite_compiler.py',
})
DEPENDENCY_ASYNC_CLEANUP_FILES = frozenset({
    'src/spendguard/store/configuration/ledger_connection.py',
    'src/spendguard/store/spend_search/ledger_request_cursor.py',
    'src/spendguard/store/money_ledger/ledger_daily_rollup.py',
    'src/spendguard/store/money_ledger/ledger_rollup_capture.py',
    'src/spendguard/store/money_ledger/ledger_wal_maintenance.py',
})
DEPENDENCY_TOKEN_OPERATION_IMPORT_FILES = frozenset({
    'src/spendguard/manage/token_operations/codex_broker_owner.py',
    'src/spendguard/manage/token_operations/lane_queue.py',
    'src/spendguard/manage/token_operations/token_operations_accessors.py',
    'src/spendguard/manage/token_operations/token_operations_resolver_bootstrap.py',
})
DEPENDENCY_UNSTABLE_EXECUTION_FILES = DEPENDENCY_CATALOG_COMPILER_FILES | DEPENDENCY_ASYNC_CLEANUP_FILES | frozenset({
    DEPENDENCY_CATALOG_CONNECTION,
    'scripts/test/test_selection_plan.py',
    'src/spendguard/platform/fleet.py',
    'src/spendguard/manage/token_operations/delegate_jobs.py',
    'src/spendguard/manage/token_operations/execution_journal.py',
    # Metadata fallback, SQLite progress callbacks, observer scheduling, and
    # learned-output history vary across otherwise equivalent test runs.
    'src/spendguard/platform/setup.py',
    'src/spendguard/store/spend_search/ledger_read.py',
    'src/spendguard/manage/token_operations/owner_liveness.py',
    'src/spendguard/analyze/cost_estimation/expected_output.py',
}) | DEPENDENCY_TOKEN_OPERATION_IMPORT_FILES
DEPENDENCY_PYTHON_NAME = re.compile(r"(?:python(?:\d+(?:\.\d+)?)?|pypy.*)", re.IGNORECASE)
DEPENDENCY_SHORT_OPTIONS_WITH_ARGUMENTS = frozenset('WX')
DEPENDENCY_SHORT_OPTIONS_WITHOUT_ARGUMENTS = frozenset('bBdEhiIOPqRsSuvVx')
DEPENDENCY_TERMINATING_SHORT_OPTIONS = frozenset('cmhV')
DEPENDENCY_LONG_OPTIONS_WITH_ARGUMENTS = frozenset(('--check-hash-based-pycs',))
DEPENDENCY_TERMINATING_LONG_OPTIONS = frozenset(('--help', '--help-env', '--help-xoptions', '--help-all', '--version'))
DEPENDENCY_IDENTITY_FLAGS = ('isolated', 'no_site', 'ignore_environment', 'no_user_site', 'safe_path')
DEPENDENCY_REQUIRED_ENV = (DEPENDENCY_PROCESS_DIR_ENV, DEPENDENCY_COVERAGE_ROOT_ENV,
                           DEPENDENCY_COVERAGE_DATA_ENV, DEPENDENCY_COVERAGE_CONFIG_ENV,
                           'COVERAGE_PROCESS_START')


def dependency_identity_read(name):
    if name.startswith('flags.'):
        return getattr(sys.flags, name.partition('.')[2])
    attribute = 'orig_argv' if name == 'argv' else ('executable' if name == 'interpreter' else name)
    return getattr(sys, attribute)


def dependency_identity_field(name):
    try:
        return json.loads(json.dumps(dependency_identity_read(name)))
    except BaseException as error:
        return f'unavailable: {name}: {type(error).__name__}'


def dependency_interpreter_identity():
    identity = {name: dependency_identity_field(name) for name in ('interpreter', 'argv', 'prefix', 'base_prefix')}
    identity['flags'] = {name: dependency_identity_field('flags.' + name) for name in DEPENDENCY_IDENTITY_FLAGS}
    return identity


def dependency_diagnostic_text(value, label):
    try:
        if value is None:
            return None
        if type(value) not in (str, bytes):
            return f'unavailable: {label}: UnsafeType'
        return os.fsdecode(value)
    except BaseException as error:
        return f'unavailable: {label}: {type(error).__name__}'


def dependency_launch_environment_presence(environment, shim_directory):
    if shim_directory is None:
        return 'unknown', 'unknown'
    try:
        if environment is None:
            env = os.environ.copy()
        elif type(environment) is dict:
            env = environment
        else:
            return ('unavailable: environment: UnsafeType',) * 2
        if any(type(key) not in (str, bytes) or type(value) not in (str, bytes)
               for key, value in env.items()):
            return ('unavailable: environment: UnsafeType',) * 2
        decoded = {os.fsdecode(key): value for key, value in env.items()}
        shim = os.path.realpath(shim_directory)
        pythonpath = os.fsdecode(decoded.get('PYTHONPATH', ''))
        present = 'PYTHONPATH' in decoded and any(
            os.path.realpath(entry or os.curdir) == shim for entry in pythonpath.split(os.pathsep))
        return present, all(key in decoded for key in DEPENDENCY_REQUIRED_ENV)
    except BaseException as error:
        state = f'unavailable: environment: {type(error).__name__}'
        return state, state


def dependency_launch_details(kind, executable=None, argv=None, environment=None, *, shim_directory=None):
    try:
        if type(argv) in (list, tuple):
            arguments = [dependency_diagnostic_text(item, 'argv') for item in argv]
        else:
            arguments = dependency_diagnostic_text(argv, 'argv')
    except BaseException as error:
        arguments = f'unavailable: argv: {type(error).__name__}'
    shim_present, recorder_present = dependency_launch_environment_presence(environment, shim_directory)
    return {'kind': kind, 'executable': dependency_diagnostic_text(executable, 'executable'),
            'argv': arguments, 'pythonpath_shim': shim_present, 'recorder_environment': recorder_present}


def dependency_launch_flags(argv):
    flags = {name: False for name in DEPENDENCY_IDENTITY_FLAGS}
    if not isinstance(argv, list) or any(not isinstance(argument, str) for argument in argv):
        return 'unknown'
    switches = {'I': ('isolated', 'ignore_environment', 'no_user_site', 'safe_path'),
                'S': ('no_site',), 'E': ('ignore_environment',), 's': ('no_user_site',),
                'P': ('safe_path',)}
    arguments = iter(argv[1:])
    for argument in arguments:
        if not argument.startswith('-') or argument in ('-', '--'):
            break
        if argument.startswith('--'):
            if argument in DEPENDENCY_TERMINATING_LONG_OPTIONS:
                break
            if argument in DEPENDENCY_LONG_OPTIONS_WITH_ARGUMENTS:
                if next(arguments, None) is None:
                    return 'unknown'
                continue
            return 'unknown'
        for index, switch in enumerate(argument[1:], 1):
            if switch in DEPENDENCY_TERMINATING_SHORT_OPTIONS:
                return flags
            if switch in DEPENDENCY_SHORT_OPTIONS_WITH_ARGUMENTS:
                if index == len(argument) - 1 and next(arguments, None) is None:
                    return 'unknown'
                break
            if switch not in DEPENDENCY_SHORT_OPTIONS_WITHOUT_ARGUMENTS:
                return 'unknown'
            for name in switches.get(switch, ()):
                flags[name] = True
    return flags


def dependency_valid_launch_record(item):
    if isinstance(item, str):
        return True
    child_pid_key = dependency_process_journal.DEPENDENCY_CHILD_PID_KEY
    if not isinstance(item, dict) or set(item) - {child_pid_key} != {'kind', 'executable', 'argv',
                                                                    'pythonpath_shim', 'recorder_environment'}:
        return False
    if type(item.get(child_pid_key, 0)) is not int:
        return False
    return (isinstance(item['kind'], str)
            and (item['executable'] is None or isinstance(item['executable'], str))
            and (item['argv'] is None or isinstance(item['argv'], str)
                 or isinstance(item['argv'], list) and all(isinstance(value, str) for value in item['argv']))
            and all(type(item[key]) is bool or (isinstance(item[key], str) and
                    (item[key] == 'unknown' or item[key].startswith('unavailable: ')))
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
        "import importlib.util, importlib.machinery, os, sys, json\n"
        "def _identity_field(name, owner, attr):\n"
        " try: return json.loads(json.dumps(getattr(owner, attr)))\n"
        " except BaseException as error: return 'unavailable: ' + name + ': ' + type(error).__name__\n"
        "def _identity_flag(name):\n"
        " try: return _identity_field('flags.' + name, sys.flags, name)\n"
        " except BaseException as error: return 'unavailable: flags.' + name + ': ' + type(error).__name__\n"
        "def _startup_identity():\n"
        " fields = {'interpreter': 'executable', 'argv': 'orig_argv', 'prefix': 'prefix', 'base_prefix': 'base_prefix'}\n"
        " identity = {name: _identity_field(name, sys, attr) for name, attr in fields.items()}\n"
        f" identity['flags'] = {{name: _identity_flag(name) for name in {DEPENDENCY_IDENTITY_FLAGS!r}}}\n"
        " return identity\n"
        "try:\n"
        " import fcntl, tempfile\n"
        f" _writer_fd, _writer_path = tempfile.mkstemp(prefix={DEPENDENCY_WRITER_LIVENESS_PREFIX!r} + str(os.getpid()) + '-', dir=os.path.dirname(__file__))\n"
        " fcntl.flock(_writer_fd, fcntl.LOCK_EX)\n"
        " _startup_gap = __name__ != 'sitecustomize'\n"
        " try: import coverage\n"
        " except ImportError:\n"
        "  if _startup_gap: raise\n"
        "  _tracer = None\n"
        " else: _tracer = coverage.Coverage.current()\n"
        f" _spec = importlib.util.spec_from_file_location({DEPENDENCY_MODULE_NAME!r}, {__file__!r})\n"
        " _recorder = importlib.util.module_from_spec(_spec)\n"
        f" sys.modules[{DEPENDENCY_MODULE_NAME!r}] = _recorder\n"
        " _spec.loader.exec_module(_recorder)\n"
        " _directory = os.path.dirname(os.path.abspath(__file__))\n"
        " _recorder.dependency_child_observation.restore_original_python_path(_directory)\n"
        " _recorder.DEPENDENCY_ACTIVE_RECORD['directory'] = _directory\n"
        " _recorder.start_dependency_process_record(_tracer, _startup_gap)\n"
        "except BaseException as _error:\n"
        " try:\n"
        "  import json\n"
        "  try: _identity = _startup_identity()\n"
        "  except BaseException as _identity_error: _identity = 'unavailable: identity: ' + type(_identity_error).__name__\n"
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


def dependency_listed_directory(value, known_cwd=None):
    """Return ``(repository directory or None, resolvable)`` for one listing's argument."""
    try:
        if isinstance(value, int):
            directory = dependency_descriptor_path(value)
        else:
            argument = os.fsdecode(os.curdir if value is None else value)
            if os.path.isabs(argument):
                directory = argument
            else:
                try:
                    current = os.getcwd()
                except OSError:
                    current = known_cwd
                directory = None if current is None else os.path.join(current, argument)
    except OSError:
        directory = None
    return (None, False) if directory is None else (dependency_repository_path(directory), True)


def dependency_module_source_path(filename):
    """Return the repository path of a module's source, also for cached bytecode."""
    if not isinstance(filename, (str, bytes, os.PathLike)) or not filename:
        return None
    filename = os.fsdecode(filename)
    if filename.endswith((".pyc", ".pyo")):
        try:
            filename = importlib.util.source_from_cache(filename)
        except ValueError:
            pass
    return dependency_repository_path(filename)


def dependency_open_reads_program():
    """Report whether the audited open reads source in order to run it."""
    try:
        reader = sys._getframe(2)
    except ValueError:
        return True  # The interpreter itself opens its main script, outside any Python code.
    if (reader.f_globals.get('__name__') == DEPENDENCY_PROGRAM_RUNNER_MODULE
            or reader.f_code.co_filename == dependency_child_observation.DEPENDENCY_CHILD_BOOTSTRAP):
        return True
    return (reader.f_globals.get('__name__') in DEPENDENCY_IMPORT_LOADER_MODULES
            and reader.f_back is not None and reader.f_back.f_code.co_name == DEPENDENCY_IMPORT_COMPILER)


def start_dependency_process_record(tracer, startup_gap):
    """Write START, install the audit hook, and dump this process's evidence at exit."""
    directory = Path(DEPENDENCY_ACTIVE_RECORD['directory'] or os.environ[DEPENDENCY_PROCESS_DIR_ENV])
    state = {"active": False, "pid": None}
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

    def note_dependency(kind, value):
        """Keep one piece of evidence and write it to the journal the first time."""
        if value not in state[kind]:
            state[kind].add(value)
            state['journal'].note(kind, value)

    def note_dependency_launch(kind, detail):
        state[kind].append(detail)
        state['journal'].note(kind, detail)
        # Popen audits its launch before it creates the process; the pid comes later.
        launch_context.pending = detail if kind == 'launches' else None

    launch_context = threading.local()
    if _posixsubprocess is not None:
        original_fork_exec = _posixsubprocess.fork_exec

        def dependency_fork_exec_with_launch_record(*arguments):
            if not state["active"]:
                return original_fork_exec(*arguments)
            caller = sys._getframe(1)
            while caller.f_code.co_filename == __file__:
                caller = caller.f_back  # A second recorder in this process wraps the first one.
            if caller.f_globals.get("__name__") != DEPENDENCY_SUBPROCESS_MODULE_NAME:
                candidates = arguments[1]
                target = ("launches" if any(dependency_is_python_executable(candidate)
                                            for candidate in candidates) else "non_python_launches")
                try:
                    encoded_env = arguments[5]
                    if encoded_env is None:
                        child_env = None
                    elif type(encoded_env) in (list, tuple) and all(type(entry) is bytes for entry in encoded_env):
                        child_env = dict(entry.split(b'=', 1) for entry in encoded_env)
                    else:
                        child_env = encoded_env
                    detail = dependency_launch_details('_posixsubprocess.fork_exec', candidates[0],
                                                       arguments[0], child_env, shim_directory=directory)
                except BaseException as error:
                    detail = dependency_launch_details('_posixsubprocess.fork_exec')
                    detail['argv'] = f'unavailable: launch: {type(error).__name__}'
                note_dependency_launch(target, detail)
            launch, launch_context.pending = getattr(launch_context, 'pending', None), None
            if launch is None:
                return original_fork_exec(*arguments)
            try:
                arguments = dependency_child_observation.observable_dependency_launch(
                    arguments, dependency_launch_flags(launch['argv']), directory)
            except (OSError, ValueError, TypeError, AttributeError):
                pass  # The launch stays as the caller wrote it and its child stays unobserved.
            child_pid = original_fork_exec(*arguments)
            launch[dependency_process_journal.DEPENDENCY_CHILD_PID_KEY] = child_pid
            state['journal'].note(dependency_process_journal.DEPENDENCY_CHILD_PID_KEY, child_pid)
            return child_pid

        _posixsubprocess.fork_exec = dependency_fork_exec_with_launch_record
        # A copy of the function that subprocess already took would bypass the record.
        loaded_subprocess = sys.modules.get(DEPENDENCY_SUBPROCESS_MODULE_NAME)
        if getattr(loaded_subprocess, '_fork_exec', None) is original_fork_exec:
            loaded_subprocess._fork_exec = dependency_fork_exec_with_launch_record

    def begin_dependency_process_record(forked=False):
        state['active'] = False
        try:
            state['cwd'] = os.getcwd()
        except OSError:
            state['cwd'] = None
        if forked and 'journal' in state:
            state['journal'].close()
        # The parent may already be gone; the inherited state still names it.
        parent_pid = state['pid'] if forked else os.getppid()
        state['pid'] = os.getpid()
        if not directory.is_dir():
            state['active'] = False
            return
        token = f"{os.getpid()}-{uuid.uuid4().hex}"
        state["exit_path"] = directory / (token + DEPENDENCY_EXIT_SUFFIX)
        state["opened"] = set()
        state["executed"] = set()
        state["listed"] = set()
        state["launches"] = []
        state["non_python_launches"] = []
        state["gaps"] = set()
        launch_context.pending = None
        # Opening the journal is itself audited, so recording starts after it exists.
        state['journal'] = dependency_process_journal.DependencyProcessJournal(
            directory / (token + dependency_process_journal.DEPENDENCY_JOURNAL_SUFFIX), open_file=original_open)
        state["active"] = True
        start_path = directory / (token + DEPENDENCY_START_SUFFIX)
        try:
            start_path.write_text(json.dumps({"pid": os.getpid(), "parent_pid": parent_pid,
                                              'forked': forked, 'identity': dependency_interpreter_identity()}) + "\n")
        except FileNotFoundError:
            state['active'] = False
        if not forked:
            for path in loaded_dependency_modules():
                note_dependency('executed', path)

    def loaded_dependency_modules():
        modules = set()
        for module in tuple(sys.modules.values()):
            path = dependency_module_source_path(getattr(module, "__file__", None))
            if path:
                modules.add(path)
        return modules

    begin_dependency_process_record()

    def dependency_process_audit(event, args):
        if not state["active"] or (event == "open" and args and args[0] == state['journal'].path):
            return
        if event == "open" and args:
            value = args[0]
            if isinstance(value, (str, bytes, os.PathLike)) and not os.path.isabs(value):
                descriptor = getattr(open_context, 'dir_fd', None)
                try:
                    if descriptor is not None:
                        base = dependency_descriptor_path(descriptor)
                    else:
                        try:
                            base = os.getcwd()
                        except OSError:
                            base = state['cwd']
                except OSError:
                    base = None
                if base is None:
                    note_dependency('gaps', 'relative open not resolvable')
                    return
                value = os.path.join(base, os.fsdecode(value))
            path = dependency_repository_path(value)
            if path:
                note_dependency('opened', path)
                source = dependency_module_source_path(value) if dependency_open_reads_program() else None
                if source:
                    note_dependency('executed', source)
        elif event in DEPENDENCY_LISTING_EVENTS and args:
            if sys._getframe(1).f_globals.get('__name__') in DEPENDENCY_IMPORT_LISTING_MODULES:
                return
            listed, resolvable = dependency_listed_directory(args[0], state['cwd'])
            if not resolvable:
                note_dependency('gaps', 'directory listing not resolvable')
            elif listed:
                note_dependency('listed', listed)
        elif event in ('os.chdir', 'os.fchdir'):
            # The audit fires before the change, and cannot prove that it succeeded.
            state['cwd'] = None
        elif event == "subprocess.Popen" and args:
            target = "launches" if dependency_is_python_executable(args[0]) else "non_python_launches"
            note_dependency_launch(target, dependency_launch_details(event, args[0], args[1], args[3],
                                                                     shim_directory=directory))
            # Both ways of creating the process are equivalent; only fork_exec can be observed.
            launcher = sys.modules.get(DEPENDENCY_SUBPROCESS_MODULE_NAME)
            if launcher is not None:
                launcher._USE_POSIX_SPAWN = False
        elif event in dependency_process_journal.DEPENDENCY_FORK_KINDS:
            note_dependency_launch("launches", dependency_launch_details(event, shim_directory=directory))
            launch_context.pending = None
        elif event == "os.system" and args:
            note_dependency_launch("non_python_launches", dependency_launch_details(event, args[0], shim_directory=directory))
        elif event in ("os.exec", "os.posix_spawn") and args:
            # subprocess emits its own Popen audit before calling os.posix_spawn.
            frame = sys._getframe(1)
            if event != "os.posix_spawn" or frame.f_globals.get("__name__") != DEPENDENCY_SUBPROCESS_MODULE_NAME:
                target = "launches" if dependency_is_python_executable(args[0]) else "non_python_launches"
                note_dependency_launch(target, dependency_launch_details(event, args[0], args[1], args[2],
                                                                         shim_directory=directory))
                launch_context.pending = None

    def dump_dependency_process_record():
        if not state['active'] or not directory.is_dir():
            return
        state["active"] = False
        state['journal'].close()
        modules = loaded_dependency_modules()
        executed_lines = {}
        data = tracer.get_data() if tracer is not None else None
        for filename in data.measured_files() if data is not None else ():
            path = dependency_repository_path(filename)
            if path:
                executed_lines[path] = sorted(data.lines(filename) or [])
        # Without a tracer the executed lines are unknown, the executed files are not.
        executed_files = sorted(modules | state['executed']) if tracer is None else []
        try:
            state["exit_path"].write_text(json.dumps(
                {"pid": os.getpid(), "paths": sorted(modules | state["opened"]),
                 "opened_paths": sorted(state["opened"]),
                 "listed_directories": sorted(state["listed"]), "launches": state["launches"],
                 "non_python_launches": state["non_python_launches"], "gaps": sorted(state["gaps"]),
                 "executed_lines": executed_lines, "executed_files": executed_files, "startup_execution_gap": startup_gap}) + "\n")
        except FileNotFoundError:
            pass

    sys.addaudithook(dependency_process_audit)
    if hasattr(os, "register_at_fork"):
        os.register_at_fork(after_in_child=lambda: begin_dependency_process_record(forked=True))
    atexit.register(dump_dependency_process_record)


def dependency_add_reason(reasons, structured, kind, leading, detail=None):
    payload = {} if detail is None else detail
    reasons.append(leading if detail is None else leading + DEPENDENCY_DETAIL_SEPARATOR
                   + json.dumps(payload, sort_keys=True, ensure_ascii=True))
    structured.append({'kind': kind, 'detail': payload})


def dependency_structured_reasons(evidence):
    """Return the structured reasons captured while merging one test's records."""
    return evidence['reason_details']


def finished_dependency_journal(directory, token, pid):
    """Return the journal of a process that ended without an exit record, or None."""
    try:
        if dependency_process_journal.dependency_process_may_still_run(
                directory, DEPENDENCY_WRITER_LIVENESS_PREFIX, pid):
            return None
        journal = dependency_process_journal.read_dependency_journal(
            directory / (token + dependency_process_journal.DEPENDENCY_JOURNAL_SUFFIX), pid)
        valid = all(dependency_valid_launch_record(launch)
                    for launch in journal['launches'] + journal['non_python_launches'])
    except (OSError, ValueError, TypeError, AttributeError, LookupError, ImportError):
        return None
    return journal if valid else None


def dependency_is_removed_test_output(path, source_scope_cache):
    """Report whether a missing file was never part of the repository.

    A test wrote it, ran it and removed it. Its path stays in the evidence; only its
    scopes cannot be named. A missing file that git tracks is still a gap.
    """
    if __package__:
        from .test_dependency_map_reader import dependency_tracked_source_paths
    else:
        from test_dependency_map_reader import dependency_tracked_source_paths
    import subprocess

    cache = {} if source_scope_cache is None else source_scope_cache
    if 'tracked_paths' not in cache:
        try:
            cache['tracked_paths'] = dependency_tracked_source_paths()
        except (OSError, subprocess.CalledProcessError):
            return False
    return path not in cache['tracked_paths']


def merge_dependency_process_records(record_dir, root_pid=None, *, source_scope_cache=None):
    """Merge process evidence and mark missing dumps or Python starts incomplete."""
    directory = Path(record_dir)
    paths, opened, listed, reasons = set(), set(), set(), []
    structured = []
    lines_by_path = {}
    starts = {}
    non_python_launches = 0
    for path in sorted(directory.glob('*' + DEPENDENCY_STARTUP_ERROR_SUFFIX)):
        try:
            detail = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            detail = f"unreadable error: {error}"
        if isinstance(detail, dict) and 'error' in detail:
            dependency_add_reason(reasons, structured, 'dependency coverage recorder startup failed',
                                  f"dependency coverage recorder startup failed {path.name}: {detail['error']}",
                                  {'identity': detail.get('identity', 'unknown')})
        else:
            dependency_add_reason(reasons, structured, 'dependency coverage recorder startup failed',
                                  f'dependency coverage recorder startup failed {path.name}: {detail}')
    for path in sorted(directory.glob("*" + DEPENDENCY_START_SUFFIX)):
        token = path.name.removesuffix(DEPENDENCY_START_SUFFIX)
        try:
            start = json.loads(path.read_text())
            if (not isinstance(start, dict)
                    or set(start) - {'identity', 'forked'} != {'pid', 'parent_pid'}
                    or type(start.get('forked', False)) is not bool
                    or any(type(start[key]) is not int for key in ('pid', 'parent_pid'))
                    or ('identity' in start and not isinstance(start['identity'], dict))):
                raise ValueError('invalid START shape')
            starts[token] = start
        except (OSError, ValueError, TypeError) as error:
            dependency_add_reason(reasons, structured, "unreadable START", f"unreadable START {path.name}: {error}")
    if not starts:
        dependency_add_reason(reasons, structured, "no START record", "no START record")
    elif root_pid is not None and not any(start["pid"] == root_pid for start in starts.values()):
        dependency_add_reason(reasons, structured, "test process has no START record",
                              f"test process {root_pid} has no START record")
    pid_counts = {}
    for start in starts.values():
        pid_counts[start['pid']] = pid_counts.get(start['pid'], 0) + 1
    launches_by_pid = {}
    unmeasured_files = set()
    executed_by_pid, unmeasured_forks = {}, []
    for token, start in starts.items():
        exit_path = directory / (token + DEPENDENCY_EXIT_SUFFIX)
        try:
            record = json.loads(exit_path.read_text())
            expected = {'pid', 'paths', 'opened_paths', 'listed_directories', 'launches', 'non_python_launches',
                        'gaps', 'executed_lines', 'executed_files', 'startup_execution_gap'}
            if (not isinstance(record, dict) or set(record) | {'executed_files'} != expected
                    or type(record['pid']) is not int or record['pid'] != start['pid']
                    or type(record['startup_execution_gap']) is not bool
                    or any(not isinstance(record[key], list)
                           or any(not isinstance(item, str) for item in record[key])
                           for key in expected & set(record) & DEPENDENCY_TEXT_LIST_FIELDS)
                    or any(not isinstance(record[key], list)
                           or any(not dependency_valid_launch_record(item) for item in record[key])
                           for key in ('launches', 'non_python_launches'))):
                raise ValueError('invalid exit shape or missing execution data')
            record.setdefault('executed_files', [])
            execution = record['executed_lines']
            if not isinstance(execution, dict) or any(
                not isinstance(name, str) or not isinstance(numbers, list)
                or any(type(number) is not int for number in numbers) for name, numbers in execution.items()
            ):
                raise ValueError('invalid execution data')
            paths.update(record["paths"])
            opened.update(record["opened_paths"])
            listed.update(record["listed_directories"])
            non_python_launches += len(record['non_python_launches'])
            unmeasured_files.update(record['executed_files'])
            for gap in record['gaps']:
                dependency_add_reason(reasons, structured, gap, gap)
            if record.get("startup_execution_gap") is not False:
                dependency_add_reason(reasons, structured, "execution startup before sitecustomize is unverified",
                                      f"execution startup before sitecustomize is unverified {token}")
            execution = record.get("executed_lines")
            if not isinstance(execution, dict) or any(
                not isinstance(path, str) or not isinstance(lines, list)
                or any(type(line) is not int for line in lines) for path, lines in execution.items()
            ):
                dependency_add_reason(reasons, structured, "missing or unreadable execution data",
                                      f"missing or unreadable execution data {token}")
            else:
                for path, lines in execution.items():
                    lines_by_path.setdefault(path, set()).update(lines)
                executed_by_pid.setdefault(start['pid'], set()).update(execution, record['executed_files'])
            launches_by_pid.setdefault(start['pid'], []).extend(record['launches'])
        except (OSError, ValueError, KeyError, TypeError) as error:
            journal = None if exit_path.exists() else finished_dependency_journal(directory, token, start['pid'])
            if journal is not None:
                paths.update(journal['executed'] | journal['opened'])
                opened.update(journal['opened'])
                listed.update(journal['listed'])
                non_python_launches += len(journal['non_python_launches'])
                unmeasured_files.update(journal['executed'])
                executed_by_pid.setdefault(start['pid'], set()).update(journal['executed'])
                if start.get('forked'):
                    unmeasured_forks.append(start['parent_pid'])
                launches_by_pid.setdefault(start['pid'], []).extend(journal['launches'])
                for gap in sorted(journal['gaps']):
                    dependency_add_reason(reasons, structured, gap, gap)
                continue
            count = pid_counts[start['pid']]
            dependency_add_reason(reasons, structured, "START without readable exit record",
                                  f"START without readable exit record {exit_path.name}: {error}",
                                  {'identity': start.get('identity', 'unknown'), 'pid_start_count': count})
    for pid, launches in dependency_process_journal.unstarted_dependency_launches(starts, launches_by_pid).items():
        details = [dict(item, flags=dependency_launch_flags(item.get('argv')))
                   if isinstance(item, dict) else item for item in launches]
        dependency_add_reason(reasons, structured, "Python launch without START",
                              f"Python launch without START from pid {pid}", {"launches": details})
    if __package__:
        from .test_dependency_map_reader import all_execution_units_for_source, execution_units_for_lines
    else:
        from test_dependency_map_reader import all_execution_units_for_source, execution_units_for_lines
    for path in DEPENDENCY_ASYNC_CLEANUP_FILES:
        paths.add(path)
        lines_by_path.setdefault(path, set())
    if paths & DEPENDENCY_TOKEN_OPERATION_IMPORT_FILES:
        for path in DEPENDENCY_TOKEN_OPERATION_IMPORT_FILES:
            paths.add(path)
            lines_by_path.setdefault(path, set())
    if DEPENDENCY_CATALOG_CONNECTION in lines_by_path:
        try:
            sources = {} if source_scope_cache is None else source_scope_cache.setdefault('sources', {})
            scopes = None if source_scope_cache is None else source_scope_cache.setdefault('scopes', {})
            if DEPENDENCY_CATALOG_CONNECTION not in sources:
                sources[DEPENDENCY_CATALOG_CONNECTION] = (
                    DEPENDENCY_REPO_ROOT / DEPENDENCY_CATALOG_CONNECTION).read_text()
            catalog_units = execution_units_for_lines(sources[DEPENDENCY_CATALOG_CONNECTION],
                                                      lines_by_path[DEPENDENCY_CATALOG_CONNECTION],
                                                      scope_cache=scopes)
            if DEPENDENCY_CATALOG_OPEN_UNIT in catalog_units:
                from spendguard.interface.capability_ast_source_extraction import capability_catalog_input_paths

                if source_scope_cache is not None and 'catalog_inputs' in source_scope_cache:
                    catalog_inputs = source_scope_cache['catalog_inputs']
                else:
                    package_root = DEPENDENCY_REPO_ROOT / 'src' / 'spendguard'
                    catalog_inputs = tuple(str(path.relative_to(DEPENDENCY_REPO_ROOT))
                                           for path in capability_catalog_input_paths(package_root))
                    if source_scope_cache is not None:
                        source_scope_cache['catalog_inputs'] = catalog_inputs
                paths.update(catalog_inputs)
                # A warm catalog skips the directory walk that a new source file would change.
                listed.update(os.path.dirname(path) for path in catalog_inputs)
                for path in DEPENDENCY_CATALOG_COMPILER_FILES:
                    paths.add(path)
                    lines_by_path.setdefault(path, set())
        except (OSError, UnicodeError, SyntaxError, ValueError, ImportError) as error:
            dependency_add_reason(reasons, structured, 'unreadable capability catalog inputs',
                                  f'unreadable capability catalog inputs: {error}')
    # Which lines ran is unknown in a process without a tracer or an exit record, so
    # every scope of each file it executed counts as executed.
    # A fork can also run any code that its parent had loaded.
    forking = {start['pid']: start['parent_pid'] for start in starts.values() if start.get('forked')}
    visited = set()
    while unmeasured_forks:
        pid = unmeasured_forks.pop()
        if pid not in visited:
            visited.add(pid)
            unmeasured_files.update(executed_by_pid.get(pid, ()))
            if pid in forking:
                unmeasured_forks.append(forking[pid])
    for path in unmeasured_files:
        if path.endswith('.py'):
            lines_by_path.setdefault(path, set())
    units = {}
    for path, lines in lines_by_path.items():
        try:
            if source_scope_cache is None:
                source = (DEPENDENCY_REPO_ROOT / path).read_text()
                scopes = None
            else:
                sources = source_scope_cache.setdefault('sources', {})
                scopes = source_scope_cache.setdefault('scopes', {})
                if path not in sources:
                    sources[path] = (DEPENDENCY_REPO_ROOT / path).read_text()
                source = sources[path]
            if path in DEPENDENCY_UNSTABLE_EXECUTION_FILES or path in unmeasured_files:
                conservative_scopes = (None if source_scope_cache is None
                                       else source_scope_cache.setdefault('conservative_scopes', {}))
                observed_units = all_execution_units_for_source(source, scope_cache=conservative_scopes)
            else:
                observed_units = execution_units_for_lines(source, lines, scope_cache=scopes)
            units[path] = sorted(observed_units)
        except (OSError, UnicodeError, SyntaxError, ValueError) as error:
            if isinstance(error, FileNotFoundError) and dependency_is_removed_test_output(path, source_scope_cache):
                continue
            dependency_add_reason(reasons, structured, "unreadable execution source",
                                  f"unreadable execution source {path}: {error}")
    return {"paths": sorted(paths), "opened_paths": sorted(opened),
            "listed_directories": sorted(listed), "units": units,
            "complete": not reasons, "reasons": reasons, "reason_details": structured,
            "non_python_launches": non_python_launches}
