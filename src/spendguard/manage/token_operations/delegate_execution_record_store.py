"""Read delegate execution evidence from live directories or compact archives.

Archives are siblings of their original execution directory. Empty files are
represented by names in the manifest, not by empty tar members. Lock files are
transient coordination artifacts and are not part of an archived record.
"""
import io
import filecmp
import gzip
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import tarfile
import tempfile
import time

DELEGATE_RECORD_ARCHIVE_SUFFIX = ".tar.gz"
DELEGATE_RECORD_MANIFEST_MEMBER = ".spendguard-record-manifest.json"
DELEGATE_RECORD_EMPTY_FILES_KEY = "empty_files"
DELEGATE_RECORD_LOCK_SUFFIX = ".lock"
DELEGATE_RECORD_VERIFY_CHUNK_BYTES = 1024 * 1024
DELEGATE_RECORD_GZIP_MTIME = 0
DELEGATE_RECORD_INDEX_SUFFIX = ".index.json"
DELEGATE_RECORD_INDEX_LOG = logging.getLogger(__name__)


def delegate_record_archive_path(directory):
    """Return the archive beside the execution directory."""
    directory = Path(directory)
    return directory.with_name(directory.name + DELEGATE_RECORD_ARCHIVE_SUFFIX)


def _delegate_record_member_name(filename):
    name = PurePosixPath(filename)
    if (name.is_absolute() or not name.parts or any(part in (".", "..") for part in name.parts)
            or str(name) == DELEGATE_RECORD_MANIFEST_MEMBER):
        raise ValueError(f"invalid delegate record member: {filename!r}")
    return str(name)


def _delegate_archive_index_path(archive_path):
    return archive_path.with_name(archive_path.name + DELEGATE_RECORD_INDEX_SUFFIX)


def _rebuild_delegate_archive_index(archive_path):
    """Rebuild missing or damaged membership evidence beside its archive."""
    from .lane_queue import record_background_maintenance_outcome

    started = time.monotonic()
    DELEGATE_RECORD_INDEX_LOG.warning("delegate archive index rebuild: %s", archive_path)
    with tarfile.open(archive_path, "r:gz") as archive:
        names, empty = _delegate_archive_membership(archive, archive_path)
        links = {name: archive.getmember(name).linkname for name in names if archive.getmember(name).issym()}
    stat = archive_path.stat()
    index = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
             "members": sorted(names), "empty": sorted(empty), "links": links}
    index["digest"] = hashlib.sha256(json.dumps(index, sort_keys=True).encode()).hexdigest()
    index_path = _delegate_archive_index_path(archive_path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=archive_path.parent, delete=False) as output:
            temporary = Path(output.name)
            json.dump(index, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, index_path)
        descriptor = os.open(archive_path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    record_background_maintenance_outcome("delegate_archive_index_rebuild", {"archive": str(archive_path)},
                                          time.monotonic() - started)
    return index


def _read_delegate_archive_index(archive_path):
    stat = archive_path.stat()
    try:
        index = json.loads(_delegate_archive_index_path(archive_path).read_text())
        digest = index.pop("digest")
        if (index["size"] != stat.st_size or index["mtime_ns"] != stat.st_mtime_ns
                or digest != hashlib.sha256(json.dumps(index, sort_keys=True).encode()).hexdigest()
                or not isinstance(index["members"], list) or not isinstance(index["empty"], list)
                or not isinstance(index["links"], dict)
                or not all(isinstance(name, str) for name in index["members"] + index["empty"])
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in index["links"].items())):
            raise ValueError("invalid delegate archive index")
        return index
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        started = time.monotonic()
        try:
            return _rebuild_delegate_archive_index(archive_path)
        except (OSError, ValueError, KeyError, EOFError, tarfile.TarError) as error:
            from .lane_queue import record_background_maintenance_outcome
            record_background_maintenance_outcome("delegate_archive_index_rebuild", {"archive": str(archive_path)},
                                                  time.monotonic() - started, error)
            raise


def _resolve_indexed_delegate_member(directory, name, links):
    visited = set()
    while name not in visited:
        visited.add(name)
        parts = PurePosixPath(name).parts
        for position in range(len(parts)):
            prefix = "/".join(parts[:position + 1])
            if prefix not in links:
                continue
            target = Path(os.path.abspath(directory / PurePosixPath(prefix).parent / links[prefix]))
            target = target.joinpath(*parts[position + 1:])
            try:
                name = target.relative_to(Path(os.path.abspath(directory))).as_posix()
            except ValueError:
                return None, target
            break
        else:
            return name, None
    raise OSError(f"delegate record symlink cycle: {name}")


