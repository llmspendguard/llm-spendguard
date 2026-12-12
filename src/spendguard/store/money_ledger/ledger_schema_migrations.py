"""Writer-owned nano migration routing and transactional completion records."""
import functools
from operator import itemgetter
from .schema_indexes import _quoted_schema_identifier

NANO_SCHEMA_MIGRATION_VERSION = 1
SPEND_NANO_SCHEMA_MIGRATION = "spend_events_nano"
CALL_NANO_SCHEMA_MIGRATION = "calls_nano"
LEDGER_TIMESTAMP_UTC_MS_COLUMN = "ts_utc_ms"
LEDGER_OCCURRED_AT_UTC_MS_COLUMN = "occurred_at_utc_ms"
CALLS_TIMESTAMP_UTC_MS_INDEX = "idx_calls_ts_utc_ms"
DECISIONS_TIMESTAMP_UTC_MS_INDEX = "idx_decisions_ts_utc_ms"
CALL_IO_TIMESTAMP_UTC_MS_INDEX = "idx_call_io_ts_utc_ms"
COST_PREDICTIONS_TIMESTAMP_UTC_MS_INDEX = "idx_cost_predictions_ts_utc_ms"
SPEND_EVENTS_OCCURRED_AT_UTC_MS_INDEX = "idx_spend_events_occurred_at_utc_ms"
SQLITE_MILLISECONDS_PER_SECOND = 1000
SQLITE_FRACTION_MILLISECOND_START = 4
SQLITE_FRACTION_MILLISECOND_LENGTH = 3


def ledger_utc_millisecond_expression(source_column):
    """SQLite's millisecond-resolution UTC conversion, including pre-epoch instants."""
    column = _quoted_schema_identifier(source_column)
    return (f"CAST(strftime('%s', {column}) AS INTEGER) * {SQLITE_MILLISECONDS_PER_SECOND} + "
            f"CAST(substr(strftime('%f', {column}), {SQLITE_FRACTION_MILLISECOND_START}, "
            f"{SQLITE_FRACTION_MILLISECOND_LENGTH}) AS INTEGER)")


def ensure_ledger_utc_ms_column(connection, table, source_column, generated_column, index_name):
    """Add and index the virtual instant column, preserving the source text."""
    table_sql = _quoted_schema_identifier(table)
    column_sql = _quoted_schema_identifier(generated_column)
    index_sql = _quoted_schema_identifier(index_name)
    columns = map(itemgetter(1), connection.execute(f"PRAGMA table_xinfo({table_sql})"))
    if generated_column not in columns:
        expression = ledger_utc_millisecond_expression(source_column)
        connection.execute(f"ALTER TABLE {table_sql} ADD COLUMN {column_sql} INTEGER "
                           f"GENERATED ALWAYS AS ({expression}) VIRTUAL")
    connection.execute(f"CREATE INDEX IF NOT EXISTS {index_sql} ON {table_sql}({column_sql})")


def own_spend_ledger_schema_reads(migration):
    """Use the existing read owner while retaining home-aligned dispatch.

    Native SQLite connections already see their own writes and cannot hold extra
    attributes. Restore the previous owner on success and on failure.
    """
    @functools.wraps(migration)
    def execute_owned_nano_schema_migration(connection, *args, **kwargs):
        if not hasattr(connection, '_ledger_home_path'):
            return migration(connection, *args, **kwargs)
        prior_owner = getattr(connection, '_ledger_owned_read_deadline', False)
        try:
            connection._ledger_owned_read_deadline = True
            return migration(connection, *args, **kwargs)
        finally:
            connection._ledger_owned_read_deadline = prior_owner
    return execute_owned_nano_schema_migration


def nano_schema_migration_completed(connection, migration_name):
    # Event SCHEMA_VERSION is row metadata, not a database migration marker.
    # Separate records matter: calls-only databases have no spend table yet.
    connection.execute("CREATE TABLE IF NOT EXISTS ledger_schema_migrations ("
                       "migration TEXT PRIMARY KEY, version INTEGER NOT NULL)")
    completed = connection.execute(
        "SELECT version FROM ledger_schema_migrations WHERE migration=?", (migration_name,)).fetchone()
    return completed is not None and completed[0] >= NANO_SCHEMA_MIGRATION_VERSION


def record_nano_schema_migration_completion(connection, migration_name):
    connection.execute("INSERT OR REPLACE INTO ledger_schema_migrations(migration,version) VALUES(?,?)",
                       (migration_name, NANO_SCHEMA_MIGRATION_VERSION))
