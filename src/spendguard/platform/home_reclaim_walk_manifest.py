"""Durable, whole-directory discovery for a single reclaim candidate.

The caller must hold the reclaim run lock while using a manifest.  Discovery
does not grant deletion authority; consumers must still verify every entry.
"""
import os
from pathlib import Path
import sqlite3
import stat
import uuid

from spendguard.platform.home_reclaim_tree_traversal import reclaim_walk_entries
from spendguard.platform.platform_accessors import sqlite_file_identity_or_oserror, sqlite_file_times


RECLAIM_WALK_MANIFEST_PREFIX = ".reclaim-walk-"
RECLAIM_WALK_MANIFEST_SUFFIX = ".sqlite3"
RECLAIM_WALK_ROLLBACK_SUFFIX = "-journal"
RECLAIM_WALK_FILE_TYPE_MASK = 0o170000


def sweep_orphan_reclaim_walk_manifests(home, journal, check_deadline):
    """Re-list on each tick; each manifest decision is safe to repeat."""
    check_deadline()
    with os.scandir(home) as listing:
        names = [entry.name for entry in listing if entry.name.startswith(RECLAIM_WALK_MANIFEST_PREFIX)]
    referenced = {entry.get("walk_cycle") for entry in journal.entries}
    for filename in names:
        check_deadline()
        name = filename.removesuffix(RECLAIM_WALK_ROLLBACK_SUFFIX)
        if not name.endswith(RECLAIM_WALK_MANIFEST_SUFFIX):
            continue
        cycle = name[len(RECLAIM_WALK_MANIFEST_PREFIX):-len(RECLAIM_WALK_MANIFEST_SUFFIX)]
        try:
            if uuid.UUID(hex=cycle).hex != cycle or cycle in referenced:
                continue
        except ValueError:
            continue
        path = Path(home) / filename
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                continue
        except FileNotFoundError:
            continue
        try:
            manifest = ReclaimWalkManifest.resume(home, cycle)
            try:
                info = manifest.root.lstat()
                identity = manifest.connection.execute(
                    "SELECT device, inode FROM entries WHERE path = ?", (".",)).fetchone()
                if stat.S_ISDIR(info.st_mode) and identity == (sqlite_file_identity_or_oserror(info.st_dev),
                                                               sqlite_file_identity_or_oserror(info.st_ino)):
                    continue
            finally:
                manifest.close_reclaim_walk_manifest()
        except FileNotFoundError:
            pass
        except ValueError:
            if filename == name or (Path(home) / name).exists():
                raise
        path.unlink(missing_ok=True)


