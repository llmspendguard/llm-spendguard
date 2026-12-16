"""Lossless, backwards-compatible compression for locally retained text."""
import base64
import contextlib
import contextvars
import json
import os
import sqlite3
import traceback
import zlib


COMPRESSED_TEXT_PREFIX = "spendguard:zlib:v1:"
COMPRESSION_LEVEL = 9
COMPRESSED_TEXT_COLUMNS = {
    # Historical backfills may have compressed these fields; current rows are references.
    "call_content": ("prompt_json", "system_json", "response_json"),
    "call_io": ("prompt", "output", "context", "system", "req_schema"),
    "seg_attribution": ("prompt",),
}
COMPRESSED_READ_AUDIT_PATH_ENV = "SPENDGUARD_COMPRESSED_READ_AUDIT_PATH"
COMPRESSED_READ_VIOLATIONS = []
_COMPRESSED_READ_SCOPE = contextvars.ContextVar("compressed_text_read_scope", default=False)


@contextlib.contextmanager
def compressed_text_read_scope():
    """Mark the execution of an accessor's whole-column read."""
    token = _COMPRESSED_READ_SCOPE.set(True)
    try:
        yield
    finally:
        _COMPRESSED_READ_SCOPE.reset(token)


def record_compressed_read_violation(connection, violation):
    connection._compressed_read_violations.append(violation)
    COMPRESSED_READ_VIOLATIONS.append(violation)
    audit_path = os.environ.get(COMPRESSED_READ_AUDIT_PATH_ENV)
    if audit_path:
        with open(audit_path, "a", encoding="utf-8") as audit:
            audit.write(json.dumps({"read": violation, "stack": traceback.format_stack()}) + "\n")


def trace_compressed_statement_execution(connection_ref, delegate, expanded_sql):
    """Check execution and expire prepared statements so SQLite reauthorizes reuse."""
    connection = connection_ref()
    if connection._compressed_guard_reauthorize:
        connection._compressed_guard_reauthorize = False
        parser = getattr(connection, "_ledger_statement_parser_facts", None)
        authorizer = getattr(connection, "_compressed_guard_authorizer_override", None)
        if authorizer is None:
            authorizer = parser.authorizer_router if parser is not None else connection._compressed_guard_authorizer
        # Expire cached statements containing compressed reads. Their next
        # execution, including native shortcuts, must pass the authorizer.
        sqlite3.Connection.set_authorizer(connection, authorizer)
    if delegate is not None:
        delegate(expanded_sql)


def authorize_compressed_text_read(connection_ref, delegate, action, table, column, database, source):
    """Record and deny unscoped compressed reads before SQLite executes them."""
    connection = connection_ref()
    if action == sqlite3.SQLITE_READ and column in COMPRESSED_TEXT_COLUMNS.get(table, ()):
        read = (table, column, database, source)
        if not _COMPRESSED_READ_SCOPE.get() or source is not None:
            record_compressed_read_violation(connection, read)
            return sqlite3.SQLITE_DENY
        connection._compressed_guard_reauthorize = True
    if delegate is not None:
        return delegate(action, table, column, database, source)
    return sqlite3.SQLITE_OK


def compress_retained_text(value):
    """Return a TEXT-safe compressed representation without dropping any input."""
    if value is None or not isinstance(value, str) or not value or value.startswith(COMPRESSED_TEXT_PREFIX):
        return value
    payload = zlib.compress(value.encode("utf-8"), COMPRESSION_LEVEL)
    compressed = COMPRESSED_TEXT_PREFIX + base64.b64encode(payload).decode("ascii")
    return compressed if len(compressed.encode("utf-8")) < len(value.encode("utf-8")) else value


def decompress_retained_text(value):
    """Decode compressed TEXT and pass legacy plaintext through unchanged."""
    if not isinstance(value, str) or not value.startswith(COMPRESSED_TEXT_PREFIX):
        return value
    payload = base64.b64decode(value[len(COMPRESSED_TEXT_PREFIX):], validate=True)
    return zlib.decompress(payload).decode("utf-8")


def ledger_text_factory(raw_value):
    """SQLite text factory providing transparent compressed and legacy reads."""
    return decompress_retained_text(raw_value.decode("utf-8"))


