"""Scan and account for home reclamation candidates."""
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
import re

from spendguard.platform.home_reclaim_allocation_ownership import reclaim_refusal_detail

RECLAIM_CAPABILITY_SQLITE_SUFFIX = '.sqlite3'
RECLAIM_CLAUDECODE_STATE_MODULE = "claudecode"
RECLAIM_CLAUDECODE_HISTORY_BATCH_SIZE = 32


def report_reclaim_unreviewed_caches(report, home):
    """Account for cache locations outside the selected home's authority."""
    from spendguard.store.configuration import reclaim_owned_capability_catalog_directory
    report['unreviewed'] = scan_reclaim_unreviewed_caches(home)
    if reclaim_owned_capability_catalog_directory(home) is None:
        report['unreviewed_reasons'] = {'capability_catalog': 'outside_reclaimed_home_or_symlink'}


def scan_reclaim_unreviewed_caches(home):
    """Count cache entries whose consumers cannot be proven from deployment records."""
    from spendguard.platform.distribution_user_site import USER_SITE_RUNTIME_SETTING
    from spendguard.platform.home_reclaim_references import reclaim_home_config_value
    from spendguard.store.configuration import (
        CONFIG_JSON, sections,
    )
    from spendguard.store.configuration import reclaim_owned_capability_catalog_directory

    declaration = next(item for item in sections()['distribute'] if item['key'] == USER_SITE_RUNTIME_SETTING)
    runtime_default = home / Path(declaration['default']).relative_to(CONFIG_JSON.parent)
    runtime_root = Path(reclaim_home_config_value(home, 'distribute', USER_SITE_RUNTIME_SETTING,
                                                  runtime_default)).expanduser()
    catalog_root = reclaim_owned_capability_catalog_directory(home)
    roots = {'capability_catalog': catalog_root, 'user_runtimes': runtime_root}
    counts = {}
    for label, root in roots.items():
        if root is None:
            counts[label] = None
            continue
        try:
            root.lstat()
        except FileNotFoundError:
            counts[label] = 0
            continue
        except OSError:
            counts[label] = None
            continue
        try:
            if root.is_symlink() or not root.is_dir():
                counts[label] = None
            elif label == 'capability_catalog':
                counts[label] = sum(1 for path in root.iterdir() if path.suffix == RECLAIM_CAPABILITY_SQLITE_SUFFIX)
            else:
                counts[label] = sum(1 if version.is_symlink() or not version.is_dir()
                                    else sum(1 for _ in version.iterdir()) for version in root.iterdir())
        except OSError:
            counts[label] = None
    return counts


def reclaim_ranked_state_history(home, module, snapshots, keep):
    """Keep the configured generations, or just the rotated Claude Code backup."""
    ordered = sorted(snapshots, key=lambda item: item[0], reverse=True)
    previous = home / f"{module}_state.json~"
    if module == RECLAIM_CLAUDECODE_STATE_MODULE and previous.is_file() and not previous.is_symlink():
        return [path for _stamp, path in ordered[:RECLAIM_CLAUDECODE_HISTORY_BATCH_SIZE]]
    return [path for _stamp, path in ordered[keep:]]


def reclaim_expired_state_snapshots(home, policy, refusal_type, pending=None, snapshot_name=None):
    """Find snapshots outside their configured retention rank."""
    if not policy["enabled"]:
        return []
    grammar = re.compile(str(policy["pattern"]))
    by_module: dict[str, list[tuple[datetime, Path]]] = defaultdict(list)
    for path in home.iterdir():
        if not path.is_file():
            continue
        match = grammar.fullmatch(snapshot_name if path == pending else path.name)
        if match is None:
            continue
        stamp = datetime.strptime(match.group("stamp"), str(policy["timestamp_format"])).replace(tzinfo=timezone.utc)
        by_module[match.group("module")].append((stamp, path))
    keep = int(policy["keep_per_module"])
    if keep < 0:
        raise refusal_type("state snapshot keep count must be non-negative")
    return [path for module, snapshots in by_module.items()
            for path in reclaim_ranked_state_history(home, module, snapshots, keep)]


