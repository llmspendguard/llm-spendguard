"""Machine-local, age-bounded retention of complete governed-call inputs and outputs.

This table is deliberately independent of ``call_io``: that table is an opt-in,
size-capped replay sample, while this store is default-on, complete, and bounded by age.
No SaaS serializer imports this module or selects this table.
"""
from spendguard.store.call_corpus.content_compression import read_compressed_retained_call_content, read_compressed_purge_expired_content_rows, read_compressed_content_migration_after_rowid, read_compressed_content_migration_pending_row
import datetime
import hashlib
import zlib
import json
import logging
import threading
import time

from ... import config
from ...ledger_fork_locks import new_fork_reset_ledger_state
from ...config_schema import SETTINGS
from ...schema_indexes import ensure_ordered_index_coverage
from .content_compression import decompress_retained_text


CONTENT_RETENTION_CONFIG_SECTION = "content_retention"
CONTENT_RETENTION_ENABLED_KEY = "enabled"
CONTENT_RETENTION_DAYS_KEY = "retention_days"
CONTENT_RETENTION_TABLE = "call_content"
CONTENT_BODY_TABLE = "call_content_body"
CONTENT_MIGRATION_TABLE = "call_content_migration"
CONTENT_MIGRATION_PENDING_TABLE = "call_content_migration_pending"
CONTENT_MIGRATION_INSERT_TRIGGER = "call_content_migration_reused_rowid"
CONTENT_BODY_REFERENCE_PREFIX = "spendguard:sha256:v1:"
CONTENT_MIGRATION_BATCH_ROWS = 250
CONTENT_BODY_COMPRESSION_LEVEL = 9
CONTENT_RETENTION_PURGE_BATCH_ROWS = 1000
CONTENT_RETENTION_PURGE_SAVEPOINT = "content_retention_purge"
CONTENT_RETENTION_PURGE_MIN_INTERVAL_SECONDS = 300

_content_retention_lock = new_fork_reset_ledger_state(globals(), "_content_retention_lock", threading.RLock)
_content_retention_last_purge_time = new_fork_reset_ledger_state(
    globals(), "_content_retention_last_purge_time", type(None))
_content_retention_logger = logging.getLogger(__name__)


def _content_retention_setting_default(key):
    """Read this feature's declared default from the config schema SSOT."""
    return next(
        setting["default"] for setting in SETTINGS
        if setting["section"] == CONTENT_RETENTION_CONFIG_SECTION and setting["key"] == key
    )


def content_retention_enabled():
    """Return the config-SSOT switch; unknown values fail closed to disabled."""
    try:
        return config.is_explicit_true(config._cfg_get(
            CONTENT_RETENTION_CONFIG_SECTION, CONTENT_RETENTION_ENABLED_KEY,
            _content_retention_setting_default(CONTENT_RETENTION_ENABLED_KEY)))
    except Exception:
        return False


def content_retention_days():
    """Return the positive age limit from the config SSOT."""
    value = int(config._cfg_get(
        CONTENT_RETENTION_CONFIG_SECTION, CONTENT_RETENTION_DAYS_KEY,
        _content_retention_setting_default(CONTENT_RETENTION_DAYS_KEY)))
    if value <= 0:
        raise ValueError("content retention days must be positive")
    return value


