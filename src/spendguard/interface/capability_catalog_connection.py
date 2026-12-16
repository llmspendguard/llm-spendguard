"""Open a current capability catalog, compiling an atomic cache entry if needed.

The content hash is authoritative whenever source metadata has changed. A
separate index records the file names, sizes, and nanosecond modification times
associated with a verified catalogue. Matching metadata allows later processes
to avoid reading source contents, while walking the tree detects added and
removed files. As with any stat-based cache, a writer that changes bytes while
preserving size and modification time can evade this fast check on platforms
without nanosecond change time.

Catalogues use content-addressed names and are compiled under a process lock.
The index is atomically replaced only after the catalogue has been verified;
it is safe for multiple processes to publish the same index concurrently. A
packaged catalogue may be used even when the optional index cannot be written.
The chosen cache directory is outside the checkout so read-only exports work.
"""

from collections.abc import Iterator
from contextlib import closing, contextmanager
from functools import cache
from importlib.resources import as_file, files
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import warnings


CAPABILITY_CATALOG_RESOURCE = "capability_catalog.sqlite3"
CAPABILITY_SIGNATURE_SUFFIX = ".signature.json"
CAPABILITY_CATALOG_SUFFIX = ".sqlite3"
CAPABILITY_CATALOG_DIGEST_LENGTH = hashlib.sha256().digest_size * 2
CAPABILITY_CATALOG_SECONDS_PER_DAY = 24 * 60 * 60
CAPABILITY_HEX_DIGITS = "0123456789abcdef"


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
    from spendguard.store.configuration import resolved_capability_catalog_directory
    package_root = Path(__file__).resolve().parents[1]
    cache_root = resolved_capability_catalog_directory()
    source_root = package_root.parent
    if (source_root.parent / "pyproject.toml").is_file():
        source_root = source_root.parent
    if cache_root.is_relative_to(source_root):
        raise CapabilityCatalogCacheError(f"capability catalog cache is inside source tree: {cache_root}")
    return cache_root / (key + ".sqlite3")


def capability_signature_walk_error(error):
    """Never treat an unreadable source directory as an absent input."""
    raise error


def capability_input_signature():
    """Stat every source input, including newly added and removed files."""
    from .capability_ast_source_extraction import capability_catalog_input_paths
    root = Path(__file__).resolve().parents[1]
    entries = []
    for path in capability_catalog_input_paths(root):
        stat = path.stat()
        entries.append((str(path.relative_to(root)), stat.st_size, stat.st_mtime_ns, getattr(stat, "st_ctime_ns", None) if os.name == "posix" else None))
    return sorted(entries)


def capability_signature_index_path():
    """Identify the source tree and interpreter without reading input contents."""
    identity = (str(Path(__file__).resolve().parents[1]), sys.implementation.name, *sys.version_info[:2])
    token = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return capability_catalog_auxiliary_directory(token) / (token + CAPABILITY_SIGNATURE_SUFFIX)


def capability_catalog_auxiliary_directory(key):
    """Keep coordination files in the named directory, or beside the default cache."""
    from spendguard.store.configuration import configured_capability_catalog_directory
    directory = capability_catalog_cache_path(key).parent
    return directory if configured_capability_catalog_directory() is not None else directory.parent


def capability_read_warm_catalog():
    """Open an indexed catalogue only if every source stat still matches."""
    try:
        with capability_signature_index_path().open() as stream:
            record = json.load(stream)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    try:
        expected = [tuple(row) for row in record["signature"]]
        key = record["key"]
    except (KeyError, TypeError):
        return None
    if capability_input_signature() != expected:
        return None
    return capability_open_indexed_catalog(record, key)


def capability_open_indexed_catalog(record, key):
    """Open the verified packaged or cached catalog named by an index."""
    with as_file(files(__package__).joinpath(CAPABILITY_CATALOG_RESOURCE)) as shipped:
        connection = capability_open_matching_catalog(shipped, key)
    if connection is not None or record.get("shipped"):
        return connection
    return capability_open_cached_catalog(key)


@contextmanager
def capability_signature_publication_lock(destination):
    """Serialize index publication and deletion without removing its lock inode."""
    import fcntl

    lock = destination.with_name(destination.name + ".lock")
    with lock.open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        yield


def capability_publish_signature(key, signature, shipped=False):
    """Atomically publish the index only after its catalogue is available."""
    destination = capability_signature_index_path()
    with capability_signature_publication_lock(destination):
        descriptor, temporary = tempfile.mkstemp(prefix=destination.name, dir=destination.parent)
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump({"key": key, "signature": signature,
                           "shipped": shipped}, stream)
            os.replace(temporary, destination)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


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
        lock = capability_catalog_auxiliary_directory(key) / (key + ".lock")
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