def scan_reclaim_category_evidence(category, paths, reclaim_home, policy, now, _contained_tree_size,
                          _check_reclaim_candidate, HomeReclaimRefusal, worktree_category):
    """Scan one selected category and distinguish refusals from evaluation errors.

    Every candidate is sized before its eligibility is checked, so the report
    accounts for refused artifacts as well as those selected for removal.
    """
    from spendguard.platform import home_reclaim_references as reclaim_refs
    from spendguard.platform.home_reclaim_references import (
        ReclaimReferenceRefusal, ReclaimReferenceUnknown,
    )
    from spendguard.platform.home_reclaim_abandoned_delegate_jobs import record_reclaim_scan_abandonment
    refusals = []
    accepted: list[tuple[Path, int]] = []
    held_bytes = refused_bytes = could_not_evaluate = 0
    reasons: dict[str, int] = defaultdict(int)
    abandoned_items = []
    for path in paths:
        size = 0
        try:
            from spendguard.platform.home_reclaim_mount_snapshot import reclaim_check_mount_boundaries
            reclaim_check_mount_boundaries(path, policy['_reclaim_mount_points'], HomeReclaimRefusal)
            snapshot_pattern = (str(policy["state_snapshots"]["pattern"]) if category == "state_snapshots"
                                else policy["ephemeral"].get(category, {}).get("file_pattern"))
            size = _contained_tree_size(path, reclaim_home, policy["protection"],
                                        allowed_live_state_pattern=snapshot_pattern,
                                        protect_nested=category in policy["caches"])
            held_bytes += size
            _check_reclaim_candidate(path, category, reclaim_home, policy, now)
            record_reclaim_scan_abandonment(path, reclaim_home, policy, now, worktree_category,
                                            abandoned_items, reclaim_refs)
            accepted.append((path, size))
        except (HomeReclaimRefusal, ReclaimReferenceRefusal, ReclaimReferenceUnknown, OSError) as error:
            detail = reclaim_refusal_detail(error)
            reason = detail.replace(str(path), "<candidate>")
            if isinstance(error, (OSError, ReclaimReferenceUnknown)):
                could_not_evaluate += 1
            else:
                reasons[reason] += 1
            refused_bytes += size
            refusals.append({"path": str(path), "reason": detail})
    category_bytes = sum(size for _path, size in accepted)
    summary = {
        "count": len(accepted), "bytes": category_bytes, "deleted": 0,
        "compacted": 0, "compacted_bytes_before": 0, "compacted_bytes_after": 0,
        "items": [str(path) for path, _size in accepted],
        "held_bytes": held_bytes, "eligible_bytes": category_bytes,
        "refused_bytes": refused_bytes, "reasons": dict(reasons),
        "could_not_evaluate": could_not_evaluate,
        "abandoned": len(abandoned_items), "abandoned_items": abandoned_items,
    }

    return accepted, summary, refusals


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
        if not isinstance(catalog, dict) or any(
            not isinstance(value, dict) or set(value) != {"batches", "start", "end"}
            or not isinstance(value["batches"], list)
            or any(not isinstance(batch, str) for batch in value["batches"])
            or any(value[key] is not None and not isinstance(value[key], str) for key in ("start", "end"))
            or not name.startswith(path.name + ".")
            or not name.removeprefix(path.name + ".").removesuffix(".gz").isdecimal()
            for name, value in catalog.items()
        ):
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
        candidates = sorted(candidate for candidate in path.parent.iterdir()
                            if candidate.name.startswith(prefix)
                            and candidate.name.removeprefix(prefix).removesuffix(".gz").isdecimal())
        pending = next((candidate for candidate in candidates if candidate.name not in catalog), None)
        if pending is not None:
            catalog[pending.name] = _gate_segment_catalog_entry(pending)
            _write_gate_segment_catalog(path, catalog, building=True)
            return {"indexed": 1, "complete": False}
        _write_gate_segment_catalog(path, catalog)
        if dirty.exists():
            dirty.unlink()
        building.unlink()
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return {"indexed": 0, "complete": True}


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
                if batch_id is not None and str(batch_id) not in entry["batches"]:
                    continue
                if since is not None and entry["end"] is not None and entry["end"] < since:
                    continue
                if until is not None and entry["start"] is not None and entry["start"] > until:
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
                if batch_id is not None and str(record.get("batch_id")) != str(batch_id):
                    continue
                stamp = record.get("ts")
                if since is not None and (stamp is None or stamp < since):
                    continue
                if until is not None and (stamp is None or stamp > until):
                    continue
                yield record