def _encode_complete_value(value):
    """Losslessly encode supported governed-call structures; never slice evidence."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _content_body_reference(connection, value):
    """Intern a whole JSON value and acquire one row-field reference."""
    value = decompress_retained_text(value)
    data = value.encode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    connection.execute(
        f"INSERT INTO {CONTENT_BODY_TABLE}(digest,body,refs) VALUES(?,?,1) "
        "ON CONFLICT(digest) DO UPDATE SET refs=refs+1",
        (digest, zlib.compress(data, CONTENT_BODY_COMPRESSION_LEVEL)),
    )
    return CONTENT_BODY_REFERENCE_PREFIX + digest


def _prepare_retained_content_statements(call_id, prompt, system, response, timestamp):
    """Build all retained body bytes and SQL parameters before writer admission."""
    content_id = config.uid()
    retained_at = timestamp or datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    bodies = []
    references = []
    for value in (prompt, system, response):
        data = _encode_complete_value(value).encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        bodies.append((digest, zlib.compress(data, CONTENT_BODY_COMPRESSION_LEVEL)))
        references.append(CONTENT_BODY_REFERENCE_PREFIX + digest)
    return (
        (f"INSERT INTO {CONTENT_BODY_TABLE}(digest,body,refs) VALUES(?,?,1) "
         "ON CONFLICT(digest) DO UPDATE SET refs=refs+1", tuple(bodies)),
        (f"INSERT INTO {CONTENT_RETENTION_TABLE} "
         "(id,call_id,ts,prompt_json,system_json,response_json) VALUES (?,?,?,?,?,?)",
         ((content_id, call_id, retained_at, *references),)),
    )


def _write_prepared_retained_content(prepared):
    """Apply a prepared content row on the current ledger writer transaction."""
    from spendguard.store.money_ledger import current_ledger_writer_connection
    connection = current_ledger_writer_connection()
    if connection is None:
        raise RuntimeError("retention writer connection unavailable")
    _create_content_retention_schema(connection)
    for statement, rows in prepared:
        connection.executemany(statement, rows)


def _resolve_content_body(connection, value):
    value = decompress_retained_text(value)
    if not value.startswith(CONTENT_BODY_REFERENCE_PREFIX):
        return value
    digest = value[len(CONTENT_BODY_REFERENCE_PREFIX):]
    row = connection.execute(f"SELECT body FROM {CONTENT_BODY_TABLE} WHERE digest=?", (digest,)).fetchone()
    if row is None:
        raise ValueError(f"missing retained content body {digest}")
    return zlib.decompress(row[0]).decode("utf-8")


def read_retained_call_content(connection, call_id):
    """Read the latest complete content, across legacy and interned rows."""
    row = read_compressed_retained_call_content(connection, (call_id,)).fetchone()
    return None if row is None else tuple(_resolve_content_body(connection, value) for value in row)


def _release_content_body(connection, value):
    value = decompress_retained_text(value)
    if value.startswith(CONTENT_BODY_REFERENCE_PREFIX):
        digest = value[len(CONTENT_BODY_REFERENCE_PREFIX):]
        connection.execute(f"UPDATE {CONTENT_BODY_TABLE} SET refs=refs-1 WHERE digest=?", (digest,))
        connection.execute(f"DELETE FROM {CONTENT_BODY_TABLE} WHERE digest=? AND refs=0", (digest,))


def _purge_expired_content_rows(connection, *, now=None):
    """Delete one bounded batch and its last-referenced bodies atomically."""
    current = now or datetime.datetime.now(datetime.timezone.utc)
    cutoff = current - datetime.timedelta(days=content_retention_days())
    connection.execute(f"SAVEPOINT {CONTENT_RETENTION_PURGE_SAVEPOINT}")
    try:
        rowids = [row[0] for row in connection.execute(
            f"SELECT rowid FROM {CONTENT_RETENTION_TABLE} WHERE ts < ? LIMIT ?",
            (cutoff.isoformat(timespec='seconds'), CONTENT_RETENTION_PURGE_BATCH_ROWS),
        )]
        rows = read_compressed_purge_expired_content_rows(connection, rowids).fetchall() if rowids else ()
        for row in rows:
            connection.execute(f"DELETE FROM {CONTENT_RETENTION_TABLE} WHERE rowid=?", (row[0],))
            for value in row[1:]:
                _release_content_body(connection, value)
        connection.execute(f"RELEASE SAVEPOINT {CONTENT_RETENTION_PURGE_SAVEPOINT}")
        connection.commit()
        return len(rows)
    except Exception:
        connection.execute(f"ROLLBACK TO SAVEPOINT {CONTENT_RETENTION_PURGE_SAVEPOINT}")
        connection.execute(f"RELEASE SAVEPOINT {CONTENT_RETENTION_PURGE_SAVEPOINT}")
        connection.rollback()
        raise


def _ensure_content_body_schema(connection):
    connection.execute(f"CREATE TABLE IF NOT EXISTS {CONTENT_BODY_TABLE} "
                       "(digest TEXT PRIMARY KEY, body BLOB NOT NULL, refs INTEGER NOT NULL)")


def _ensure_content_migration_schema(connection):
    """Install migration state only in the background maintenance owner."""
    connection.execute(f"CREATE TABLE IF NOT EXISTS {CONTENT_MIGRATION_TABLE} "
                       "(id INTEGER PRIMARY KEY CHECK(id=1), last_rowid INTEGER NOT NULL)")
    connection.execute(f"CREATE TABLE IF NOT EXISTS {CONTENT_MIGRATION_PENDING_TABLE} "
                       "(row_id INTEGER PRIMARY KEY)")
    connection.execute(
        f"CREATE TRIGGER IF NOT EXISTS {CONTENT_MIGRATION_INSERT_TRIGGER} "
        f"AFTER INSERT ON {CONTENT_RETENTION_TABLE} "
        f"WHEN NEW.rowid <= COALESCE((SELECT last_rowid FROM {CONTENT_MIGRATION_TABLE} WHERE id=1),0) "
        f"BEGIN INSERT OR IGNORE INTO {CONTENT_MIGRATION_PENDING_TABLE}(row_id) VALUES(NEW.rowid); END"
    )


def _take_content_migration_rows(connection, last_rowid, batch_rows):
    """Take bounded pending rowids or the next forward-only rowid range."""
    pending = connection.execute(
        f"SELECT row_id FROM {CONTENT_MIGRATION_PENDING_TABLE} ORDER BY row_id LIMIT ?", (batch_rows,),
    ).fetchall()
    if pending:
        rows = []
        for (row_id,) in pending:
            row = read_compressed_content_migration_pending_row(connection, (row_id,)).fetchone()
            if row is not None:
                rows.append(row)
            connection.execute(f"DELETE FROM {CONTENT_MIGRATION_PENDING_TABLE} WHERE row_id=?", (row_id,))
    else:
        rows = read_compressed_content_migration_after_rowid(connection, (last_rowid, batch_rows)).fetchall()
    return pending, rows


def migrate_retained_content_batch(connection, *, batch_rows=CONTENT_MIGRATION_BATCH_ROWS):
    """Convert at most batch_rows legacy rows atomically; resume from a durable cursor."""
    if batch_rows <= 0:
        raise ValueError("content migration batch_rows must be positive")
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                          (CONTENT_RETENTION_TABLE,)).fetchone() is None:
        return 0
    _ensure_content_body_schema(connection)
    _ensure_content_migration_schema(connection)
    # Acquire the writer before reading the migration cursor. A deferred read
    # snapshot cannot be upgraded after another WAL writer commits, regardless
    # of SQLite's busy timeout.
    connection.execute("BEGIN IMMEDIATE")
    try:
        cursor = connection.execute(f"SELECT last_rowid FROM {CONTENT_MIGRATION_TABLE} WHERE id=1").fetchone()
        last_rowid = cursor[0] if cursor else 0
        pending, rows = _take_content_migration_rows(connection, last_rowid, batch_rows)
        for row in rows:
            values = tuple(value if decompress_retained_text(value).startswith(CONTENT_BODY_REFERENCE_PREFIX)
                           else _content_body_reference(connection, value) for value in row[1:])
            if any(not decompress_retained_text(value).startswith(CONTENT_BODY_REFERENCE_PREFIX)
                   for value in row[1:]):
                connection.execute(
                    f"UPDATE {CONTENT_RETENTION_TABLE} SET prompt_json=?,system_json=?,response_json=? WHERE rowid=?",
                    (*values, row[0]),
                )
        if rows and not pending:
            connection.execute(f"INSERT INTO {CONTENT_MIGRATION_TABLE}(id,last_rowid) VALUES(1,?) "
                               "ON CONFLICT(id) DO UPDATE SET last_rowid=excluded.last_rowid", (rows[-1][0],))
        connection.commit()
        return len(pending) if pending else len(rows)
    except Exception:
        connection.rollback()
        raise


def _create_content_retention_schema(connection):
    """Create the retention tables on the current transaction's connection."""
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {CONTENT_RETENTION_TABLE}(
        id TEXT PRIMARY KEY,
        call_id TEXT NOT NULL,
        ts TEXT NOT NULL,
        prompt_json TEXT NOT NULL,
        system_json TEXT NOT NULL,
        response_json TEXT NOT NULL
    )""")
    _ensure_content_body_schema(connection)
    ensure_ordered_index_coverage(connection, CONTENT_RETENTION_TABLE, ("ts",))
    ensure_ordered_index_coverage(connection, CONTENT_RETENTION_TABLE, ("call_id",))


def _ensure_content_retention_schema(connection):
    """Apply the additive schema upgrade and throttle process-local TTL maintenance."""
    global _content_retention_last_purge_time
    _create_content_retention_schema(connection)
    connection.commit()
    with _content_retention_lock:
        purge_time = time.monotonic()
        if (_content_retention_last_purge_time is not None and
                purge_time - _content_retention_last_purge_time <
                CONTENT_RETENTION_PURGE_MIN_INTERVAL_SECONDS):
            return
        # Claim the interval even on failure: retries on every open cause a lock storm.
        _content_retention_last_purge_time = purge_time
        try:
            _purge_expired_content_rows(connection)
        except Exception:
            _content_retention_logger.exception(
                "local content TTL purge failed; transaction rolled back without deleting rows")


def _content_retention_db():
    """Open an independently closeable connection with the retention schema ready."""
    return config.fresh_ledger_conn(_ensure_content_retention_schema, config.db_path())


def record_governed_call_content(call_id, prompt, system, response, *, timestamp=None):
    """Persist complete call content locally. Failure is metadata-only and never escapes."""
    if not content_retention_enabled():
        return None
    content_id = config.uid()
    retained_at = timestamp or datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    from spendguard.store.money_ledger import current_ledger_writer_connection
    connection = None
    owned_connection = False
    try:
        encoded_prompt = _encode_complete_value(prompt)
        encoded_system = _encode_complete_value(system)
        encoded_response = _encode_complete_value(response)
        # Schema setup may synchronously dispatch to the writer; admit it before
        # taking the retention lock, following the global writer lock order.
        connection = current_ledger_writer_connection(config.db_path())
        owned_connection = connection is not None
        if owned_connection:
            _create_content_retention_schema(connection)
        else:
            connection = _content_retention_db()
        with _content_retention_lock:
            encoded_prompt, encoded_system, encoded_response = (
                _content_body_reference(connection, value)
                for value in (encoded_prompt, encoded_system, encoded_response)
            )
            connection.execute(
                f"INSERT INTO {CONTENT_RETENTION_TABLE} "
                "(id,call_id,ts,prompt_json,system_json,response_json) VALUES (?,?,?,?,?,?)",
                (content_id, call_id, retained_at, encoded_prompt, encoded_system, encoded_response),
            )
            if not owned_connection:
                connection.commit()
        return content_id
    except (Exception, config.LedgerConnectionLimitError) as exc:
        if connection is not None and not owned_connection:
            try:
                connection.rollback()
            except Exception:
                pass
        if owned_connection:
            raise
        _content_retention_logger.error(
            "governed-call content retention failed for call_id=%r error_type=%s",
            call_id, type(exc).__name__, exc_info=True)
        return None
    finally:
        if connection is not None and not owned_connection:
            try:
                connection.close()
            except Exception:
                pass


def enqueue_governed_call_content(call_id, prompt, system, response, *, timestamp=None):
    """Queue complete content without holding a governed-call admission slot."""
    def log_content_retention_gap(error):
        _content_retention_logger.error(
            "governed-call content retention failed for call_id=%r error_type=%s",
            call_id, type(error).__name__, exc_info=(type(error), error, error.__traceback__))

    try:
        if not content_retention_enabled():
            return
        from spendguard.store.money_ledger import enqueue_ledger_write
        prepared = _prepare_retained_content_statements(call_id, prompt, system, response, timestamp)
        enqueue_ledger_write(
            lambda: _write_prepared_retained_content(prepared),
            log_content_retention_gap)
    except (Exception, config.LedgerConnectionLimitError) as error:
        log_content_retention_gap(error)