class ReclaimWalkManifest:
    """Persist a queue and immutable discovery metadata one directory at a time."""

    def __init__(self, connection, cycle_id, root):
        self.connection = connection
        self.cycle_id = cycle_id
        self.root = root

    @classmethod
    def start(cls, home, root):
        cycle_id = uuid.uuid4().hex
        root = Path(os.path.abspath(root))
        if not root.is_relative_to(Path(os.path.abspath(home))):
            raise ValueError("reclaim walk root is outside home")
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("reclaim walk root is not a directory")
        path = Path(home) / (RECLAIM_WALK_MANIFEST_PREFIX + cycle_id + RECLAIM_WALK_MANIFEST_SUFFIX)
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        connection = sqlite3.connect(path)
        try:
            with connection:
                connection.execute("CREATE TABLE cycle (root TEXT NOT NULL)")
                connection.execute("CREATE TABLE entries (path TEXT PRIMARY KEY, device INTEGER NOT NULL, "
                                   "inode INTEGER NOT NULL, mode INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, "
                                   "size INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, blocks INTEGER NOT NULL, "
                                   "links INTEGER NOT NULL, parent TEXT NOT NULL, unlinking INTEGER NOT NULL)")
                connection.execute("CREATE INDEX entries_parent ON entries (parent, path)")
                connection.execute("CREATE TABLE queue (position INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)")
                connection.execute("INSERT INTO cycle VALUES (?)", (str(root),))
                connection.execute("INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                   cls._manifest_entry(".", info, root))
                connection.execute("INSERT INTO queue (path) VALUES (?)", (".",))
        except BaseException:
            connection.close()
            path.unlink()
            raise
        return cls(connection, cycle_id, root)

    @classmethod
    def resume(cls, home, cycle_id, root=None):
        if uuid.UUID(hex=cycle_id).hex != cycle_id:
            raise ValueError("invalid reclaim walk cycle")
        path = Path(home) / (RECLAIM_WALK_MANIFEST_PREFIX + cycle_id + RECLAIM_WALK_MANIFEST_SUFFIX)
        if path.is_symlink() or not path.is_file():
            raise ValueError("reclaim walk manifest unavailable")
        connection = sqlite3.connect(path)
        try:
            stored_root = Path(connection.execute("SELECT root FROM cycle").fetchone()[0])
            if not stored_root.is_absolute() or not stored_root.is_relative_to(Path(os.path.abspath(home))):
                raise ValueError("invalid reclaim walk root")
            if root is not None:
                cls._require_manifest_removal_columns(connection)
                root = Path(os.path.abspath(root))
                if not root.is_relative_to(Path(os.path.abspath(home))):
                    raise ValueError("reclaim walk root is outside home")
                info = root.lstat()
                expected = connection.execute("SELECT device, inode FROM entries WHERE path = ?", (".",)).fetchone()
                if not stat.S_ISDIR(info.st_mode) or expected != (sqlite_file_identity_or_oserror(info.st_dev),
                                                                  sqlite_file_identity_or_oserror(info.st_ino)):
                    raise ValueError("reclaim walk root identity changed")
                with connection:
                    connection.execute("UPDATE cycle SET root = ?", (str(root),))
            else:
                root = stored_root
        except BaseException:
            connection.close()
            raise
        return cls(connection, cycle_id, root)

    @staticmethod
    def _manifest_entry(path, info, root):
        times = sqlite_file_times(info)
        if times is None:
            raise OSError(f"reclaim walk file times outside SQLite range: {root / path}")
        parent = "" if path == "." else str(Path(path).parent)
        return (path, sqlite_file_identity_or_oserror(info.st_dev), sqlite_file_identity_or_oserror(info.st_ino),
                info.st_mode, times[0], info.st_size,
                times[1], info.st_blocks, info.st_nlink, parent, 0)

    @staticmethod
    def _require_manifest_removal_columns(connection):
        columns = {row[1] for row in connection.execute("PRAGMA table_info(entries)")}
        if not {"parent", "unlinking"}.issubset(columns):
            raise ValueError("legacy reclaim walk manifest cannot authorize resumable removal")

    def _open_manifest_directory(self, relative):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptor = os.open(self.root, flags)
        current = Path(".")
        try:
            for part in (None, *(Path(relative).parts if relative != "." else ())):
                if part is not None:
                    child = os.open(part, flags, dir_fd=descriptor)
                    os.close(descriptor)
                    descriptor = child
                    current /= part
                info = os.fstat(descriptor)
                expected = self.connection.execute("SELECT device, inode FROM entries WHERE path = ?",
                                                   (str(current),)).fetchone()
                if expected != (sqlite_file_identity_or_oserror(info.st_dev), sqlite_file_identity_or_oserror(info.st_ino)):
                    raise OSError("reclaim walk directory identity changed")
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise

    def list_next_directory(self):
        self._require_manifest_removal_columns(self.connection)
        queued = self.connection.execute("SELECT position, path FROM queue ORDER BY position LIMIT 1").fetchone()
        if queued is None:
            return False
        position, relative = queued
        descriptor = self._open_manifest_directory(relative)
        try:
            with reclaim_walk_entries(descriptor, directory_handle=True, with_metadata=True) as listing:
                discovered = [(str(Path(relative) / entry.name), entry.stat(follow_symlinks=False))
                              for entry in listing]
        finally:
            os.close(descriptor)
        root_device = self.connection.execute("SELECT device FROM entries WHERE path = ?", (".",)).fetchone()[0]
        if any(sqlite_file_identity_or_oserror(info.st_dev) != root_device for _, info in discovered):
            raise OSError("contains another filesystem")
        with self.connection:
            self.connection.executemany("INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                        (self._manifest_entry(path, info, self.root) for path, info in discovered))
            self.connection.executemany("INSERT INTO queue (path) VALUES (?)",
                                        ((path,) for path, info in discovered if stat.S_ISDIR(info.st_mode)))
            self.connection.execute("DELETE FROM queue WHERE position = ?", (position,))
        return True

    def progress(self):
        queued = self.connection.execute("SELECT COUNT(*) FROM queue").fetchone()[0]
        directories = self.connection.execute("SELECT COUNT(*) FROM entries WHERE (mode & ?) = ?",
                                              (RECLAIM_WALK_FILE_TYPE_MASK, stat.S_IFDIR)).fetchone()[0]
        return directories - queued, queued, queued == 0

    def discovery_complete(self):
        """Check completion without recounting all discovered directories."""
        return self.connection.execute("SELECT 1 FROM queue LIMIT 1").fetchone() is None

    def entries(self):
        if not self.discovery_complete():
            raise RuntimeError("reclaim walk manifest is incomplete")
        return self.connection.execute("SELECT * FROM entries ORDER BY path").fetchall()

    def reclaim_evidence_rows(self, after, limit):
        """Read a bounded page in stable path order after the persisted cursor."""
        if not self.discovery_complete():
            raise RuntimeError("reclaim walk manifest is incomplete")
        return self.connection.execute(
            "SELECT * FROM entries WHERE path > ? ORDER BY path LIMIT ?", (after, limit)
        ).fetchall()

    @classmethod
    def find_for_root(cls, home, root):
        """Find the unique manifest naming a root; ambiguity fails closed."""
        root = Path(os.path.abspath(root))
        found = []
        for path in Path(home).glob(RECLAIM_WALK_MANIFEST_PREFIX + "*" + RECLAIM_WALK_MANIFEST_SUFFIX):
            cycle = path.name[len(RECLAIM_WALK_MANIFEST_PREFIX):-len(RECLAIM_WALK_MANIFEST_SUFFIX)]
            manifest = cls.resume(home, cycle)
            try:
                if manifest.root == root:
                    found.append(cycle)
            finally:
                manifest.close_reclaim_walk_manifest()
        if len(found) > 1:
            raise ValueError("multiple reclaim walk manifests for root")
        return found[0] if found else None

    def remaining_identities(self):
        """Return every remaining device and inode, including in-flight unlinks."""
        return {(sqlite_file_identity_or_oserror(device), sqlite_file_identity_or_oserror(inode))
                for device, inode in self.connection.execute("SELECT device, inode FROM entries")}

    def deletion_units(self, before=None):
        """Return one complete directory's entries, deepest lexical parent first."""
        self._require_manifest_removal_columns(self.connection)
        if not self.discovery_complete():
            raise RuntimeError("reclaim walk manifest is incomplete")
        query = "SELECT parent FROM entries"
        args = ()
        if before is not None:
            query += " WHERE parent < ?"
            args = (before,)
        parent = self.connection.execute(query + " ORDER BY parent DESC LIMIT 1", args).fetchone()
        if parent is None:
            return []
        return self.connection.execute("SELECT * FROM entries WHERE parent = ? ORDER BY path DESC", parent).fetchall()

    def mark_unlinking(self, paths):
        """Persist unlink intent before removing any manifest entries."""
        self._require_manifest_removal_columns(self.connection)
        with self.connection:
            self.connection.executemany("UPDATE entries SET unlinking = 1 WHERE path = ?", ((path,) for path in paths))

    def drop_rows(self, paths):
        """Forget entries whose removal has been verified."""
        self._require_manifest_removal_columns(self.connection)
        with self.connection:
            self.connection.executemany("DELETE FROM entries WHERE path = ?", ((path,) for path in paths))

    def prepare_removal_accounting(self):
        """Create bounded metadata for crash-safe per-entry allocation credit."""
        with self.connection:
            self.connection.execute("CREATE TABLE IF NOT EXISTS removal_intents ("
                                    "path TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, "
                                    "mode INTEGER NOT NULL, links INTEGER NOT NULL, blocks INTEGER NOT NULL, "
                                    "credit INTEGER NOT NULL)")
            self.connection.execute("CREATE TABLE IF NOT EXISTS removal_totals ("
                                    "singleton INTEGER PRIMARY KEY, credited INTEGER NOT NULL)")
            self.connection.execute("INSERT OR IGNORE INTO removal_totals VALUES (1, 0)")

    def record_removal_intents(self, intents):
        """Persist identity, link and allocation evidence before unlinking."""
        with self.connection:
            self.connection.executemany("INSERT OR REPLACE INTO removal_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                                        ((path, sqlite_file_identity_or_oserror(info.st_dev), sqlite_file_identity_or_oserror(info.st_ino),
                                          info.st_mode,
                                          info.st_nlink, info.st_blocks, credit)
                                         for path, info, credit in intents))
            self.connection.executemany("UPDATE entries SET unlinking = 1 WHERE path = ?",
                                        ((path,) for path, _, _ in intents))

    def commit_removal_rows(self, paths):
        """Credit and drop verified unlinks together, with replay-safe accounting."""
        with self.connection:
            for path in paths:
                entry = self.connection.execute("SELECT 1 FROM entries WHERE path = ?", (path,)).fetchone()
                if entry is None:
                    continue
                intent = self.connection.execute("SELECT credit FROM removal_intents WHERE path = ?", (path,)).fetchone()
                if intent is None:
                    raise ValueError("reclaim unlink allocation evidence unavailable")
                self.connection.execute("UPDATE removal_totals SET credited = credited + ? WHERE singleton = 1", intent)
                self.connection.execute("DELETE FROM entries WHERE path = ?", (path,))
                self.connection.execute("DELETE FROM removal_intents WHERE path = ?", (path,))

    def removal_credited_bytes(self):
        return self.connection.execute("SELECT credited FROM removal_totals WHERE singleton = 1").fetchone()[0]

    def discard(self):
        """Close and remove the manifest and any rollback journal."""
        database = Path(self.connection.execute("PRAGMA database_list").fetchone()[2])
        self.close_reclaim_walk_manifest()
        database.unlink(missing_ok=True)
        Path(str(database) + RECLAIM_WALK_ROLLBACK_SUFFIX).unlink(missing_ok=True)

    def close_reclaim_walk_manifest(self):
        self.connection.close()
