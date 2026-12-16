"""Maintain, compact, and query background-owned gate audit segments."""
from pathlib import Path


# Background-owned gate audit segments. The lock protects the short rename and
# append operations; compression happens outside it.
GATE_AUDIT_SEGMENT_BYTES = 64 * 1024 * 1024
GATE_AUDIT_FIRST_SEGMENT = 1


def gate_audit_lock(path):
    """Lock the stable sidecar, never the inode that rotation renames."""
    import fcntl
    from contextlib import contextmanager

    path = Path(path)

    @contextmanager
    def locked():
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path) + ".lock", "a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)
    return locked()


def _gate_segment_catalog_entry(segment):
    """Summarize every record in one immutable gate segment."""
    import gzip
    import json
    opener = gzip.open if segment.suffix == ".gz" else open
    batches, stamps = set(), []
    with opener(segment, "rt", encoding="utf-8") as stream:
        for line in stream:
            record = json.loads(line)
            if record.get("batch_id") is not None:
                batches.add(str(record["batch_id"]))
            if record.get("ts") is not None:
                stamps.append(str(record["ts"]))
    return {"batches": sorted(batches), "start": min(stamps, default=None),
            "end": max(stamps, default=None)}


def _write_gate_segment_catalog(path, catalog, *, building=False):
    """Publish the catalog in the log's directory with atomic replacement."""
    from spendguard.store.configuration import update_json
    catalog_path = path.with_name(path.name + (".index-building.json" if building else ".index.json"))
    update_json(catalog_path, lambda _previous: catalog, replace_existing=True,
                quarantine_unparseable=True, keep_backups=0, required=True, rotate_previous=True)


def _gate_segment_catalog_valid(path, catalog):
    """Validate catalog entries before using their segment paths."""
    return isinstance(catalog, dict) and not any(
            not isinstance(value, dict) or set(value) != {"batches", "start", "end"}
            or not isinstance(value["batches"], list)
            or any(not isinstance(batch, str) for batch in value["batches"])
            or any(value[key] is not None and not isinstance(value[key], str) for key in ("start", "end"))
            or not name.startswith(path.name + ".")
            or not name.removeprefix(path.name + ".").removesuffix(".gz").isdecimal()
            for name, value in catalog.items()
    )


def _load_gate_segment_catalog(path):
    """Read a complete catalog or report that background repair is required."""
    import json
    import logging
    catalog_path = path.with_name(path.name + ".index.json")
    try:
        if (path.with_name(path.name + ".index-dirty").exists()
                or path.with_name(path.name + ".index-building.json").exists()):
            raise ValueError("unfinished gate audit catalog update")
        catalog = json.loads(catalog_path.read_text())
        if not _gate_segment_catalog_valid(path, catalog):
            raise ValueError("invalid gate audit catalog")
        return catalog
    except (FileNotFoundError, ValueError, TypeError) as error:
        logging.getLogger(__name__).warning("Gate audit index incomplete; background rebuild required: %s", error)
        raise RuntimeError("gate audit index incomplete; background rebuild required") from error


def maintain_gate_audit_index_batch(path):
    """Index one legacy segment per background pass, publishing only when complete."""
    import json
    import logging
    import os

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    building = path.with_name(path.name + ".index-building.json")
    dirty = path.with_name(path.name + ".index-dirty")
    with gate_audit_lock(path):
        if not building.exists():
            try:
                _load_gate_segment_catalog(path)
                return {"indexed": 0, "complete": True}
            except RuntimeError:
                logging.getLogger(__name__).warning("Starting gate audit index rebuild: %s", path)
                _write_gate_segment_catalog(path, {}, building=True)
        try:
            catalog = json.loads(building.read_text())
            if not isinstance(catalog, dict):
                raise ValueError("invalid partial gate catalog")
        except (ValueError, OSError) as error:
            logging.getLogger(__name__).warning("Restarting damaged gate index rebuild: %s", error)
            catalog = {}
        prefix = path.name + "."
        cursor = max(catalog, default="")
        with os.scandir(path.parent) as entries:
            pending = min((entry.name for entry in entries
                           if entry.name > cursor and entry.name.startswith(prefix)
                           and entry.name.removeprefix(prefix).removesuffix(".gz").isdecimal()),
                          default=None)
        if pending is not None:
            catalog[pending] = _gate_segment_catalog_entry(path.parent / pending)
            _write_gate_segment_catalog(path, catalog, building=True)
            return {"indexed": 1, "cursor": pending, "complete": False}
        _write_gate_segment_catalog(path, catalog)
        if dirty.exists():
            dirty.unlink()
        building.unlink()
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return {"indexed": 0, "cursor": cursor, "complete": True}


def _gate_audit_entry_matches(entry, batch_id, since, until):
    """Filter segment metadata without opening irrelevant segments."""
    return not ((batch_id is not None and str(batch_id) not in entry["batches"])
                or (since is not None and entry["end"] is not None and entry["end"] < since)
                or (until is not None and entry["start"] is not None and entry["start"] > until))


