"""Table-scoped, name-squat-safe SQLite index migrations."""
import hashlib
import re


_SQL_IDENTIFIER_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_INDEX_NAME_DIGEST_CHARACTERS = 12
SEARCH_INDEX_INSTALL_SAVEPOINT = "install_search_index"
CALL_SEARCH_INDEX_DEFINITIONS = (
    ("idx_calls_ts", "CREATE INDEX IF NOT EXISTS idx_calls_ts ON calls(ts)"),
    ("idx_calls_ts_recent", "CREATE INDEX IF NOT EXISTS idx_calls_ts_recent ON calls(ts DESC, id ASC)"),
    ("idx_calls_model_recent", "CREATE INDEX IF NOT EXISTS idx_calls_model_recent ON calls(model, ts DESC, id ASC) WHERE model IS NOT NULL"),
    ("idx_calls_provider_recent", "CREATE INDEX IF NOT EXISTS idx_calls_provider_recent ON calls(provider, ts DESC, id ASC) WHERE provider IS NOT NULL"),
    ("idx_calls_intent", "CREATE INDEX IF NOT EXISTS idx_calls_intent ON calls(intent)"),
    ("idx_calls_intent_recent", "CREATE INDEX IF NOT EXISTS idx_calls_intent_recent ON calls(intent, ts DESC, id ASC) WHERE intent IS NOT NULL"),
    ("idx_calls_intent_model_usage", "CREATE INDEX IF NOT EXISTS idx_calls_intent_model_usage ON calls(intent, model) WHERE model IS NOT NULL"),
    ("idx_calls_project_recent", "CREATE INDEX IF NOT EXISTS idx_calls_project_recent ON calls(project, ts DESC, id ASC) WHERE project IS NOT NULL"),
)


def _normalized_search_index_sql(definition):
    return " ".join(definition.casefold().replace("if not exists ", "").split())


def search_index_definitions_installed(connection, definitions):
    """Check index identity from schema metadata without reading the indexed table."""
    installed = dict(connection.execute(
        "SELECT name,sql FROM sqlite_master WHERE type='index'"
    ).fetchall())
    return all(
        name in installed and installed[name] is not None
        and _normalized_search_index_sql(installed[name]) == _normalized_search_index_sql(definition)
        for name, definition in definitions
    )


def install_search_index_if_needed(connection, index_name, definition):
    """Install one exact index definition; preserve the old one if build fails.

    Populated tables call this only from the serialized background owner. The
    established name makes an older install's CREATE IF NOT EXISTS harmless.
    """
    existing = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (index_name,)).fetchone()
    if existing is not None and _normalized_search_index_sql(existing[0]) == _normalized_search_index_sql(definition):
        return False
    connection.execute(f"SAVEPOINT {SEARCH_INDEX_INSTALL_SAVEPOINT}")
    try:
        if existing is not None:
            connection.execute(f"DROP INDEX {_quoted_schema_identifier(index_name)}")
        connection.execute(definition)
        connection.execute(f"RELEASE SAVEPOINT {SEARCH_INDEX_INSTALL_SAVEPOINT}")
    except Exception:
        # SQLite can automatically roll back an interrupted CREATE INDEX,
        # including its savepoint. An explicit failure still needs rollback.
        if connection.in_transaction:
            connection.execute(f"ROLLBACK TO SAVEPOINT {SEARCH_INDEX_INSTALL_SAVEPOINT}")
            connection.execute(f"RELEASE SAVEPOINT {SEARCH_INDEX_INSTALL_SAVEPOINT}")
        raise
    return True


