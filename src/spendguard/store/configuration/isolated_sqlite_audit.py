"""Confine store access during isolated and directly run tests."""

import os
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from spendguard.store.configuration.config_store import DEFAULT_SPENDGUARD_HOME, HOME

ISOLATED_TEST_ENVIRONMENT_KEY = "SPENDGUARD_TEST_ISOLATED"
ISOLATED_TEST_ENABLED_VALUE = "1"
SQLITE_CONNECT_AUDIT_EVENT = "sqlite3.connect"
SQLITE_MEMORY_DATABASE_NAME = ":memory:"
SQLITE_TEMPORARY_DATABASE_NAME = ""
SQLITE_FILE_URI_SCHEME = "file"
SQLITE_MEMORY_MODE_QUERY_KEY = "mode"
SQLITE_MEMORY_MODE_QUERY_VALUE = "memory"
SQLITE_READONLY_MODE_QUERY_VALUE = "ro"
SQLITE_IMMUTABLE_QUERY_KEY = "immutable"
SQLITE_IMMUTABLE_QUERY_VALUE = "1"
ISOLATED_SQLITE_ROOT_ENVIRONMENT_KEYS = ("HOME", "SPENDGUARD_HOME", "TMPDIR")
COVERAGE_DATA_FILE_ENVIRONMENT_KEY = "COVERAGE_FILE"
COVERAGE_DEFAULT_DATA_FILE_NAME = ".coverage"
ISOLATED_SQLITE_IMPORT_HOME_ROOT = (
    HOME.expanduser().resolve()
    if os.environ.get(ISOLATED_TEST_ENVIRONMENT_KEY)
    else None
)
ISOLATED_STORE_TEST_DIRECTORY_NAME = "tests"
ISOLATED_STORE_TEST_SCRIPT_PREFIX = "test_"
ISOLATED_STORE_TEST_SCRIPT_SUFFIX = ".py"
ISOLATED_STORE_CHECKOUT_PARENT_DEPTH = 4
HOST_TEST_SLOTS_DIRECTORY = "test-subprocess-slots"
HOST_TEST_SLOT_FILE_PREFIX = "slot-"
HOST_TEST_SLOT_FILE_SUFFIX = ".lock"
HOST_TEST_SLOT_FILE_TEMPLATE = f"{HOST_TEST_SLOT_FILE_PREFIX}{{}}{HOST_TEST_SLOT_FILE_SUFFIX}"
ISOLATED_STORE_PATH_EVENTS = frozenset({
    SQLITE_CONNECT_AUDIT_EVENT, "open", "os.mkdir", "os.remove", "os.unlink", "os.rename", "os.replace",
    "os.rmdir", "shutil.rmtree", "os.scandir", "os.listdir", "os.link",
    "os.symlink", "os.chmod", "os.chown", "os.truncate", "os.utime",
    "os.chflags", "os.setxattr", "os.removexattr",
})
ISOLATED_STORE_DUAL_PATH_EVENTS = frozenset({"os.rename", "os.replace", "os.link", "os.symlink"})
# A file audit callback runs inside the operation that raised its event. Tests
# replace OS path functions, and symlink resolution can itself raise more file
# events. Keep the original primitives and a per-thread re-entry marker before
# installing the callback; a global marker would let another thread bypass it.
ISOLATED_STORE_ORIGINAL_FSPATH = os.fspath
ISOLATED_STORE_ORIGINAL_FSDECODE = os.fsdecode
ISOLATED_STORE_ORIGINAL_ISABS = os.path.isabs
ISOLATED_STORE_ORIGINAL_JOIN = os.path.join
ISOLATED_STORE_ORIGINAL_REALPATH = os.path.realpath
ISOLATED_STORE_ORIGINAL_GETCWD = os.getcwd
ISOLATED_STORE_AUDIT_REENTRY = threading.local()


class IsolatedSQLitePathError(RuntimeError):
    """An isolated test tried to open SQLite state outside its scratch roots."""


class IsolatedStorePathError(IsolatedSQLitePathError):
    """A test tried to access the account's store through a file primitive."""


def directly_run_isolated_store_test():
    """Recognize a script in this checkout's tests directory by its declared layout."""
    if not sys.argv or not sys.argv[0]:
        return False
    try:
        checkout = Path(__file__).resolve().parents[ISOLATED_STORE_CHECKOUT_PARENT_DEPTH]
        tests = checkout / ISOLATED_STORE_TEST_DIRECTORY_NAME
        script = Path(sys.argv[0]).resolve()
    except (OSError, RuntimeError):
        return False
    return (script.parent == tests and script.name.startswith(ISOLATED_STORE_TEST_SCRIPT_PREFIX)
            and script.name.endswith(ISOLATED_STORE_TEST_SCRIPT_SUFFIX))


