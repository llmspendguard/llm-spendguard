"""Guard statically spelled SQL that touches declared compressed columns.

Dynamic SQL and indirect decoding require separate runtime coverage: this guard does
not claim to prove data flow from a selected value into a decoder.
"""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-compressed-column-access-guard-")

import ast
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile

from spendguard.store.call_corpus.content_compression import COMPRESSED_TEXT_COLUMNS

_SQL_TOKEN = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|[A-Za-z_][A-Za-z_0-9]*|!=|<>|<=|>=|[(),.*=<>+/-]")
_SQL_PREDICATE_START = frozenset(("where", "having", "on", "group", "order"))
_SQL_COMPARISONS = frozenset(("=", "!=", "<>", "<", ">", "<=", ">=", "is", "in", "like", "glob", "between"))
_CHUNKED_COMPRESSED_PROBE_ENV = "SPENDGUARD_CHUNKED_COMPRESSED_PROBE"


def inspect_compressed_sql(sql):
    """Return (selected, unsafe) declared columns from a fixed SQL statement."""
    tokens = [token.lower() for token in _SQL_TOKEN.findall(sql)]
    tables = {table for table in COMPRESSED_TEXT_COLUMNS if table in tokens}
    columns = {column for table in tables for column in COMPRESSED_TEXT_COLUMNS[table]}
    selected, unsafe = set(), set()
    clause = None
    for index, token in enumerate(tokens):
        if token in ("select", "from", "where", "having", "on", "group", "order", "set", "values"):
            clause = token
        if token not in columns:
            continue
        if clause == "set" and index + 1 < len(tokens) and tokens[index + 1] == "=":
            continue
        previous = tokens[index - 1] if index else ""
        following = tokens[index + 1] if index + 1 < len(tokens) else ""
        expression_index = index - 2 if previous == "." and index >= 2 else index
        before_expression = tokens[expression_index - 1] if expression_index else ""
        in_function = (before_expression == "(" and expression_index >= 2
                       and tokens[expression_index - 2] not in ("select", "in"))
        if clause in _SQL_PREDICATE_START or previous in _SQL_COMPARISONS or following in _SQL_COMPARISONS or in_function:
            unsafe.add(token)
        elif clause == "select":
            selected.add(token)
    return selected, unsafe


def compressed_sql_owner_has_decoder(owner):
    return any(isinstance(item, ast.Name) and item.id == "decompress_retained_text"
               for item in ast.walk(owner))


def compressed_scope_references(tree):
    """Find direct references and imports of the trusted read scope."""
    scope_names = {"compressed_text_read_scope", "compressed_storage_inspection_scope"}
    return [item for item in ast.walk(tree)
            if (isinstance(item, ast.Name) and item.id in scope_names)
            or (isinstance(item, ast.Attribute) and item.attr in scope_names)
            or (isinstance(item, ast.ImportFrom)
                and any(alias.name in scope_names for alias in item.names))]


def verify_compressed_sql_guard():
    # These are the exact pre-fix failure shapes and their safe replacements.
    assert inspect_compressed_sql("SELECT substr(prompt,1,80) FROM call_io")[1] == {"prompt"}
    assert inspect_compressed_sql("SELECT substr(c.prompt,1,80) FROM call_io c")[1] == {"prompt"}
    assert inspect_compressed_sql("SELECT model FROM call_io WHERE req_schema='\"\"'")[1] == {"req_schema"}
    assert inspect_compressed_sql("UPDATE call_io SET truncated=1 WHERE length(prompt)=?")[1] == {"prompt"}
    assert inspect_compressed_sql("SELECT prompt FROM call_io WHERE intent=?") == ({"prompt"}, set())
    unsafe_reader = ast.parse("def reader(db): return db.execute('SELECT prompt FROM call_io').fetchall()")
    assert not compressed_sql_owner_has_decoder(unsafe_reader)
    assert compressed_scope_references(ast.parse("with compressed_text_read_scope(): pass"))
    assert compressed_scope_references(ast.parse("with compressed_storage_inspection_scope(): pass"))
    from _compressed_storage_inspection import compressed_storage_inspection_scope
    source_attempt = compile("with compressed_storage_inspection_scope(): pass", str(Path(__file__).resolve().parents[1] / "src" / "probe.py"), "exec")
    try:
        exec(source_attempt, {"compressed_storage_inspection_scope": compressed_storage_inspection_scope})
    except PermissionError:
        pass
    else:
        raise AssertionError("source code accessed raw storage inspection scope")
    from spendguard.store.call_corpus import content_compression
    scope_owner = Path(content_compression.__file__).resolve()
    problems = []
    root = Path(__file__).resolve().parents[1] / "src" / "spendguard"
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text())
        if path.resolve() != scope_owner:
            for node in compressed_scope_references(tree):
                problems.append(f"{path.relative_to(root)}:{node.lineno}: compressed scope outside accessor")
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in ("execute", "executemany") or not node.args:
                continue
            sql = node.args[0]
            if not isinstance(sql, ast.Constant) or not isinstance(sql.value, str):
                continue
            selected, unsafe = inspect_compressed_sql(sql.value)
            owner = parents.get(node)
            while owner and not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                owner = parents.get(owner)
            if selected and owner and path.resolve() != scope_owner:
                if not compressed_sql_owner_has_decoder(owner):
                    problems.append(f"{path.relative_to(root)}:{node.lineno}: missing decoder for {sorted(selected)}")
            if unsafe:
                problems.append(f"{path.relative_to(root)}:{node.lineno}: {sorted(unsafe)}")
    assert not problems, "unsafe compressed SQL:\n" + "\n".join(problems)