def maintain_call_search_index(connection):
    """Build at most one missing call-read index per background maintenance tick."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='calls'").fetchone() is None:
        return {"status": "complete", "built": None}
    for name, definition in CALL_SEARCH_INDEX_DEFINITIONS:
        if install_search_index_if_needed(connection, name, definition):
            return {"status": "progress", "built": name}
    return {"status": "complete", "built": None}


def _quoted_schema_identifier(identifier):
    if not isinstance(identifier, str) or not _SQL_IDENTIFIER_PATTERN.fullmatch(identifier):
        raise ValueError(f"invalid SQLite schema identifier: {identifier!r}")
    return f'"{identifier}"'


def table_index_coverages(connection, table):
    """Return ordered columns and uniqueness for indexes physically attached to ``table``."""
    _quoted_schema_identifier(table)
    coverages = []
    for index_row in connection.execute(f"PRAGMA index_list({table})").fetchall():
        if index_row[4]:
            # A predicate-limited index cannot cover a whole-table requirement.
            continue
        index_name = index_row[1]
        columns = tuple(
            info_row[2]
            for info_row in connection.execute(
                f"PRAGMA index_info({_quoted_schema_identifier(index_name)})"
            ).fetchall()
        )
        coverages.append((columns, bool(index_row[2]), index_name))
    return tuple(coverages)


def _available_derived_index_name(connection, table, columns, unique):
    semantic_stem = "_".join((table, "unique" if unique else "index", *columns))
    derivation_seed = semantic_stem
    while True:
        digest = hashlib.sha256(derivation_seed.encode("utf-8")).hexdigest()[:_INDEX_NAME_DIGEST_CHARACTERS]
        candidate = f"idx_{semantic_stem}_{digest}"
        occupant = connection.execute(
            "SELECT type,tbl_name,name FROM sqlite_schema WHERE name=?", (candidate,)
        ).fetchone()
        if occupant is None:
            return candidate
        derivation_seed = "|".join((derivation_seed, *(str(value) for value in occupant)))


def ensure_ordered_index_coverage(connection, table, columns, *, unique=False):
    """Ensure exact ordered-column coverage on the live table, independent of global index names."""
    ordered_columns = tuple(columns)
    if not ordered_columns:
        raise ValueError("an index requires at least one column")
    quoted_table = _quoted_schema_identifier(table)
    live_columns = {
        row[1] for row in connection.execute(f"PRAGMA table_info({quoted_table})").fetchall()
    }
    if not set(ordered_columns) <= live_columns:
        missing = tuple(column for column in ordered_columns if column not in live_columns)
        raise ValueError(f"index columns absent from {table}: {missing!r}")
    for existing_columns, existing_unique, existing_name in table_index_coverages(connection, table):
        if existing_columns == ordered_columns and (not unique or existing_unique):
            return existing_name
    index_name = _available_derived_index_name(connection, table, ordered_columns, unique)
    unique_sql = "UNIQUE " if unique else ""
    quoted_columns = ", ".join(_quoted_schema_identifier(column) for column in ordered_columns)
    connection.execute(
        f"CREATE {unique_sql}INDEX {_quoted_schema_identifier(index_name)} "
        f"ON {quoted_table}({quoted_columns})"
    )
    return index_name


def ensure_ordered_indexes_coverage(connection, table, index_specs):
    """Batch form of :func:`ensure_ordered_index_coverage`, with one table index inventory read."""
    quoted_table = _quoted_schema_identifier(table)
    live_columns = {
        row[1] for row in connection.execute(f"PRAGMA table_info({quoted_table})").fetchall()
    }
    coverages = list(table_index_coverages(connection, table))
    ensured_names = []
    for columns, unique in index_specs:
        ordered_columns = tuple(columns)
        if not ordered_columns or not set(ordered_columns) <= live_columns:
            missing = tuple(column for column in ordered_columns if column not in live_columns)
            raise ValueError(f"index columns absent from {table}: {missing!r}")
        existing_name = next(
            (name for indexed_columns, indexed_unique, name in coverages
             if indexed_columns == ordered_columns and (not unique or indexed_unique)),
            None,
        )
        if existing_name is not None:
            ensured_names.append(existing_name)
            continue
        index_name = _available_derived_index_name(connection, table, ordered_columns, unique)
        unique_sql = "UNIQUE " if unique else ""
        quoted_columns = ", ".join(_quoted_schema_identifier(column) for column in ordered_columns)
        connection.execute(
            f"CREATE {unique_sql}INDEX {_quoted_schema_identifier(index_name)} "
            f"ON {quoted_table}({quoted_columns})"
        )
        coverages.append((ordered_columns, unique, index_name))
        ensured_names.append(index_name)
    return tuple(ensured_names)