def compact_gate_audit_log(path, max_bytes=GATE_AUDIT_SEGMENT_BYTES):
    """Rotate a bounded live log and resume compression after interruption."""
    import gzip
    import os
    import shutil
    import tempfile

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
    with gate_audit_lock(path):
        dirty.unlink()


GATE_AUDIT_MIGRATION_BATCH = 100


def _submission_audit_catalog_paths(home):
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY
    catalog = Path(home) / (SUBMISSION_AUDIT_DIRECTORY + ".index.json")
    return catalog, catalog.with_name(catalog.name + ".dirty")


def _submission_audit_catalog_record(path):
    import json
    import logging
    try:
        record = json.loads(path.read_text())
    except (ValueError, UnicodeError) as error:
        logging.getLogger(__name__).warning("Submission audit index incomplete for %s: %s", path, error)
        return {"batch_id": None, "jsonl": None, "error": str(error)}
    if not isinstance(record, dict):
        logging.getLogger(__name__).warning("Submission audit index incomplete for %s: expected JSON object", path)
        return {"batch_id": None, "jsonl": None, "error": "expected JSON object"}
    return {key: str(record[key]) if record.get(key) is not None else None
            for key in ("batch_id", "jsonl")}


def _write_submission_audit_catalog(catalog_path, catalog):
    import hashlib
    import json
    from spendguard.store.configuration import update_json
    digest = hashlib.sha256(json.dumps(catalog, sort_keys=True).encode()).hexdigest()
    update_json(catalog_path, lambda _old: {"records": catalog, "digest": digest}, replace_existing=True,
                quarantine_unparseable=True, keep_backups=0, required=True, rotate_previous=True)


def _read_submission_audit_catalog(catalog_path, dirty):
    import hashlib
    import json
    from spendguard.generate.execution import SUBMISSION_AUDIT_SUFFIX
    if dirty.exists():
        raise ValueError("interrupted submission audit catalog update")
    envelope = json.loads(catalog_path.read_text())
    catalog = envelope["records"]
    if envelope["digest"] != hashlib.sha256(json.dumps(catalog, sort_keys=True).encode()).hexdigest():
        raise ValueError("submission audit catalog checksum mismatch")
    if not isinstance(catalog, dict) or any(
        not name.endswith(SUBMISSION_AUDIT_SUFFIX) or Path(name).name != name
        or not isinstance(entry, dict) or set(entry) not in ({"batch_id", "jsonl"}, {"batch_id", "jsonl", "error"})
        or any(value is not None and not isinstance(value, str) for value in entry.values())
        or ("error" in entry and not entry["error"])
        for name, entry in catalog.items()
    ):
        raise ValueError("invalid submission audit catalog")
    return catalog


def _load_submission_audit_catalog(home):
    import logging
    import time
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY, SUBMISSION_AUDIT_SUFFIX
    from spendguard.manage.token_operations import record_background_maintenance_outcome
    catalog_path, dirty = _submission_audit_catalog_paths(home)
    try:
        return _read_submission_audit_catalog(catalog_path, dirty)
    except (FileNotFoundError, ValueError, TypeError, KeyError) as error:
        started = time.monotonic()
        logging.getLogger(__name__).warning("Rebuilding submission audit catalog %s: %s", catalog_path, error)
        try:
            directory = Path(home) / SUBMISSION_AUDIT_DIRECTORY
            catalog = {}
            if directory.exists():
                for path in directory.iterdir():
                    if path.name.endswith(SUBMISSION_AUDIT_SUFFIX) and path.is_file() and not path.is_symlink():
                        catalog[path.name] = _submission_audit_catalog_record(path)
            _write_submission_audit_catalog(catalog_path, catalog)
            dirty.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError) as rebuild_error:
            record_background_maintenance_outcome("submission_audit_index_rebuild", {"catalog": str(catalog_path)},
                                                  time.monotonic() - started, rebuild_error)
            raise
        record_background_maintenance_outcome("submission_audit_index_rebuild", {"catalog": str(catalog_path)},
                                              time.monotonic() - started)
        return catalog


