"""Maintain and query the catalog of migrated submission audits."""
from pathlib import Path

from spendguard.platform.gate_audit_segment_index import gate_audit_lock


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
    catalog_path, dirty = _submission_audit_catalog_paths(home)
    try:
        return _read_submission_audit_catalog(catalog_path, dirty)
    except (FileNotFoundError, ValueError, TypeError, KeyError) as error:
        raise RuntimeError("submission audit index incomplete; background rebuild required") from error


def maintain_submission_audit_catalog_batch(home, batch_size=GATE_AUDIT_MIGRATION_BATCH):
    """Rebuild a bounded number of moved-audit records per reclaim pass."""
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY, SUBMISSION_AUDIT_SUFFIX
    home = Path(home)
    catalog_path, dirty = _submission_audit_catalog_paths(home)
    building = catalog_path.with_name(catalog_path.name + ".building")
    with gate_audit_lock(catalog_path):
        if not building.exists():
            try:
                _read_submission_audit_catalog(catalog_path, dirty)
                return {"complete": True, "indexed": 0}
            except (FileNotFoundError, ValueError, TypeError, KeyError):
                _write_submission_audit_catalog(building, {})
        try:
            catalog = _read_submission_audit_catalog(building, building.with_name(building.name + ".dirty"))
        except (FileNotFoundError, ValueError, TypeError, KeyError):
            _write_submission_audit_catalog(building, {})
            catalog = {}
        directory = home / SUBMISSION_AUDIT_DIRECTORY
        indexed = 0
        if directory.exists():
            for path in directory.iterdir():
                if (path.name.endswith(SUBMISSION_AUDIT_SUFFIX) and path.is_file()
                        and not path.is_symlink() and path.name not in catalog):
                    catalog[path.name] = _submission_audit_catalog_record(path)
                    indexed += 1
                    if indexed >= batch_size:
                        break
        if indexed:
            _write_submission_audit_catalog(building, catalog)
            return {"complete": False, "indexed": indexed}
        _write_submission_audit_catalog(catalog_path, catalog)
        dirty.unlink(missing_ok=True)
        building.unlink()
        return {"complete": True, "indexed": 0}


def publish_indexed_submission_audit(audit_path, record):
    """Publish one audit and update its catalog without scanning historical files."""
    import os
    from spendguard.store.configuration import sync_published_directory, update_json
    audit_path = Path(audit_path)
    home = audit_path.parent.parent
    catalog_path, dirty = _submission_audit_catalog_paths(home)
    with gate_audit_lock(catalog_path):
        # A rebuild snapshot may contain an older version of this record.
        catalog_path.with_name(catalog_path.name + ".building").unlink(missing_ok=True)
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
    if not maintain_submission_audit_catalog_batch(home, batch_size)["complete"]:
        return 0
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
