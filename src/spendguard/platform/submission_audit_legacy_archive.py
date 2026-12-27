"""Index read-only legacy submission archives and reconcile the old catalog."""
import hashlib
import json
import os
import time
from contextlib import closing
from pathlib import Path
import sqlite3
import tarfile

from spendguard.store.configuration import iter_unique_tar_members
from spendguard.platform.platform_accessors import sqlite_file_times
from spendguard.platform.submission_audit_record_encoding import GATE_AUDIT_MIGRATION_BATCH

LEGACY_SUBMISSION_ARCHIVE_GLOB = "batch-gate-audits-*.tar.gz"
LEGACY_SUBMISSION_INDEX = "legacy-submission-audits.sqlite3"
LEGACY_SUBMISSION_SUFFIX = ".gate.json"
# 41,000-member synthetic fixture: verified pass 12.057 s on 2026-12-16;
# reserve 1.5 times the rounded-up measurement for owner scheduling variation.
LEGACY_MIGRATION_MEASURED_PASS_SECONDS = 12.1
LEGACY_MIGRATION_PASS_MARGIN = 1.5
LEGACY_MIGRATION_MINIMUM_PASS_SECONDS = LEGACY_MIGRATION_MEASURED_PASS_SECONDS * LEGACY_MIGRATION_PASS_MARGIN