def publish_indexed_submission_audit(audit_path, record):
    """Publish one audit and update its catalog without scanning historical files."""
    import os
    from spendguard.store.configuration import sync_published_directory, update_json
    audit_path = Path(audit_path)
    home = audit_path.parent.parent
    catalog_path, dirty = _submission_audit_catalog_paths(home)
    with gate_audit_lock(catalog_path):
        try:
            catalog = _read_submission_audit_catalog(catalog_path, dirty)
        except (FileNotFoundError, ValueError, TypeError, KeyError):
            catalog = None
        with dirty.open("w") as marker:
            marker.flush()
            os.fsync(marker.fileno())
        sync_published_directory(home)
        update_json(audit_path, lambda _old: record, quarantine_unparseable=True)
        if catalog is not None:
            catalog[audit_path.name] = _submission_audit_catalog_record(audit_path)
            _write_submission_audit_catalog(catalog_path, catalog)
            dirty.unlink()
            sync_published_directory(home)


def lookup_moved_submission_audits(home, *, batch_id=None, jsonl_name=None):
    """Find indexed submission audit files by recorded batch id or JSONL name."""
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY
    if batch_id is None and jsonl_name is None:
        raise ValueError("a batch id or JSONL name is required")
    home = Path(home)
    catalog_path, _dirty = _submission_audit_catalog_paths(home)
    with gate_audit_lock(catalog_path):
        catalog = _load_submission_audit_catalog(home)
        result = []
        for name, entry in catalog.items():
            if "error" in entry:
                raise ValueError(f"submission audit index incomplete: {home / SUBMISSION_AUDIT_DIRECTORY / name}: "
                                 f"{entry['error']}")
            if batch_id is not None and entry["batch_id"] != str(batch_id):
                continue
            if jsonl_name is not None and (entry["jsonl"] is None or
                    str(jsonl_name) not in (entry["jsonl"], Path(entry["jsonl"]).name)):
                continue
            path = home / SUBMISSION_AUDIT_DIRECTORY / name
            if not path.is_file():
                raise FileNotFoundError(f"indexed submission audit missing: {path}")
            result.append(path)
        return result


def migrate_legacy_submission_audits(home, batch_size=GATE_AUDIT_MIGRATION_BATCH):
    """Atomically move one batch, refusing any destination collision."""
    import os
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY, SUBMISSION_AUDIT_SUFFIX
    from spendguard.platform.home_reclaim_exclusive_rename import reclaim_rename_without_replacement

    home = Path(home)
    target = home / SUBMISSION_AUDIT_DIRECTORY
    moved = 0
    with os.scandir(home) as entries:
        for entry in entries:
            if moved >= batch_size:
                break
            if not entry.name.endswith(SUBMISSION_AUDIT_SUFFIX) or not entry.is_file(follow_symlinks=False):
                continue
            target.mkdir(exist_ok=True)
            source = Path(entry.path)
            destination = target / entry.name
            catalog_path, dirty = _submission_audit_catalog_paths(home)
            with gate_audit_lock(catalog_path):
                catalog = _load_submission_audit_catalog(home)
                with dirty.open("w") as marker:
                    marker.flush()
                    os.fsync(marker.fileno())
                from spendguard.store.configuration import sync_published_directory
                sync_published_directory(home)
                try:
                    reclaim_rename_without_replacement(source, destination)
                except FileExistsError as error:
                    dirty.unlink(missing_ok=True)
                    raise FileExistsError(f"legacy submission audit destination collision: {destination}") from error
                sync_published_directory(home)
                sync_published_directory(target)
                catalog[destination.name] = _submission_audit_catalog_record(destination)
                _write_submission_audit_catalog(catalog_path, catalog)
                dirty.unlink()
                sync_published_directory(home)
            moved += 1
    return moved