def capability_open_cached_catalog(key):
    """Open and timestamp a cache hit while excluding concurrent pruning."""
    import fcntl

    resource = capability_catalog_cache_path(key)
    if not resource.is_file():
        return None
    lock = capability_catalog_auxiliary_directory(key) / (key + ".lock")
    with lock.open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_SH)
        connection = capability_open_matching_catalog(resource, key)
        if connection is not None:
            try:
                os.utime(resource, None)
            except OSError:
                connection.close()
                raise
        return connection


def capability_prune_cache_entry(resource, key, cutoff, auxiliary):
    """Remove a cold entry only under its nonblocking exclusive lock."""
    import fcntl

    lock = auxiliary / (key + ".lock")
    with lock.open("a") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        try:
            info = resource.stat(follow_symlinks=False)
        except FileNotFoundError:
            return False
        if max(info.st_atime, info.st_mtime) >= cutoff:
            return False
        resource.unlink()
        capability_prune_catalog_signatures(key, auxiliary)
        return True


def capability_prune_catalog_signatures(key, directory):
    """Delete signature indexes referring to a removed cache entry."""
    with os.scandir(directory) as entries:
        for entry in entries:
            if not entry.name.endswith(CAPABILITY_SIGNATURE_SUFFIX) or not entry.is_file(follow_symlinks=False):
                continue
            signature = Path(entry.path)
            with capability_signature_publication_lock(signature):
                try:
                    with signature.open() as stream:
                        record = json.load(stream)
                except FileNotFoundError:
                    continue
                except (ValueError, TypeError):
                    continue
                if isinstance(record, dict) and record.get("key") == key and not record.get("shipped"):
                    signature.unlink()


def prune_cold_capability_catalogs(home, max_age_days, now=None):
    """Prune noncurrent, cold catalog data within the selected home only."""
    from .capability_ast_source_extraction import capability_catalog_source_key
    from spendguard.store.configuration import (
        active_spendguard_home, configured_capability_catalog_directory, resolved_capability_catalog_directory,
    )

    configured = configured_capability_catalog_directory()
    directory = resolved_capability_catalog_directory()
    if configured is None:
        directory = home / directory.relative_to(active_spendguard_home().resolve())
    auxiliary = directory if configured is not None else directory.parent
    if not directory.is_relative_to(home) or not directory.is_dir():
        return 0
    current_key = capability_catalog_source_key()
    cutoff = (time.time() if now is None else now) - float(max_age_days) * CAPABILITY_CATALOG_SECONDS_PER_DAY
    removed = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            name = entry.name
            key = name.removesuffix(CAPABILITY_CATALOG_SUFFIX)
            if (not name.endswith(CAPABILITY_CATALOG_SUFFIX) or len(key) != CAPABILITY_CATALOG_DIGEST_LENGTH
                    or any(char not in CAPABILITY_HEX_DIGITS for char in key) or key == current_key
                    or not entry.is_file(follow_symlinks=False)):
                continue
            removed += capability_prune_cache_entry(Path(entry.path), key, cutoff, auxiliary)
    return removed


def capability_open_or_compile_cache(key):
    """Open the current entry, compiling it under its lock if absent."""
    resource = capability_catalog_cache_path(key)
    connection = capability_open_cached_catalog(key)
    if connection is None:
        resource = capability_cached_catalog_resource(key)
        connection = capability_open_cached_catalog(key)
        if connection is None:
            raise CapabilityCatalogCacheError(f"compiled capability catalog has an invalid source key: {resource}")
    return connection


def capability_index_verified_catalog(connection, key, signature, is_shipped):
    """Publish a matching signature, retaining read-only packaged operation."""
    if capability_input_signature() != signature:
        connection.close()
        raise CapabilityCatalogCacheError("capability source changed during catalog indexing")
    try:
        capability_signature_index_path().parent.mkdir(parents=True, exist_ok=True)
        capability_publish_signature(key, signature, shipped=is_shipped)
    except OSError as exc:
        warnings.warn(f"capability catalog signature unavailable; source contents will be rechecked: {exc}",
                      RuntimeWarning, stacklevel=2)


@contextmanager
def open_capability_catalog() -> Iterator[sqlite3.Connection]:
    """Use a matching packaged catalog or the cache entry for the current sources."""
    connection = capability_read_warm_catalog()
    if connection is not None:
        with closing(connection):
            yield connection
        return
    from .capability_ast_source_extraction import capability_catalog_source_key

    signature = capability_input_signature()
    key = capability_catalog_source_key()
    with as_file(files(__package__).joinpath(CAPABILITY_CATALOG_RESOURCE)) as shipped:
        connection = capability_open_matching_catalog(shipped, key)
        is_shipped = connection is not None
        if connection is None:
            connection = capability_open_or_compile_cache(key)
        capability_index_verified_catalog(connection, key, signature, is_shipped)
        with closing(connection):
            yield connection