def read_compressed_calibrate(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute('SELECT provider, system, prompt, in_tok, req_schema, req_schema_empty FROM call_io WHERE COALESCE(truncated,0)=0 AND in_tok>0 AND (req_schema_empty=1 OR req_schema_empty IS NULL)', parameters)


def read_compressed_recover_sample(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute('SELECT prompt FROM call_io WHERE intent IS ? AND prompt_item_id=?', parameters)


def read_compressed_token_ratio(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute('SELECT prompt, output, out_tok FROM call_io WHERE intent IS ? AND model=? LIMIT ?', parameters)


def read_compressed_base_model(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute('SELECT model, prompt, output FROM call_io WHERE intent IS ? OR intent IS ?', parameters)


def read_compressed_samples(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute('SELECT prompt, output, model FROM call_io WHERE (intent IS ? OR intent IS ?) AND model=?', parameters)


def read_compressed_intent_prefixes(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute("SELECT prompt FROM call_io WHERE (intent IS ? OR intent IS ?) AND COALESCE(provider,'')=? AND model=?", parameters)


def read_compressed_system_and_users_from_intent(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute('SELECT prompt FROM call_io WHERE intent IS ? OR intent IS ?', parameters)


def read_compressed_sample_prompts(connection, parameters, include_shape):
    """Execute this fixed whole-column compressed read."""
    replay_columns = "prompt, system, req_schema, req_max_tokens, effort" if include_shape else "prompt"
    with compressed_text_read_scope():
        return connection.execute('SELECT ' + replay_columns + ' FROM call_io WHERE intent IS ? AND COALESCE(truncated,0) = 0 AND shape_complete = 1', parameters)


def read_compressed_usage_bank_samples(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute('SELECT intent,provider,model,batch,prompt,output,in_tok,out_tok,system,req_schema,effort  ,req_max_tokens FROM call_io WHERE COALESCE(truncated,0)=0 AND shape_complete=1', parameters)


def read_compressed_defaults(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute('SELECT output FROM call_io WHERE intent IS ? OR intent IS ?', parameters)


def read_compressed_seg_record(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute('SELECT seg_id,sid,cwd,prompt,project,org,team,confidence,source,model,ts,determination FROM seg_attribution WHERE seg_id=?', parameters)


def read_compressed_backfill_call_io_metadata_batch(connection, parameters, rowid_filter):
    """Execute this fixed whole-column compressed read."""
    if rowid_filter not in ("", "WHERE rowid>? "):
        raise ValueError("Invalid rowid predicate")
    with compressed_text_read_scope():
        return connection.execute(f'SELECT rowid,prompt,output,system,req_schema,legacy_flags_pending FROM call_io {rowid_filter}ORDER BY rowid LIMIT ?', parameters)


def read_compressed_backfill_table_batch(connection, parameters, rowid_filter, table_name, content_columns):
    """Execute this fixed whole-column compressed read."""
    if rowid_filter not in ("", "WHERE rowid>? "):
        raise ValueError("Invalid rowid predicate")
    if (table_name not in ("call_io", "seg_attribution") or not content_columns
            or any(column not in COMPRESSED_TEXT_COLUMNS[table_name] for column in content_columns)):
        raise ValueError("Invalid compression backfill target")
    with compressed_text_read_scope():
        return connection.execute(f"SELECT rowid,{','.join(content_columns)} FROM {table_name} {rowid_filter}ORDER BY rowid LIMIT ?", parameters)


def read_compressed_record_io_sample(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute('SELECT prompt,output,truncated,system,req_schema FROM call_io WHERE batch=? AND custom_id=?', parameters)


def read_decoded_call_io_by_key(connection, key, value):
    """Read one call's content and request metadata by a declared lookup key."""
    if key not in ("batch", "custom_id", "intent"):
        raise ValueError("Invalid call IO lookup key")
    with compressed_text_read_scope():
        row = connection.execute(
            f"SELECT prompt,output,system,req_schema,truncated,req_max_tokens,shape_complete,effort,source FROM call_io WHERE {key}=?",
            (value,),
        ).fetchone()
    return tuple(map(decompress_retained_text, row[:4])) + row[4:] if row else None


def read_compressed_unjudged(connection, limit):
    """Execute this fixed whole-column compressed read."""
    limit = int(limit) if limit is not None else None
    parameters = (limit,) if limit is not None else ()
    with compressed_text_read_scope():
        return connection.execute('SELECT id, intent, model, prompt, output FROM call_io WHERE quality IS NULL' + (" LIMIT ?" if limit is not None else ""), parameters)


def read_compressed_linked_sample(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute("SELECT intent, model, conv_id, prompt, output, context FROM call_io WHERE conv_id<>'' ORDER BY ts DESC LIMIT ?", parameters)


def read_compressed_retained_call_content(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute('SELECT prompt_json,system_json,response_json FROM call_content WHERE call_id=? ORDER BY ts DESC LIMIT 1', parameters)


def read_compressed_purge_expired_content_rows(connection, rowids):
    """Execute this fixed whole-column compressed read."""
    placeholders = ",".join("?" for _ in rowids)
    with compressed_text_read_scope():
        return connection.execute(f'SELECT rowid,prompt_json,system_json,response_json FROM call_content WHERE rowid IN ({placeholders})', rowids)


def read_compressed_content_migration_after_rowid(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute('SELECT rowid,prompt_json,system_json,response_json FROM call_content WHERE rowid>? ORDER BY rowid LIMIT ?', parameters)


def read_compressed_content_migration_pending_row(connection, parameters):
    """Execute this fixed whole-column compressed read."""
    with compressed_text_read_scope():
        return connection.execute('SELECT rowid,prompt_json,system_json,response_json FROM call_content WHERE rowid=?', parameters)