def read_delegate_record_members(directory, filenames):
    """Read requested members in a single sequential archive traversal."""
    directory = Path(directory)
    names = [_delegate_record_member_name(filename) for filename in filenames]
    if directory.is_dir():
        return {name: (directory / name).read_bytes() for name in names}
    archive_path = delegate_record_archive_path(directory)
    index = _read_delegate_archive_index(archive_path)
    resolved = {name: _resolve_indexed_delegate_member(directory, name, index["links"]) for name in names}
    results = {}
    wanted = {}
    for name, (target, external) in resolved.items():
        if external is not None:
            results[name] = external.read_bytes()
        elif target in index["empty"]:
            results[name] = b""
        elif target not in index["members"]:
            raise FileNotFoundError(target)
        else:
            wanted.setdefault(target, []).append(name)
    if wanted:
        with tarfile.open(archive_path, "r|gz") as archive:
            for member in archive:
                if member.name in wanted:
                    if not member.isfile():
                        raise ValueError(f"delegate record member is not a regular file: {member.name}")
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise ValueError(f"unreadable delegate record member: {member.name}")
                    body = stream.read()
                    for name in wanted.pop(member.name):
                        results[name] = body
        if wanted:
            raise ValueError(f"delegate archive index disagrees with archive: {archive_path}")
    return results


def read_delegate_record_bytes(directory, filename):
    """Read the complete member, preserving missing-file and empty-file distinction."""
    directory = Path(directory)
    name = _delegate_record_member_name(filename)
    try:
        return (directory / name).read_bytes()
    except FileNotFoundError:
        # A compactor may have removed the directory during the read. If the
        # directory remains, its absence is authoritative during recovery.
        if directory.exists():
            raise
    return read_delegate_record_members(directory, [name])[name]


def read_delegate_record_text(directory, filename, *, encoding="utf-8", errors="strict"):
    """Decode one complete execution record member."""
    return read_delegate_record_bytes(directory, filename).decode(encoding, errors)


def delegate_record_member_exists(directory, filename):
    """Test for a member without treating a damaged archive as missing."""
    directory = Path(directory)
    name = _delegate_record_member_name(filename)
    if directory.is_dir():
        return (directory / name).exists()
    archive_path = delegate_record_archive_path(directory)
    try:
        index = _read_delegate_archive_index(archive_path)
    except FileNotFoundError:
        return False
    target, external = _resolve_indexed_delegate_member(directory, name, index["links"])
    return external.exists() if external is not None else target in index["members"] or target in index["empty"]


def list_delegate_record_directories(root):
    """List logical directory paths once, even during interrupted compaction."""
    root = Path(root)
    records = set()
    try:
        entries = list(root.iterdir())
    except FileNotFoundError:
        return []
    for entry in entries:
        if entry.is_dir():
            records.add(entry)
        elif entry.is_file() and entry.name.endswith(DELEGATE_RECORD_ARCHIVE_SUFFIX):
            records.add(entry.with_name(entry.name[:-len(DELEGATE_RECORD_ARCHIVE_SUFFIX)]))
    return sorted(records)


def _delegate_record_source_files(source_directory):
    files = {}
    if not Path(source_directory).is_dir():
        raise FileNotFoundError(source_directory)
    for entry in Path(source_directory).rglob("*"):
        relative = entry.relative_to(source_directory).as_posix()
        if entry.is_dir() and not entry.is_symlink():
            continue
        if not entry.is_symlink() and not entry.is_file():
            raise ValueError(f"delegate record contains non-regular file: {entry}")
        if relative == DELEGATE_RECORD_MANIFEST_MEMBER:
            raise ValueError(f"delegate record contains reserved member: {entry}")
        if not entry.name.endswith(DELEGATE_RECORD_LOCK_SUFFIX):
            files[relative] = entry
    return files


def _write_delegate_record_archive(source_files, destination):
    empty_files = sorted(name for name, path in source_files.items() if not path.is_symlink() and path.stat().st_size == 0)
    manifest = json.dumps({DELEGATE_RECORD_EMPTY_FILES_KEY: empty_files}).encode("utf-8")
    with gzip.GzipFile(filename="", mode="wb", fileobj=destination, mtime=DELEGATE_RECORD_GZIP_MTIME) as compressed, \
            tarfile.open(fileobj=compressed, mode="w") as archive:
        for name, path in sorted(source_files.items()):
            if path.is_symlink():
                info = tarfile.TarInfo(name)
                info.type = tarfile.SYMTYPE
                info.linkname = os.readlink(path)
                archive.addfile(info)
                continue
            size = path.stat().st_size
            if size:
                info = tarfile.TarInfo(name)
                info.size = size
                with path.open("rb") as stream:
                    archive.addfile(info, stream)
        info = tarfile.TarInfo(DELEGATE_RECORD_MANIFEST_MEMBER)
        info.size = len(manifest)
        archive.addfile(info, io.BytesIO(manifest))


