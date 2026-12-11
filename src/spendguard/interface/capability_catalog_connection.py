"""Open a current capability catalog, compiling an atomic cache entry if needed."""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from functools import cache
from importlib.resources import as_file, files
from pathlib import Path
import sqlite3

CAPABILITY_CATALOG_RESOURCE = "capability_catalog.sqlite3"
CAPABILITY_CACHE_DIRECTORY = "capability-catalog"
CAPABILITY_CACHE_PARENT = "cache"


class CapabilityCatalogCacheError(RuntimeError):
    """A current capability catalog cannot be safely cached."""


@cache
def load_capability_cli_dispatch_bindings():
    """Load reviewed command routing from the compiled catalogue."""
    import json
    from types import MappingProxyType
    from .capability_cli_projection_models import CapabilityCliDispatchBinding

    with open_capability_catalog() as connection:
        return MappingProxyType({command: CapabilityCliDispatchBinding(**json.loads(record))
                                 for command, record in connection.execute(
                                     "SELECT command, declaration_json FROM capability_cli_dispatch_declaration ORDER BY rowid"
                                 )})


def capability_catalog_cache_path(key):
    """Return the content-addressed cache entry for the current source key."""
    from spendguard.store.configuration import active_spendguard_home

    cache_root = active_spendguard_home().expanduser().resolve() / CAPABILITY_CACHE_PARENT / CAPABILITY_CACHE_DIRECTORY
    package_root = Path(__file__).resolve().parents[1]
    if cache_root.is_relative_to(package_root):
        raise CapabilityCatalogCacheError(f"capability catalog cache is inside source tree: {cache_root}")
    return cache_root / (key + ".sqlite3")


def capability_open_matching_catalog(path, key):
    """Return an open read-only catalog only when its recorded key matches."""
    if not path.is_file():
        return None
    connection = None
    try:
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
        row = connection.execute("SELECT value FROM compile_meta WHERE key = ?", ("source_content_hash",)).fetchone()
        if row == (key,):
            return connection
    except sqlite3.DatabaseError:
        pass
    if connection is not None:
        connection.close()
    return None


def capability_compile_checked_cache(destination, key):
    """Check both the snapshot's recorded key and the live sources before publish.

    The two checks address different races: source changes may revert after the
    child captures a snapshot, so the current source key alone is insufficient.
    The regeneration caller removes the temporary file if either check fails.
    """
    from .capability_ast_source_extraction import capability_catalog_source_key
    from .capability_sqlite_compiler import compile_capability_sqlite

    compile_capability_sqlite(destination)
    compiled = capability_open_matching_catalog(Path(destination), key)
    if compiled is None:
        raise CapabilityCatalogCacheError("compiled capability catalog has an invalid source key")
    compiled.close()
    if capability_catalog_source_key() != key:
        raise CapabilityCatalogCacheError("capability source changed during catalog compilation")


def capability_cached_catalog_resource(key):
    """Build or reuse the content-addressed catalog."""
    resource = capability_catalog_cache_path(key)
    from .capability_catalog_regeneration import regenerate_capability_sqlite
    import fcntl
    try:
        resource.parent.mkdir(parents=True, exist_ok=True)
        lock = resource.parent.parent / (key + ".lock")
        with lock.open("a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            existing = capability_open_matching_catalog(resource, key)
            if existing is None:
                regenerate_capability_sqlite(lambda path: capability_compile_checked_cache(path, key), resource)
            else:
                existing.close()
    except OSError as exc:
        raise CapabilityCatalogCacheError(f"cannot write capability catalog cache: {resource}") from exc
    return resource


@contextmanager
def open_capability_catalog() -> Iterator[sqlite3.Connection]:
    """Use a matching packaged catalog or the cache entry for the current sources."""
    from .capability_ast_source_extraction import capability_catalog_source_key

    key = capability_catalog_source_key()
    with as_file(files(__package__).joinpath(CAPABILITY_CATALOG_RESOURCE)) as shipped:
        connection = capability_open_matching_catalog(shipped, key)
        if connection is None:
            resource = capability_catalog_cache_path(key)
            connection = capability_open_matching_catalog(resource, key)
            if connection is None:
                resource = capability_cached_catalog_resource(key)
                connection = capability_open_matching_catalog(resource, key)
                if connection is None:
                    raise CapabilityCatalogCacheError(f"compiled capability catalog has an invalid source key: {resource}")
        with closing(connection):
            yield connection