def isolated_store_audit_target(value):
    """Resolve path-like audit arguments; descriptor integers have no path identity."""
    if isinstance(value, int):
        return None
    try:
        spelling = ISOLATED_STORE_ORIGINAL_FSDECODE(ISOLATED_STORE_ORIGINAL_FSPATH(value))
        if not ISOLATED_STORE_ORIGINAL_ISABS(spelling):
            try:
                directory = ISOLATED_STORE_ORIGINAL_GETCWD()
            except OSError:
                # Without a working directory, a relative spelling cannot name the
                # account store through that directory; let the file operation decide.
                return None
            spelling = ISOLATED_STORE_ORIGINAL_JOIN(directory, spelling)
        return Path(ISOLATED_STORE_ORIGINAL_REALPATH(spelling))
    except (OSError, TypeError, ValueError, RuntimeError):
        return None


def isolated_store_refused_event_target(event, arguments):
    """Find an account path, including symlinks, among an event's path arguments."""
    values = arguments[:2] if event in ISOLATED_STORE_DUAL_PATH_EVENTS else arguments[:1]
    for value in values:
        target = (isolated_sqlite_target_path(value) if event == SQLITE_CONNECT_AUDIT_EVENT
                  else isolated_store_audit_target(value))
        # The account root was resolved before hook installation; compare the
        # resolved identity so a link outside the root cannot conceal a file.
        if target is not None and (target == ISOLATED_STORE_ACCOUNT_ROOT
                                   or ISOLATED_STORE_ACCOUNT_ROOT in target.parents
                                   ) and not isolated_store_host_slot_target_is_allowed(event, target):
            return target
    return None


def isolated_store_host_slot_target_is_allowed(event, target):
    """Allow only the runner's resolved pool and direct slot locks."""
    # The runner creates the account store root before the pool exists.
    # Only that mkdir is exempt; SQLite access to any of these paths remains
    # forbidden. The audit caller already resolved links, so a pool entry
    # pointing elsewhere in the account store cannot inherit the exemption.
    # Component equality excludes similarly named siblings, while the direct
    # parent and lock-name checks exclude files nested beneath the pool.
    if event == SQLITE_CONNECT_AUDIT_EVENT:
        return False
    if target == ISOLATED_STORE_ACCOUNT_ROOT:
        return event == "os.mkdir"
    pool = ISOLATED_STORE_ACCOUNT_ROOT / HOST_TEST_SLOTS_DIRECTORY
    name = target.name
    index = name[len(HOST_TEST_SLOT_FILE_PREFIX):-len(HOST_TEST_SLOT_FILE_SUFFIX)]
    return (target == pool or (target.parent == pool
                              and name.startswith(HOST_TEST_SLOT_FILE_PREFIX)
                              and name.endswith(HOST_TEST_SLOT_FILE_SUFFIX)
                              and index.isascii() and index.isdecimal()))


def isolated_store_path_audit_hook(event, arguments):
    """Refuse direct file access to the account store from a test process."""
    if (event not in ISOLATED_STORE_PATH_EVENTS or not arguments
            or getattr(ISOLATED_STORE_AUDIT_REENTRY, "active", False)):
        return
    ISOLATED_STORE_AUDIT_REENTRY.active = True
    try:
        refused_target = isolated_store_refused_event_target(event, arguments)
    except Exception:
        # Audit callbacks must not replace the file operation's own error.
        return
    finally:
        ISOLATED_STORE_AUDIT_REENTRY.active = False
    if refused_target is not None:
        raise IsolatedStorePathError(f"test file access to account store refused: {event}: {refused_target}")


def account_ledger_home():
    """Return the state folder of the account running this process.

    The password database answers, not HOME: a test run that never received a
    scratch home still has the operator's HOME, which would name the live ledger
    as scratch.
    """
    try:
        import pwd
        account_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError, OSError) as exc:
        raise IsolatedSQLitePathError(
            "isolated SQLite open refused: the account home is unavailable, so the live ledger cannot be ruled out"
        ) from exc
    return (account_home / DEFAULT_SPENDGUARD_HOME.name).resolve()


def isolated_sqlite_reaches_account_ledger_home(database_path):
    """Compare folder identity, so another spelling of the same folder still matches."""
    ledger_home = account_ledger_home()
    folders = (database_path, *database_path.parents)
    return ledger_home in folders or (
        ledger_home.exists() and any(folder.exists() and folder.samefile(ledger_home) for folder in folders))


