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


RECLAIM_WALK_MANIFEST_PREFIX = ".reclaim-walk-"
RECLAIM_WALK_MANIFEST_SUFFIX = ".sqlite3"
RECLAIM_WALK_FILE_TYPE_MASK = 0o170000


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
                                   "links INTEGER NOT NULL)")
                connection.execute("CREATE TABLE queue (position INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE)")
                connection.execute("INSERT INTO cycle VALUES (?)", (str(root),))
                connection.execute("INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                   cls._manifest_entry(".", info))
                connection.execute("INSERT INTO queue (path) VALUES (?)", (".",))
        except BaseException:
            connection.close()
            path.unlink()
            raise
        return cls(connection, cycle_id, root)

    @classmethod
    def resume(cls, home, cycle_id):
        if uuid.UUID(hex=cycle_id).hex != cycle_id:
            raise ValueError("invalid reclaim walk cycle")
        path = Path(home) / (RECLAIM_WALK_MANIFEST_PREFIX + cycle_id + RECLAIM_WALK_MANIFEST_SUFFIX)
        if path.is_symlink() or not path.is_file():
            raise ValueError("reclaim walk manifest unavailable")
        connection = sqlite3.connect(path)
        try:
            root = Path(connection.execute("SELECT root FROM cycle").fetchone()[0])
            if not root.is_absolute() or not root.is_relative_to(Path(os.path.abspath(home))):
                raise ValueError("invalid reclaim walk root")
        except BaseException:
            connection.close()
            raise
        return cls(connection, cycle_id, root)

    @staticmethod
    def _manifest_entry(path, info):
        return (path, info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_size,
                info.st_ctime_ns, info.st_blocks, info.st_nlink)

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
                if expected != (info.st_dev, info.st_ino):
                    raise OSError("reclaim walk directory identity changed")
            return descriptor
        except BaseException:
            os.close(descriptor)
            raise

    def list_next_directory(self):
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
        if any(info.st_dev != root_device for _, info in discovered):
            raise OSError("contains another filesystem")
        with self.connection:
            self.connection.executemany("INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                        (self._manifest_entry(path, info) for path, info in discovered))
            self.connection.executemany("INSERT INTO queue (path) VALUES (?)",
                                        ((path,) for path, info in discovered if stat.S_ISDIR(info.st_mode)))
            self.connection.execute("DELETE FROM queue WHERE position = ?", (position,))
        return True

    def progress(self):
        queued = self.connection.execute("SELECT COUNT(*) FROM queue").fetchone()[0]
        directories = self.connection.execute("SELECT COUNT(*) FROM entries WHERE (mode & ?) = ?",
                                              (RECLAIM_WALK_FILE_TYPE_MASK, stat.S_IFDIR)).fetchone()[0]
        return directories - queued, queued, queued == 0

    def entries(self):
        if not self.progress()[2]:
            raise RuntimeError("reclaim walk manifest is incomplete")
        return self.connection.execute("SELECT * FROM entries ORDER BY path").fetchall()

    def close_reclaim_walk_manifest(self):
        self.connection.close()