def _gate_audit_record_matches(record, batch_id, since, until):
    """Apply exact batch and timestamp bounds to a record."""
    stamp = record.get("ts")
    return not ((batch_id is not None and str(record.get("batch_id")) != str(batch_id))
                or (since is not None and (stamp is None or stamp < since))
                or (until is not None and (stamp is None or stamp > until)))


def read_gate_audit_records(path, *, batch_id=None, since=None, until=None):
    """Read a stable snapshot of all retained segments and the live gate log."""
    from contextlib import ExitStack
    import gzip
    import json

    path = Path(path)
    with ExitStack() as opened:
        with gate_audit_lock(path):
            catalog = _load_gate_segment_catalog(path)
            segments = []
            for name, entry in catalog.items():
                if not _gate_audit_entry_matches(entry, batch_id, since, until):
                    continue
                suffix = name.removeprefix(path.name + ".").removesuffix(".gz")
                segments.append((int(suffix), name.endswith(".gz"), path.with_name(name)))
            streams = []
            for candidate in [*(item[2] for item in sorted(segments)), path]:
                if candidate.exists():
                    opener = gzip.open if candidate.suffix == ".gz" else open
                    streams.append(opened.enter_context(opener(candidate, "rt", encoding="utf-8")))
                elif candidate != path:
                    raise FileNotFoundError(f"indexed gate audit segment missing: {candidate}")
        for stream in streams:
            for line in stream:
                record = json.loads(line)
                if not _gate_audit_record_matches(record, batch_id, since, until):
                    continue
                yield record


def _compress_gate_audit_segments(path, prefix, catalog, pending):
    """Compress pending segments and atomically publish catalog updates."""
    import gzip
    import os
    import shutil
    import tempfile

    for source in pending:
        target = source.with_name(source.name + ".gz")
        with gate_audit_lock(path):
            if target.exists():
                numbers = [int(candidate.name.removeprefix(prefix).removesuffix(".gz"))
                           for candidate in path.parent.iterdir()
                           if candidate.name.startswith(prefix) and
                           candidate.name.removeprefix(prefix).removesuffix(".gz").isdecimal()]
                new_source = path.with_name(prefix + str(max(numbers) + 1))
                source.rename(new_source)
                catalog[new_source.name] = catalog.pop(source.name, _gate_segment_catalog_entry(new_source))
                source = new_source
                target = source.with_name(source.name + ".gz")
        descriptor, temp_name = tempfile.mkstemp(dir=path.parent, prefix=target.name + ".tmp-")
        try:
            with os.fdopen(descriptor, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb") as compressed, source.open("rb") as original:
                shutil.copyfileobj(original, compressed)
            with open(temp_name, "rb") as durable:
                os.fsync(durable.fileno())
            with gzip.open(temp_name, "rb") as verified, source.open("rb") as original:
                while True:
                    original_chunk = original.read(shutil.COPY_BUFSIZE)
                    if verified.read(shutil.COPY_BUFSIZE) != original_chunk:
                        raise OSError("gate audit compression verification failed")
                    if not original_chunk:
                        break
            with gate_audit_lock(path):
                os.link(temp_name, target)
                catalog[target.name] = catalog.pop(source.name)
                _write_gate_segment_catalog(path, catalog)
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                    source.unlink()
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)


def compact_gate_audit_log(path, max_bytes=GATE_AUDIT_SEGMENT_BYTES):
    """Rotate a bounded live log and resume compression after interruption."""
    import os

    path = Path(path)
    if not maintain_gate_audit_index_batch(path)["complete"]:
        raise RuntimeError("gate audit index incomplete; background rebuild required")
    with gate_audit_lock(path):
        catalog = _load_gate_segment_catalog(path)
        dirty = path.with_name(path.name + ".index-dirty")
        with dirty.open("w") as marker:
            marker.flush()
            os.fsync(marker.fileno())
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        prefix = path.name + "."
        existing = []
        for candidate in path.parent.iterdir():
            suffix = candidate.name.removeprefix(prefix).removesuffix(".gz")
            if candidate.name.startswith(prefix) and suffix.isdecimal():
                existing.append(int(suffix))
                if candidate.name not in catalog:
                    catalog[candidate.name] = _gate_segment_catalog_entry(candidate)
        if path.exists() and path.stat().st_size >= max_bytes:
            number = max(existing, default=GATE_AUDIT_FIRST_SEGMENT - 1) + 1
            rotated = path.with_name(prefix + str(number))
            path.rename(rotated)
            catalog[rotated.name] = _gate_segment_catalog_entry(rotated)
            _write_gate_segment_catalog(path, catalog)
        pending = [candidate for candidate in path.parent.iterdir()
                   if candidate.name.startswith(prefix)
                   and candidate.name.removeprefix(prefix).isdecimal()]
        for source in pending:
            if source.name not in catalog:
                catalog[source.name] = _gate_segment_catalog_entry(source)
        _write_gate_segment_catalog(path, catalog)
    _compress_gate_audit_segments(path, prefix, catalog, pending)
    with gate_audit_lock(path):
        dirty.unlink()

