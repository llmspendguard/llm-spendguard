"""Background-owned compressed snapshot archive and immutable indexed reads."""

from contextlib import contextmanager
import fcntl
from pathlib import Path
import sqlite3

SNAPSHOT_STORE_SUFFIX = ".store.sqlite3"
SNAPSHOT_STORE_LOCK_SUFFIX = ".lock"
SNAPSHOT_SQLITE_JOURNAL_SUFFIX = "-journal"


def snapshot_compact_store_path(event_path):
    return event_path.with_name(event_path.name + SNAPSHOT_STORE_SUFFIX)


def _snapshot_store_lock_path(store):
    return store.with_name(store.name + SNAPSHOT_STORE_LOCK_SUFFIX)


@contextmanager
def _snapshot_store_writer(store):
    """Only the background owner opens a writable/recoverable SQLite connection."""
    lock = _snapshot_store_lock_path(store)
    with lock.open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        connection = sqlite3.connect(store)
        try:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS segments (id TEXT PRIMARY KEY, data BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, transaction_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS commits (id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS staging (id TEXT PRIMARY KEY, cursor TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS folds (id TEXT PRIMARY KEY, base TEXT NOT NULL, position INTEGER NOT NULL, state TEXT NOT NULL);
            """)
            yield connection
            connection.commit()
        finally:
            connection.close()


def store_snapshot_event_segment(store, transaction, compressed):
    with _snapshot_store_writer(store) as connection:
        connection.execute("INSERT OR IGNORE INTO segments VALUES (?, ?)", (transaction, compressed))


def stage_snapshot_event_identity(store, event_id, transaction):
    with _snapshot_store_writer(store) as connection:
        connection.execute("INSERT OR REPLACE INTO events VALUES (?, ?)", (event_id, transaction))
        connection.execute("INSERT OR REPLACE INTO staging VALUES (?, ?)", (transaction, event_id))


def snapshot_event_staging_cursor(store, transaction):
    with _snapshot_store_writer(store) as connection:
        row = connection.execute("SELECT cursor FROM staging WHERE id = ?", (transaction,)).fetchone()
        return row[0] if row else None


def commit_snapshot_event_transaction(store, transaction):
    with _snapshot_store_writer(store) as connection:
        connection.execute("INSERT OR IGNORE INTO commits VALUES (?)", (transaction,))
        connection.execute("DELETE FROM staging WHERE id = ?", (transaction,))
        connection.execute("DELETE FROM folds WHERE id = ?", (transaction,))



def load_snapshot_event_fold(store, transaction, base):
    with _snapshot_store_writer(store) as connection:
        row = connection.execute("SELECT base, position, state FROM folds WHERE id = ?", (transaction,)).fetchone()
        if row and row[0] == base:
            return row[1], row[2]
        if row:
            connection.execute("DELETE FROM events WHERE transaction_id = ?", (transaction,))
            connection.execute("DELETE FROM folds WHERE id = ?", (transaction,))
        return 0, None


def save_snapshot_event_fold(store, transaction, base, position, state, identities):
    with _snapshot_store_writer(store) as connection:
        connection.executemany("INSERT OR REPLACE INTO events VALUES (?, ?)",
                               ((event_id, transaction) for event_id in identities))
        connection.execute("INSERT OR REPLACE INTO folds VALUES (?, ?, ?, ?)",
                           (transaction, base, position, state))

def is_snapshot_event_committed(store, event_id, checkpoint_transaction):
    lock = _snapshot_store_lock_path(store)
    try:
        guard = lock.open("r")
    except FileNotFoundError:
        return False
    with guard:
        fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if not store.exists():
            return False
        if Path(str(store) + SNAPSHOT_SQLITE_JOURNAL_SUFFIX).exists():
            raise OSError("snapshot event index needs background recovery")
        try:
            connection = sqlite3.connect(store.as_uri() + "?immutable=1", uri=True)
        except sqlite3.Error as error:
            raise OSError("snapshot event index needs background recovery") from error
        try:
            row = connection.execute("SELECT transaction_id FROM events WHERE id = ?", (event_id,)).fetchone()
            if row is None:
                return False
            transaction = row[0]
            return transaction == checkpoint_transaction or connection.execute(
                "SELECT 1 FROM commits WHERE id = ?", (transaction,)
            ).fetchone() is not None
        except sqlite3.Error as error:
            raise OSError("snapshot event index needs background recovery") from error
        finally:
            connection.close()