def isolated_sqlite_target_path(database):
    """Return the file target, or None for memory and SQLite-managed temporary databases."""
    try:
        database_text = os.fsdecode(os.fspath(database))
    except TypeError:
        return None
    # SQLite owns and deletes the database named by an empty filename. It is
    # not a relative path to the process working directory, so resolving it
    # as one would reject valid temporary connections in isolated tests.
    if database_text in (SQLITE_MEMORY_DATABASE_NAME, SQLITE_TEMPORARY_DATABASE_NAME):
        return None
    parsed_database_uri = urlsplit(database_text)
    if parsed_database_uri.scheme == SQLITE_FILE_URI_SCHEME:
        database_query = parse_qs(parsed_database_uri.query)
        if database_query.get(SQLITE_MEMORY_MODE_QUERY_KEY) == [SQLITE_MEMORY_MODE_QUERY_VALUE]:
            return None
        database_text = unquote(parsed_database_uri.path)
        if database_text == SQLITE_MEMORY_DATABASE_NAME:
            return None
    return Path(database_text).expanduser().resolve()


def is_coverage_data_file_path(database_path):
    """Return whether a path follows coverage.py's configured or default data-file convention."""
    configured_data_file = os.environ.get(COVERAGE_DATA_FILE_ENVIRONMENT_KEY)
    if configured_data_file:
        configured_path = Path(configured_data_file).expanduser().resolve()
        return database_path == configured_path or (
            database_path.parent == configured_path.parent
            and database_path.name.startswith(f"{configured_path.name}.")
        )
    return database_path.name.startswith(COVERAGE_DEFAULT_DATA_FILE_NAME)


def isolated_sqlite_is_readonly_capability_catalog(database, database_path):
    """Allow immutable read-only SQLite URIs in the shared catalogue cache."""
    from .capability_catalog_settings import resolved_capability_catalog_directory

    try:
        target = urlsplit(os.fsdecode(os.fspath(database)))
    except TypeError:
        return False
    query = parse_qs(target.query)
    return (target.scheme == SQLITE_FILE_URI_SCHEME
            and query.get(SQLITE_MEMORY_MODE_QUERY_KEY) == [SQLITE_READONLY_MODE_QUERY_VALUE]
            and query.get(SQLITE_IMMUTABLE_QUERY_KEY) == [SQLITE_IMMUTABLE_QUERY_VALUE]
            and database_path.parent == resolved_capability_catalog_directory())


def isolated_sqlite_allowed_roots():
    """Resolve the current scratch roots and the original isolated home."""
    live_allowed_roots = tuple(
        Path(root_value).expanduser().resolve()
        for environment_key in ISOLATED_SQLITE_ROOT_ENVIRONMENT_KEYS
        if (root_value := os.environ.get(environment_key))
    )
    return live_allowed_roots + (
        (ISOLATED_SQLITE_IMPORT_HOME_ROOT.expanduser().resolve(),)
        if ISOLATED_SQLITE_IMPORT_HOME_ROOT is not None else ()
    )


def validate_isolated_sqlite_open_path(database):
    """Fail closed when an isolated test's SQLite file is the account's own or escapes every scratch root."""
    database_path = isolated_sqlite_target_path(database)
    if database_path is None or is_coverage_data_file_path(database_path):
        return
    allowed_roots = isolated_sqlite_allowed_roots()
    reaches_account_ledger_home = isolated_sqlite_reaches_account_ledger_home(database_path)
    if not reaches_account_ledger_home and any(
            database_path == allowed_root or allowed_root in database_path.parents for allowed_root in allowed_roots):
        return
    if isolated_sqlite_is_readonly_capability_catalog(database, database_path):
        return
    if reaches_account_ledger_home:
        raise IsolatedSQLitePathError(
            f"a run with {ISOLATED_TEST_ENVIRONMENT_KEY} set tried to open this account's own spendguard state: "
            f"{database_path}. The flag reports isolation, it does not create it. Run the file through "
            f"scripts/test/chunked_suite.py, or unset {ISOLATED_TEST_ENVIRONMENT_KEY} and SPENDGUARD_HOME."
        )
    allowed_root_list = ", ".join(os.fspath(allowed_root) for allowed_root in allowed_roots) or "<none>"
    raise IsolatedSQLitePathError(
        f"isolated SQLite path escaped scratch roots: {database_path}; allowed roots: {allowed_root_list}"
    )


def isolated_sqlite_connect_audit_hook(event, arguments):
    """Audit every Python SQLite open made after spendguard config is imported."""
    if event != SQLITE_CONNECT_AUDIT_EVENT or not arguments:
        return
    # Test files skip their own temporary home for any non-empty value, so any non-empty value is guarded.
    if not os.environ.get(ISOLATED_TEST_ENVIRONMENT_KEY):
        return
    validate_isolated_sqlite_open_path(arguments[0])


if directly_run_isolated_store_test():
    # Ordinary processes never install this file hook. Compute the account
    # identity before installation, while resolution cannot enter our hook.
    ISOLATED_STORE_ACCOUNT_ROOT = account_ledger_home()
    sys.addaudithook(isolated_store_path_audit_hook)
