"""Index read-only legacy submission archives and reconcile the old catalog."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tarfile

from spendguard.store.configuration import iter_unique_tar_members
from spendguard.platform.submission_audit_record_encoding import GATE_AUDIT_MIGRATION_BATCH

LEGACY_SUBMISSION_ARCHIVE_GLOB = "batch-gate-audits-*.tar.gz"
LEGACY_SUBMISSION_INDEX = "legacy-submission-audits.sqlite3"
LEGACY_SUBMISSION_SUFFIX = ".gate.json"


def _legacy_submission_connection(directory):
    connection = sqlite3.connect(directory / LEGACY_SUBMISSION_INDEX)
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS archives (name TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER);
        CREATE TABLE IF NOT EXISTS members (archive TEXT, member TEXT, audit_basename TEXT, jsonl TEXT, basename TEXT,
            batch_id TEXT, content BLOB, PRIMARY KEY (archive, member));
        CREATE INDEX IF NOT EXISTS legacy_submission_member_name ON members(audit_basename);
        CREATE INDEX IF NOT EXISTS legacy_submission_jsonl ON members(jsonl, basename);
        CREATE INDEX IF NOT EXISTS legacy_submission_batch ON members(batch_id);
        CREATE TABLE IF NOT EXISTS gaps (name TEXT PRIMARY KEY, reason TEXT);
        CREATE TABLE IF NOT EXISTS resolutions (name TEXT PRIMARY KEY, archive TEXT, member TEXT, state TEXT);
        CREATE TABLE IF NOT EXISTS catalog_entries (name TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
    """)
    return connection


def _legacy_submission_index_archive(connection, archive_path):
    """Ingest a single archive in one pass; commit only when fully read."""
    stat = archive_path.stat()
    with connection:
        connection.execute("DELETE FROM gaps WHERE name LIKE ?", (archive_path.name + ":%",))
        connection.execute("DELETE FROM members WHERE archive=?", (archive_path.name,))
        with tarfile.open(archive_path, "r|gz") as archive:
            for member in iter_unique_tar_members(archive, archive_path, allow_directories=True, allow_symlinks=False):
                if member.isdir():
                    continue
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
                connection.execute("INSERT INTO members VALUES (?, ?, ?, ?, ?, ?, ?)",
                                   (archive_path.name, member.name, Path(member.name).name, jsonl,
                                    Path(jsonl).name if jsonl else None, batch, content))
        if archive_path.stat().st_size != stat.st_size or archive_path.stat().st_mtime_ns != stat.st_mtime_ns:
            raise OSError(f"submission archive changed while indexing: {archive_path}")
        connection.execute("INSERT OR REPLACE INTO archives VALUES (?, ?, ?)",
                           (archive_path.name, stat.st_size, stat.st_mtime_ns))
        connection.execute("DELETE FROM state WHERE key='catalog'")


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
    with connection:
        for (name,) in names:
            if Path(name).name != name or not name.endswith(LEGACY_SUBMISSION_SUFFIX):
                raise ValueError(f"invalid legacy submission catalog entry: {name}")
            if (directory / name).is_file():
                connection.execute("INSERT INTO resolutions VALUES (?, NULL, NULL, ?)", (name, "loose"))
                connection.execute("DELETE FROM gaps WHERE name=?", (name,))
                continue
            matches = connection.execute("SELECT archive, member FROM members WHERE audit_basename=?", (name,)).fetchall()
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
    with _legacy_submission_connection(directory) as connection:
        known = {row[0] for row in connection.execute("SELECT name FROM archives")}
        missing = known - {path.name for path in archives}
        if missing:
            raise FileNotFoundError(f"indexed submission archives missing: {sorted(missing)}")
        for archive_path in archives:
            stat = archive_path.stat()
            previous = connection.execute("SELECT size, mtime_ns FROM archives WHERE name=?",
                                          (archive_path.name,)).fetchone()
            if previous != (stat.st_size, stat.st_mtime_ns):
                with connection:
                    connection.execute("DELETE FROM state WHERE key='ready'")
                _legacy_submission_index_archive(connection, archive_path)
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
    """Read cached archive records without walking or decompressing the archive."""
    index = directory / LEGACY_SUBMISSION_INDEX
    if not index.exists():
        if (directory.parent / (directory.name + ".index.json")).exists():
            raise RuntimeError("legacy submission audit index incomplete; background rebuild required")
        return []
    with sqlite3.connect(f"file:{index}?mode=ro", uri=True) as connection:
        if connection.execute("SELECT value FROM state WHERE key='ready'").fetchone() != ("yes",):
            raise RuntimeError("legacy submission audit index incomplete; background rebuild required")
        query, parameters = "SELECT content FROM members WHERE 1=1", []
        if batch_id is not None:
            query += " AND batch_id=?"
            parameters.append(str(batch_id))
        if jsonl_name is not None:
            query += " AND (jsonl=? OR basename=?)"
            parameters.extend((str(jsonl_name), str(jsonl_name)))
        return [json.loads(row[0]) for row in connection.execute(query, parameters)]
