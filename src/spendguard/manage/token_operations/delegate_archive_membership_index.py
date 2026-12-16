"""Maintain and validate the membership index for delegate record archives."""
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import tarfile
import tempfile
import time

from .delegate_archive_link_resolution import _resolve_indexed_delegate_member as _resolve_indexed_delegate_member

DELEGATE_RECORD_MANIFEST_MEMBER = ".spendguard-record-manifest.json"
DELEGATE_RECORD_EMPTY_FILES_KEY = "empty_files"
DELEGATE_RECORD_INDEX_SUFFIX = ".index.json"
DELEGATE_RECORD_INDEX_LOG = logging.getLogger(__name__)
DELEGATE_RECORD_INDEX_CURSOR = ".delegate-index-cursor"
DELEGATE_RECORD_ARCHIVE_GLOB = "*.tar.gz"
DELEGATE_RECORD_REPAIR_SUFFIX = ".index-repair"


def _delegate_record_member_name(filename):
    name = PurePosixPath(filename)
    if (name.is_absolute() or not name.parts or any(part in (".", "..") for part in name.parts)
            or str(name) == DELEGATE_RECORD_MANIFEST_MEMBER):
        raise ValueError(f"invalid delegate record member: {filename!r}")
    return str(name)


def _delegate_archive_index_path(archive_path):
    return archive_path.with_name(archive_path.name + DELEGATE_RECORD_INDEX_SUFFIX)


def _write_delegate_archive_state(path, value):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(value)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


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
    _write_delegate_archive_state(_delegate_archive_index_path(archive_path), json.dumps(index))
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
    except (FileNotFoundError, ValueError, KeyError, TypeError) as error:
        marker = archive_path.with_name(archive_path.name + DELEGATE_RECORD_REPAIR_SUFFIX)
        _write_delegate_archive_state(marker, "")
        raise RuntimeError(f"delegate archive index incomplete: {archive_path}") from error


def maintain_delegate_archive_index_batch(root):
    """Advance the durable cursor by one archive per background owner pass."""
    root = Path(root)
    if not root.is_dir():
        return {"complete": True, "indexed": 0, "cursor": ""}
    cursor_path = root / DELEGATE_RECORD_INDEX_CURSOR
    try:
        cursor = cursor_path.read_text()
    except FileNotFoundError:
        cursor = ""
    with os.scandir(root) as entries:
        repair = min((entry.name for entry in entries
                      if entry.name.endswith(DELEGATE_RECORD_ARCHIVE_GLOB.removeprefix("*")
                                             + DELEGATE_RECORD_REPAIR_SUFFIX)), default=None)
    if repair is not None:
        candidate = root / repair.removesuffix(DELEGATE_RECORD_REPAIR_SUFFIX)
        _rebuild_delegate_archive_index(candidate)
        (root / repair).unlink(missing_ok=True)
        return {"complete": False, "indexed": 1, "cursor": cursor}
    with os.scandir(root) as entries:
        name = min((entry.name for entry in entries if entry.name > cursor
                    and entry.name.endswith(DELEGATE_RECORD_ARCHIVE_GLOB.removeprefix("*"))), default=None)
    if name is None:
        return {"complete": True, "indexed": 0, "cursor": cursor}
    candidate = root / name
    indexed = 0
    try:
        _read_delegate_archive_index(candidate)
    except RuntimeError:
        _rebuild_delegate_archive_index(candidate)
        candidate.with_name(candidate.name + DELEGATE_RECORD_REPAIR_SUFFIX).unlink(missing_ok=True)
        indexed = 1
    _write_delegate_archive_state(cursor_path, name)
    return {"complete": False, "indexed": indexed, "cursor": name}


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
