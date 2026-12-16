"""Index read-only legacy submission archives and reconcile the old catalog."""
import hashlib
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tarfile

from spendguard.store.configuration import iter_unique_tar_members
from spendguard.platform.submission_audit_record_encoding import GATE_AUDIT_MIGRATION_BATCH

LEGACY_SUBMISSION_ARCHIVE_GLOB = "batch-gate-audits-*.tar.gz"
LEGACY_SUBMISSION_INDEX = "legacy-submission-audits.sqlite3"
LEGACY_SUBMISSION_SUFFIX = ".gate.json"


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


def _legacy_submission_index_archive(connection, archive_path, batch_size):
    """Resume a bounded batch, streaming from the start to validate member names."""
    stat = archive_path.stat()
    marker = "archive_progress:" + archive_path.name
    fingerprint = [stat.st_size, stat.st_mtime_ns]
    with connection:
        progress = connection.execute("SELECT value FROM state WHERE key=?", (marker,)).fetchone()
        saved = json.loads(progress[0]) if progress else None
        if saved is None or saved[:2] != fingerprint:
            connection.execute("DELETE FROM gaps WHERE name LIKE ?", (archive_path.name + ":%",))
            connection.execute("DELETE FROM members WHERE archive=?", (archive_path.name,))
            connection.execute("DELETE FROM archives WHERE name=?", (archive_path.name,))
            connection.execute("DELETE FROM state WHERE key='catalog'")
            cursor = 0
        else:
            cursor = saved[2]
        seen = processed = 0
        exhausted = True
        with tarfile.open(archive_path, "r|gz") as archive:
            for member in iter_unique_tar_members(archive, archive_path, allow_directories=True, allow_symlinks=False):
                if member.isdir():
                    continue
                if seen < cursor:
                    seen += 1
                    continue
                if processed == batch_size:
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
                connection.execute("INSERT INTO members VALUES (?, ?, ?, ?, ?)",
                                   (archive_path.name, member.name, Path(member.name).name, jsonl,
                                    batch))
        if archive_path.stat().st_size != stat.st_size or archive_path.stat().st_mtime_ns != stat.st_mtime_ns:
            raise OSError(f"submission archive changed while indexing: {archive_path}")
        if exhausted:
            connection.execute("INSERT OR REPLACE INTO archives VALUES (?, ?, ?)",
                               (archive_path.name, stat.st_size, stat.st_mtime_ns))
            connection.execute("DELETE FROM state WHERE key=?", (marker,))
        else:
            connection.execute("INSERT OR REPLACE INTO state VALUES (?, ?)",
                               (marker, json.dumps([*fingerprint, seen])))
    return exhausted


def _legacy_submission_reconcile_catalog(home, directory, connection, batch_size):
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


def maintain_legacy_submission_archive(home, batch_size=None):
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
            raise RuntimeError("cannot safely migrate legacy submission index while writers may be active")
    return _maintain_legacy_submission_index(home, directory, archives, batch_size)


def _maintain_legacy_submission_index(home, directory, archives, batch_size):
    with closing(_legacy_submission_connection(directory)) as connection:
        known = {row[0] for row in connection.execute("SELECT name FROM archives")}
        missing = known - {path.name for path in archives}
        if missing:
            raise FileNotFoundError(f"indexed submission archives missing: {sorted(missing)}")
        for archive_path in archives:
            stat = archive_path.stat()
            indexed_stat = connection.execute("SELECT size, mtime_ns FROM archives WHERE name=?",
                                              (archive_path.name,)).fetchone()
            if indexed_stat != (stat.st_size, stat.st_mtime_ns):
                with connection:
                    connection.execute("DELETE FROM state WHERE key='ready'")
                _legacy_submission_index_archive(connection, archive_path, batch_size)
                return {"complete": False, "indexed": 1, "gaps": []}
        complete = _legacy_submission_reconcile_catalog(home, directory, connection, batch_size)
        if not complete:
            return {"complete": False, "indexed": 0, "gaps": []}
        with connection:
            connection.execute("INSERT OR REPLACE INTO state VALUES ('ready', 'yes')")
        gaps = [{"name": name, "reason": reason} for name, reason in
                connection.execute("SELECT name, reason FROM gaps ORDER BY name")]
        return {"complete": True, "indexed": 0, "gaps": gaps}


def lookup_legacy_submission_audits(directory, *, batch_id=None, jsonl_name=None):
    """Resolve indexed members and stream each matching archive once."""
    index = directory / LEGACY_SUBMISSION_INDEX
    if not index.exists():
        if (directory.parent / (directory.name + ".index.json")).exists():
            raise RuntimeError("legacy submission audit index incomplete; background rebuild required")
        return []
    with sqlite3.connect(f"file:{index}?mode=ro", uri=True) as connection:
        if connection.execute("SELECT value FROM state WHERE key='ready'").fetchone() != ("yes",):
            raise RuntimeError("legacy submission audit index incomplete; background rebuild required")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(members)")}
        query, parameters = "SELECT archive, member, jsonl FROM members WHERE 1=1", []
        if batch_id is not None:
            query += " AND batch_id=?"
            parameters.append(str(batch_id))
        matches = [(archive, member) for archive, member, jsonl in connection.execute(query, parameters)
                   if jsonl_name is None or (jsonl is not None and
                      (jsonl == str(jsonl_name) or Path(jsonl).name == str(jsonl_name)))]
        if "content" in columns:
            return [json.loads(connection.execute("SELECT content FROM members WHERE archive=? AND member=?", key)
                               .fetchone()[0]) for key in matches]
    wanted = {}
    for archive_name, member_name in matches:
        wanted.setdefault(archive_name, set()).add(member_name)
    records = []
    for archive_name, names in wanted.items():
        with tarfile.open(directory / archive_name, "r|gz") as archive:
            for member in iter_unique_tar_members(archive, directory / archive_name,
                                                   allow_directories=True, allow_symlinks=False):
                if member.name in names:
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise ValueError(f"unreadable submission archive member: {archive_name}: {member.name}")
                    records.append(json.load(stream))
                    names.remove(member.name)
            if names:
                raise ValueError(f"indexed submission archive members missing: {archive_name}: {sorted(names)}")
    return records
