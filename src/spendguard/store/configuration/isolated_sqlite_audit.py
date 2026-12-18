"""Confine SQLite opens during isolated test execution."""

import os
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


class IsolatedSQLitePathError(RuntimeError):
    """An isolated test tried to open SQLite state outside its scratch roots."""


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