def _delegate_archive_membership(archive, archive_path):
    members = archive.getmembers()
    names = [member.name for member in members]
    if len(names) != len(set(names)) or any(not (member.isfile() or member.issym()) for member in members):
        raise ValueError(f"invalid delegate record archive members: {archive_path}")
    manifest_member = archive.getmember(DELEGATE_RECORD_MANIFEST_MEMBER)
    if not manifest_member.isfile():
        raise ValueError(f"invalid delegate record manifest: {archive_path}")
    stream = archive.extractfile(manifest_member)
    if stream is None:
        raise ValueError(f"missing delegate record manifest: {archive_path}")
    empty_files = json.load(stream)[DELEGATE_RECORD_EMPTY_FILES_KEY]
    if not isinstance(empty_files, list) or any(not isinstance(name, str) for name in empty_files):
        raise ValueError(f"invalid delegate record manifest: {archive_path}")
    if len(empty_files) != len(set(empty_files)):
        raise ValueError(f"duplicate delegate record empty file: {archive_path}")
    archived_names = set(names) - {DELEGATE_RECORD_MANIFEST_MEMBER}
    if any(_delegate_record_member_name(name) != name for name in archived_names | set(empty_files)):
        raise ValueError(f"invalid delegate record member name: {archive_path}")
    if archived_names & set(empty_files):
        raise ValueError(f"duplicate delegate record content: {archive_path}")
    return archived_names, set(empty_files)


def _delegate_archive_verify_stream(member_stream, source_path, name):
    if source_path is None:
        while member_stream.read(DELEGATE_RECORD_VERIFY_CHUNK_BYTES):
            pass
        return
    with source_path.open("rb") as source:
        while True:
            chunk = member_stream.read(DELEGATE_RECORD_VERIFY_CHUNK_BYTES)
            if chunk != source.read(DELEGATE_RECORD_VERIFY_CHUNK_BYTES):
                raise ValueError(f"delegate record archive content mismatch: {name}")
            if not chunk:
                break


def _delegate_archive_verify_member(archive, name, source_path):
    member = archive.getmember(name)
    if member.issym():
        if source_path is not None and (not source_path.is_symlink() or os.readlink(source_path) != member.linkname):
            raise ValueError(f"delegate record symlink mismatch: {name}")
        return
    if source_path is not None and source_path.is_symlink():
        raise ValueError(f"delegate record member type mismatch: {name}")
    member_stream = archive.extractfile(member)
    if member_stream is None:
        raise ValueError(f"unreadable delegate record member: {name}")
    _delegate_archive_verify_stream(member_stream, source_path, name)


def _verify_delegate_record_archive(source_files, archive_path, allow_missing_source):
    with tarfile.open(archive_path, "r:gz") as archive:
        archived_names, empty_files = _delegate_archive_membership(archive, archive_path)
        all_names = archived_names | empty_files
        if not set(source_files) <= all_names or (not allow_missing_source and set(source_files) != all_names):
            raise ValueError(f"delegate record archive membership mismatch: {archive_path}")
        for name in archived_names:
            _delegate_archive_verify_member(archive, name, source_files.get(name))
        if any(source_files[name].is_symlink() or source_files[name].stat().st_size
               for name in empty_files & set(source_files)):
            raise ValueError(f"delegate record empty file mismatch: {archive_path}")


def ensure_verified_delegate_record_archive(source_directory, archive_path, *, rename_without_replacement,
                                            allow_missing_source=False):
    """Publish once, then verify every surviving file before reclaim may remove it.

    Missing source members are permitted only during a durably recorded removal.
    A pre-existing archive is never overwritten, including after interruption.
    """
    source_files = _delegate_record_source_files(Path(source_directory))
    archive_path = Path(archive_path)
    if archive_path.is_symlink():
        raise ValueError(f"delegate record archive is a symlink: {archive_path}")
    if not allow_missing_source or not archive_path.exists():
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=archive_path.parent, prefix=archive_path.name, delete=False) as output:
                temporary = Path(output.name)
                _write_delegate_record_archive(source_files, output)
                output.flush()
                os.fsync(output.fileno())
            try:
                rename_without_replacement(temporary, archive_path)
            except FileExistsError:
                if not filecmp.cmp(temporary, archive_path, shallow=False):
                    raise ValueError(f"delegate record archive conflict: {archive_path}")
            descriptor = os.open(archive_path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    _verify_delegate_record_archive(source_files, archive_path, allow_missing_source)
    _read_delegate_archive_index(archive_path)