def verify_runtime_compressed_read_guard():
    from spendguard.store.call_corpus.content_compression import (
        COMPRESSED_READ_AUDIT_PATH_ENV, compressed_text_read_scope,
    )
    from spendguard.store.configuration.ledger_connection import open_ledger_connection
    from spendguard.store.configuration.ledger_transient_connection import (
        COMPRESSED_READ_DEBUG_ENV, open_transient_raw_ledger_connection,
    )

    with tempfile.TemporaryDirectory(dir=os.environ["SPENDGUARD_HOME"]) as directory:
        audit = Path(directory) / "audit.jsonl"
        previous = {key: os.environ.get(key) for key in (COMPRESSED_READ_DEBUG_ENV, COMPRESSED_READ_AUDIT_PATH_ENV)}
        os.environ[COMPRESSED_READ_DEBUG_ENV] = "1"
        os.environ[COMPRESSED_READ_AUDIT_PATH_ENV] = str(audit)
        try:
            for opener in (open_ledger_connection, open_transient_raw_ledger_connection):
                path = Path(directory) / (opener.__name__ + ".sqlite")
                connection = opener(path)
                try:
                    connection.execute("CREATE TABLE call_io (prompt TEXT)")
                    connection.execute("CREATE VIEW compressed_view AS SELECT prompt FROM call_io")
                    authorizations = []
                    traced_statements = []
                    connection.set_trace_callback(traced_statements.append)

                    def observe_cached_compressed_authorization(action, table, column, database, source,
                                                                *, observed=authorizations):
                        if action == sqlite3.SQLITE_READ and table == "call_io" and column == "prompt":
                            observed.append((table, column))
                        return sqlite3.SQLITE_OK

                    connection.set_authorizer(observe_cached_compressed_authorization)
                    sql = "SELECT " + "prompt" + " FROM " + "call_io WHERE ? IS NOT NULL"
                    with compressed_text_read_scope():
                        connection.execute(sql, (1,)).fetchall()
                        connection.execute(sql, (2,)).fetchall()
                    try:
                        connection.execute(sql, (3,)).fetchall()
                    except sqlite3.DatabaseError:
                        pass
                    else:
                        raise AssertionError("unscoped compressed read succeeded")
                    assert len(authorizations) == 2, "each execution must be reauthorized"
                    assert len(traced_statements) == 2, "caller trace missed cached execution"
                    for base_execute in (
                        lambda connection=connection, sql=sql: sqlite3.Connection.execute(connection, sql, (4,)),
                        lambda connection=connection, sql=sql: sqlite3.Cursor.execute(
                            sqlite3.Connection.cursor(connection), sql, (5,)),
                        lambda connection=connection: sqlite3.Connection.executescript(
                            connection, "SELECT prompt FROM call_io;"),
                    ):
                        try:
                            base_execute()
                        except sqlite3.DatabaseError:
                            pass
                        else:
                            raise AssertionError("native SQLite execution bypassed compressed guard")
                    with compressed_text_read_scope():
                        try:
                            connection.execute("SELECT * FROM compressed_view").fetchall()
                        except sqlite3.DatabaseError:
                            pass
                        else:
                            raise AssertionError("indirect compressed read succeeded")
                    assert len(connection._compressed_read_violations) == 5
                finally:
                    connection.close()
            records = [json.loads(line) for line in audit.read_text().splitlines()]
            assert len(records) == 10
            assert all(record["read"][1] == "prompt" and record["stack"] for record in records)
            assert any(record["read"][3] == "compressed_view" for record in records)
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def verify_chunked_runner_compressed_audit():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.test import chunked_suite

    os.environ[_CHUNKED_COMPRESSED_PROBE_ENV] = "1"
    try:
        code, _, error = chunked_suite._run_one(__file__, 1)
    finally:
        os.environ.pop(_CHUNKED_COMPRESSED_PROBE_ENV, None)
    assert code != 0 and "compressed reads outside accessor" in error, (code, error)


def run_chunked_compressed_violation_probe():
    from spendguard.store.configuration.ledger_transient_connection import open_transient_raw_ledger_connection

    connection = open_transient_raw_ledger_connection(Path(os.environ["SPENDGUARD_HOME"]) / "probe.sqlite")
    try:
        connection.execute("CREATE TABLE call_io (prompt TEXT)")
        try:
            connection.execute("SELECT prompt FROM call_io")
        except sqlite3.DatabaseError:
            pass
    finally:
        connection.close()


if __name__ == "__main__":
    if os.environ.get(_CHUNKED_COMPRESSED_PROBE_ENV):
        run_chunked_compressed_violation_probe()
    else:
        verify_compressed_sql_guard()
        verify_runtime_compressed_read_guard()
        verify_chunked_runner_compressed_audit()
        print("compressed column SQL guard: PASS")