def _legacy_submission_connection(directory, index_name=LEGACY_SUBMISSION_INDEX):
    connection = sqlite3.connect(directory / index_name)
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS archives (name TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER);
        CREATE TABLE IF NOT EXISTS members (archive TEXT, member TEXT, audit_basename TEXT, jsonl TEXT,
            batch_id TEXT, PRIMARY KEY (archive, member)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS gaps (name TEXT PRIMARY KEY, reason TEXT);
        CREATE TABLE IF NOT EXISTS resolutions (name TEXT PRIMARY KEY, archive TEXT, member TEXT, state TEXT);
        CREATE TABLE IF NOT EXISTS catalog_entries (name TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
    """)
    return connection


def _verify_legacy_submission_member(source, connection, archive_path, member, jsonl, batch, content):
    old = source.execute("SELECT rowid, audit_basename, jsonl, basename, batch_id, content FROM members "
                         "WHERE archive=? AND member=?", (archive_path.name, member.name)).fetchone()
    if old is None or old[1:] != (Path(member.name).name, jsonl, Path(jsonl).name if jsonl else None, batch, content):
        raise RuntimeError(f"legacy submission index mismatch: {archive_path.name}:{member.name}")
    connection.execute("INSERT OR REPLACE INTO legacy_lookup_order VALUES (?, ?, ?)",
                       (archive_path.name, member.name, old[0]))


def _legacy_submission_index_archive(connection, archive_path, batch_size, *, source=None, deadline=None):
    """Resume a bounded batch, streaming from the start to validate member names."""
    stat = archive_path.stat()
    if sqlite_file_times(stat) is None:
        raise OSError(f"submission archive times outside SQLite range: {archive_path}")
    marker = "archive_progress:" + archive_path.name
    fingerprint = [stat.st_size, stat.st_mtime_ns]
    with connection:
        progress = connection.execute("SELECT value FROM state WHERE key=?", (marker,)).fetchone()
        saved = json.loads(progress[0]) if progress else None
        if source is not None or saved is None or saved[:2] != fingerprint:
            connection.execute("DELETE FROM gaps WHERE name LIKE ?", (archive_path.name + ":%",))
            connection.execute("DELETE FROM members WHERE archive=?", (archive_path.name,))
            if source is not None:
                connection.execute("DELETE FROM legacy_lookup_order WHERE archive=?", (archive_path.name,))
            connection.execute("DELETE FROM archives WHERE name=?", (archive_path.name,))
            connection.execute("DELETE FROM state WHERE key='catalog'")
            cursor = 0
        else:
            cursor = saved[2]
        seen = processed = 0
        exhausted = True
        with tarfile.open(archive_path, "r|gz") as archive:
            for member in iter_unique_tar_members(archive, archive_path, allow_directories=True, allow_symlinks=False):
                if source is None and deadline is not None and time.monotonic() >= deadline:
                    seen = max(seen, cursor)
                    exhausted = False
                    break
                if member.isdir():
                    continue
                if seen < cursor:
                    seen += 1
                    continue
                if source is None and processed == batch_size:
                    exhausted = False
                    break
                seen += 1
                processed += 1
                if not member.name.endswith(LEGACY_SUBMISSION_SUFFIX):
                    raise ValueError(f"invalid submission archive member: {archive_path}: {member.name}")
                stream = archive.extractfile(member)
                if stream is None:
                    raise ValueError(f"unreadable submission archive member: {archive_path}: {member.name}")
                content = stream.read()
                try:
                    record = json.loads(content)
                    if not isinstance(record, dict):
                        raise ValueError("expected JSON object")
                except (ValueError, UnicodeError) as error:
                    connection.execute("INSERT OR REPLACE INTO gaps VALUES (?, ?)",
                                       (f"{archive_path.name}:{member.name}", str(error)))
                    continue
                jsonl = str(record["jsonl"]) if record.get("jsonl") is not None else None
                batch = str(record["batch_id"]) if record.get("batch_id") is not None else None
                if source is not None:
                    _verify_legacy_submission_member(source, connection, archive_path, member, jsonl, batch, content)
                connection.execute("INSERT INTO members VALUES (?, ?, ?, ?, ?)",
                                   (archive_path.name, member.name, Path(member.name).name, jsonl,
                                    batch))
        current = archive_path.stat()
        if sqlite_file_times(current) is None:
            raise OSError(f"submission archive times outside SQLite range: {archive_path}")
        if current.st_size != stat.st_size or current.st_mtime_ns != stat.st_mtime_ns:
            raise OSError(f"submission archive changed while indexing: {archive_path}")
        if exhausted:
            connection.execute("INSERT OR REPLACE INTO archives VALUES (?, ?, ?)",
                               (archive_path.name, stat.st_size, stat.st_mtime_ns))
            connection.execute("DELETE FROM state WHERE key=?", (marker,))
        else:
            connection.execute("INSERT OR REPLACE INTO state VALUES (?, ?)",
                               (marker, json.dumps([*fingerprint, seen])))
    return exhausted


def _legacy_submission_reconcile_catalog(home, directory, connection, batch_size, *, deadline=None):
    catalog = home / (directory.name + ".index.json")
    if not catalog.exists():
        return True
    stat = catalog.stat()
    fingerprint = f"{stat.st_size}:{stat.st_mtime_ns}"
    previous = connection.execute("SELECT value FROM state WHERE key='catalog'").fetchone()
    if previous != (fingerprint,):
        envelope = json.loads(catalog.read_text())
        records = envelope["records"]
        if envelope["digest"] != hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest():
            raise ValueError(f"legacy submission catalog checksum mismatch: {catalog}")
        with connection:
            connection.execute("DELETE FROM gaps WHERE name IN (SELECT name FROM catalog_entries)")
            connection.execute("DELETE FROM catalog_entries")
            connection.execute("DELETE FROM resolutions")
            connection.execute("DELETE FROM state WHERE key='ready'")
            connection.executemany("INSERT INTO catalog_entries VALUES (?)", ((name,) for name in records))
            connection.execute("INSERT OR REPLACE INTO state VALUES ('catalog', ?)", (fingerprint,))
    names = connection.execute("SELECT name FROM catalog_entries WHERE name NOT IN "
                               "(SELECT name FROM resolutions) ORDER BY name LIMIT ?", (batch_size,)).fetchall()
    matches_by_name = {}
    for audit_name, archive_name, member_name in connection.execute(
            "SELECT audit_basename, archive, member FROM members WHERE audit_basename IN "
            "(SELECT name FROM catalog_entries WHERE name NOT IN "
            "(SELECT name FROM resolutions) ORDER BY name LIMIT ?)", (batch_size,)):
        matches_by_name.setdefault(audit_name, []).append((archive_name, member_name))
    with connection:
        for (name,) in names:
            if deadline is not None and time.monotonic() >= deadline:
                return False
            if Path(name).name != name or not name.endswith(LEGACY_SUBMISSION_SUFFIX):
                raise ValueError(f"invalid legacy submission catalog entry: {name}")
            if (directory / name).is_file():
                connection.execute("INSERT INTO resolutions VALUES (?, NULL, NULL, ?)", (name, "loose"))
                connection.execute("DELETE FROM gaps WHERE name=?", (name,))
                continue
            matches = matches_by_name.get(name, [])
            exact = [match for match in matches if match[1] == "moved/" + name]
            matches = exact if len(exact) == 1 else matches
            if len(matches) == 1:
                connection.execute("INSERT INTO resolutions VALUES (?, ?, ?, ?)", (name, *matches[0], "archive"))
                connection.execute("DELETE FROM gaps WHERE name=?", (name,))
            else:
                reason = ("ambiguous matching archive members" if matches else
                          "indexed loose audit missing and no matching archive member")
                connection.execute("INSERT INTO resolutions VALUES (?, NULL, NULL, ?)", (name, "gap"))
                connection.execute("INSERT OR REPLACE INTO gaps VALUES (?, ?)",
                                   (name, reason))
    return len(names) < batch_size


def maintain_legacy_submission_archive(home, batch_size=None, *, deadline=None):
    """Index at most one archive per owner pass and report unresolved catalog entries."""
    from spendguard.generate.execution import SUBMISSION_AUDIT_DIRECTORY
    batch_size = GATE_AUDIT_MIGRATION_BATCH if batch_size is None else batch_size
    if batch_size < 1:
        raise ValueError("batch size must be positive")
    home = Path(home)
    directory = home / SUBMISSION_AUDIT_DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    archives = sorted(directory.glob(LEGACY_SUBMISSION_ARCHIVE_GLOB))
    catalog = home / (directory.name + ".index.json")
    if not archives and not catalog.exists() and not (directory / LEGACY_SUBMISSION_INDEX).exists():
        return {"complete": True, "indexed": 0, "gaps": []}
    index = directory / LEGACY_SUBMISSION_INDEX
    if index.exists():
        with closing(sqlite3.connect(f"file:{index}?mode=ro", uri=True)) as check:
            columns = {row[1] for row in check.execute("PRAGMA table_info(members)")}
        if "content" in columns:
            return _migrate_legacy_submission_index(home, directory, archives, batch_size, deadline)
    return _maintain_legacy_submission_index(home, directory, archives, batch_size, deadline=deadline)


def _maintain_legacy_submission_index(home, directory, archives, batch_size, *, index_name=LEGACY_SUBMISSION_INDEX, source=None, deadline=None):
    with closing(_legacy_submission_connection(directory, index_name)) as connection:
        known = {row[0] for row in connection.execute("SELECT name FROM archives")}
        missing = known - {path.name for path in archives}
        if missing:
            raise FileNotFoundError(f"indexed submission archives missing: {sorted(missing)}")
        for archive_path in archives:
            if deadline is not None and time.monotonic() >= deadline:
                return {"complete": False, "indexed": 0, "gaps": []}
            stat = archive_path.stat()
            if sqlite_file_times(stat) is None:
                raise OSError(f"submission archive times outside SQLite range: {archive_path}")
            indexed_stat = connection.execute("SELECT size, mtime_ns FROM archives WHERE name=?",
                                              (archive_path.name,)).fetchone()
            if indexed_stat != (stat.st_size, stat.st_mtime_ns):
                if (source is not None and deadline is not None and
                        deadline - time.monotonic() <= LEGACY_MIGRATION_MINIMUM_PASS_SECONDS):
                    return {"complete": False, "indexed": 0, "gaps": [], "deferred": "insufficient budget"}
                with connection:
                    connection.execute("DELETE FROM state WHERE key='ready'")
                _legacy_submission_index_archive(connection, archive_path, batch_size, source=source, deadline=deadline)
                return {"complete": False, "indexed": 1, "gaps": []}
        if deadline is not None and time.monotonic() >= deadline:
            return {"complete": False, "indexed": 0, "gaps": []}
        complete = _legacy_submission_reconcile_catalog(home, directory, connection, batch_size, deadline=deadline)
        if not complete:
            return {"complete": False, "indexed": 0, "gaps": []}
        with connection:
            connection.execute("INSERT OR REPLACE INTO state VALUES ('ready', 'yes')")
        gaps = [{"name": name, "reason": reason} for name, reason in
                connection.execute("SELECT name, reason FROM gaps ORDER BY name")]
        return {"complete": True, "indexed": 0, "gaps": gaps}



def _migrate_legacy_submission_index(home, directory, archives, batch_size, deadline):
    """Build beside the immutable source, verify every member, then publish durably."""
    index = directory / LEGACY_SUBMISSION_INDEX
    staged_name = LEGACY_SUBMISSION_INDEX + ".compact-building"
    staged = directory / staged_name
    if deadline is not None and deadline - time.monotonic() <= LEGACY_MIGRATION_MINIMUM_PASS_SECONDS:
        return {"complete": False, "indexed": 0, "gaps": [], "deferred": "insufficient budget"}
    try:
        with closing(sqlite3.connect(f"file:{index}?mode=ro", uri=True)) as source:
            journal_mode = source.execute("PRAGMA journal_mode").fetchone()[0].lower()
            if journal_mode != "delete" or any(Path(str(index) + suffix).exists() for suffix in ("-wal", "-journal")):
                raise RuntimeError("legacy submission index migration unsafe: SQLite journal or WAL present")
            batch_indexes = []
            for index_row in source.execute("PRAGMA index_list(members)"):
                name, partial = index_row[1], index_row[4]
                columns = [row[2] for row in source.execute("SELECT * FROM pragma_index_info(?)", (name,))]
                if columns == ["batch_id"] and not partial:
                    batch_indexes.append(name)
            try:
                source.execute("SELECT rowid FROM members LIMIT 1").fetchone()
            except sqlite3.OperationalError as error:
                raise RuntimeError("legacy submission index migration unsafe: members lack rowid") from error
            for predicate, args in (("", ()), (" AND batch_id=?", ("",))):
                plan = source.execute("EXPLAIN QUERY PLAN SELECT archive, member, jsonl FROM members "
                                      "WHERE 1=1" + predicate, args).fetchall()
                allowed = {"SCAN members"}
                if predicate:
                    allowed.update(f"SEARCH members USING INDEX {name} (batch_id=?)" for name in batch_indexes)
                if len(plan) != 1 or plan[0][3] not in allowed:
                    raise RuntimeError("legacy submission index migration unsafe: unsupported lookup plan")
            with closing(_legacy_submission_connection(directory, staged_name)) as compact:
                with compact:
                    existing_order = compact.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                                     "AND name='legacy_lookup_order'").fetchone()
                    if not existing_order and compact.execute("SELECT 1 FROM members LIMIT 1").fetchone():
                        raise RuntimeError("legacy submission index migration retry: obsolete staging index")
                    compact.execute("CREATE TABLE IF NOT EXISTS legacy_lookup_order "
                                    "(archive TEXT, member TEXT, ordinal INTEGER, "
                                    "PRIMARY KEY (archive, member)) WITHOUT ROWID")
            result = _maintain_legacy_submission_index(home, directory, archives, batch_size,
                index_name=staged_name, source=source, deadline=deadline)
            if not result["complete"]:
                return result
            if deadline is not None and time.monotonic() >= deadline:
                return {**result, "complete": False}
            with closing(sqlite3.connect(f"file:{staged}?mode=ro", uri=True)) as compact:
                old_count = source.execute("SELECT count(*) FROM members").fetchone()[0]
                new_count = compact.execute("SELECT count(*) FROM members").fetchone()[0]
                if old_count != new_count:
                    raise RuntimeError("legacy submission index mismatch: member count")
        with staged.open("rb") as stream:
            os.fsync(stream.fileno())
        if deadline is not None and time.monotonic() >= deadline:
            return {**result, "complete": False}
        os.replace(staged, index)
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return result
    except Exception:
        staged.unlink(missing_ok=True)
        raise

def lookup_legacy_submission_audits(directory, *, batch_id=None, jsonl_name=None):
    """Resolve indexed members and stream each matching archive once."""
    index = directory / LEGACY_SUBMISSION_INDEX
    if not index.exists():
        if (directory.parent / (directory.name + ".index.json")).exists():
            raise RuntimeError("legacy submission audit index incomplete; background rebuild required")
        return []
    with closing(sqlite3.connect(f"file:{index}?mode=ro", uri=True)) as connection:
        if connection.execute("SELECT value FROM state WHERE key='ready'").fetchone() != ("yes",):
            raise RuntimeError("legacy submission audit index incomplete; background rebuild required")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(members)")}
        query, parameters = "SELECT archive, member, jsonl FROM members WHERE 1=1", []
        if batch_id is not None:
            query += " AND batch_id=?"
            parameters.append(str(batch_id))
        legacy_order = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                          "AND name='legacy_lookup_order'").fetchone() is not None
        if legacy_order:
            query += (" ORDER BY (SELECT ordinal FROM legacy_lookup_order WHERE "
                      "archive=members.archive AND member=members.member)")
        matches = [(archive, member) for archive, member, jsonl in connection.execute(query, parameters)
                   if jsonl_name is None or (jsonl is not None and
                      (jsonl == str(jsonl_name) or Path(jsonl).name == str(jsonl_name)))]
        if "content" in columns:
            return [json.loads(connection.execute("SELECT content FROM members WHERE archive=? AND member=?", key)
                               .fetchone()[0]) for key in matches]
    wanted = {}
    for archive_name, member_name in matches:
        wanted.setdefault(archive_name, set()).add(member_name)
    records = {} if legacy_order else []
    for archive_name, names in wanted.items():
        with tarfile.open(directory / archive_name, "r|gz") as archive:
            for member in iter_unique_tar_members(archive, directory / archive_name,
                                                   allow_directories=True, allow_symlinks=False):
                if member.name in names:
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise ValueError(f"unreadable submission archive member: {archive_name}: {member.name}")
                    record = json.load(stream)
                    if legacy_order:
                        records[(archive_name, member.name)] = record
                    else:
                        records.append(record)
                    names.remove(member.name)
            if names:
                raise ValueError(f"indexed submission archive members missing: {archive_name}: {sorted(names)}")
    return [records[key] for key in matches] if legacy_order else records
