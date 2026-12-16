"""Persist, index, and list true-down restore points."""

from contextlib import contextmanager


def persist_true_down_point(payload, path=None):
    """Durably publish a compressed point before the transaction can commit."""
    import base64
    import gzip
    import json
    import os
    import tempfile
    import uuid
    from datetime import datetime, timezone
    from ...store.configuration import active_spendguard_home, sync_published_directory

    def encode_bytes(value):
        if isinstance(value, bytes):
            return {"sqlite_blob_base64": base64.b64encode(value).decode("ascii")}
        raise TypeError(f"unsupported SQLite value: {type(value).__name__}")

    directory = active_spendguard_home() / "true-down-restore-points"
    try:
        directory.mkdir(parents=True)
        new_directory = True
    except FileExistsError:
        new_directory = False
    target = path or directory / (uuid.uuid4().hex + ".json.gz")
    payload.setdefault("created", datetime.now(timezone.utc).isoformat())
    descriptor, temporary = tempfile.mkstemp(prefix=".restore-", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb") as compressed:
                compressed.write(json.dumps(payload, default=encode_bytes).encode("utf-8"))
            raw.flush()
            os.fsync(raw.fileno())
        with _true_down_index_lock(directory):
            was_complete = _index_true_down_point(directory, target, payload, new_directory)
            os.replace(temporary, target)
            sync_published_directory(directory)
            if was_complete:
                with _open_true_down_index(directory) as index:
                    index.execute("UPDATE state SET complete=1")
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target


@contextmanager
def _true_down_index_lock(directory):
    """Serialize point publication and index reconstruction across processes."""
    import fcntl
    with (directory / "restore-points.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _open_true_down_index(directory, complete=False):
    import sqlite3
    index = sqlite3.connect(directory / "restore-points.sqlite3")
    try:
        index.execute("CREATE TABLE IF NOT EXISTS points (path TEXT PRIMARY KEY, created TEXT, since TEXT, providers TEXT)")
        index.execute("CREATE TABLE IF NOT EXISTS state (complete INTEGER NOT NULL)")
        index.execute("INSERT INTO state SELECT ? WHERE NOT EXISTS (SELECT 1 FROM state)", (int(complete),))
        index.execute("CREATE TABLE IF NOT EXISTS progress (cursor TEXT NOT NULL)")
        index.execute("INSERT INTO progress SELECT '' WHERE NOT EXISTS (SELECT 1 FROM progress)")
        index.commit()
        return index
    except BaseException:
        index.close()
        raise


def _index_true_down_point(directory, target, payload, new_directory=False):
    """Record metadata before publication, while the publication lock is held."""
    import json
    with _open_true_down_index(directory, new_directory) as index:
        complete = index.execute("SELECT complete FROM state").fetchone()[0]
        index.execute("UPDATE state SET complete=0")
        index.execute("INSERT OR REPLACE INTO points VALUES (?, ?, ?, ?)",
                      (str(target), payload["created"], payload.get("since"), json.dumps(payload.get("providers"))))
    return complete


def _advance_true_down_index(directory, index):
    """Index at most one legacy point and persist the resumable cursor."""
    import gzip
    import json
    from datetime import datetime, timezone
    cursor = index.execute("SELECT cursor FROM progress").fetchone()[0]
    candidate = min((p for p in directory.glob("*.json.gz") if p.name > cursor),
                    key=lambda p: p.name, default=None)
    if candidate is None:
        index.execute("UPDATE state SET complete=1")
        return True
    with gzip.open(candidate, "rt", encoding="utf-8") as stream:
        payload = json.load(stream)
    created = payload.get("created") or datetime.fromtimestamp(candidate.stat().st_mtime, timezone.utc).isoformat()
    index.execute("INSERT OR REPLACE INTO points VALUES (?, ?, ?, ?)",
                  (str(candidate), created, payload.get("since"), json.dumps(payload.get("providers"))))
    index.execute("UPDATE progress SET cursor=?", (candidate.name,))
    return False


def maintain_true_down_restore_index_batch():
    """Backfill one old point per C297 maintenance pass; return named progress."""
    import logging
    import sqlite3
    from ...store.configuration import active_spendguard_home
    directory = active_spendguard_home() / "true-down-restore-points"
    if not directory.exists():
        return {"complete": True, "action": "no_restore_points"}
    with _true_down_index_lock(directory):
        try:
            index = _open_true_down_index(directory)
        except sqlite3.DatabaseError as error:
            logging.getLogger(__name__).warning("C297 true-down restore index rebuild: %s", error)
            (directory / "restore-points.sqlite3").unlink(missing_ok=True)
            index = _open_true_down_index(directory)
        with index:
            complete = index.execute("SELECT complete FROM state").fetchone()[0]
            if not complete:
                complete = _advance_true_down_index(directory, index)
        index.close()
    return {"complete": bool(complete), "action": "restore_index_backfill"}


def read_indexed_true_down_points() -> list:
    """List indexed restore points, naming pending background migration."""
    import json
    import logging
    import os
    import sqlite3
    from ...store.configuration import active_spendguard_home
    directory = active_spendguard_home() / "true-down-restore-points"
    if not directory.exists():
        return []
    index_path = directory / "restore-points.sqlite3"
    with _true_down_index_lock(directory):
        try:
            if not index_path.exists():
                raise FileNotFoundError(index_path)
            with sqlite3.connect(f"file:{index_path}?mode=ro", uri=True) as index:
                complete = index.execute("SELECT complete FROM state").fetchone()[0]
                rows = index.execute("SELECT path, created, since, providers FROM points ORDER BY created").fetchall()
        except (sqlite3.DatabaseError, FileNotFoundError, TypeError) as error:
            logging.getLogger(__name__).warning("C297 true-down restore index rebuild: %s", error)
            index_path.unlink(missing_ok=True)
            index = _open_true_down_index(directory)
            with index:
                while not _advance_true_down_index(directory, index):
                    pass
                rows = index.execute("SELECT path, created, since, providers FROM points ORDER BY created").fetchall()
            index.close()
            complete = True
    if not complete:
        raise RuntimeError("true-down restore index backfill pending C297 maintenance")
    missing = [path for path, _, _, _ in rows if not os.path.isfile(path)]
    if missing:
        raise FileNotFoundError(f"indexed true-down restore points missing: {missing}")
    return [{"path": path, "created": created, "since": since, "providers": json.loads(providers)}
            for path, created, since, providers in rows]


