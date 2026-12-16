"""Guard statically spelled SQL that touches declared compressed columns.

Dynamic SQL and indirect decoding require separate runtime coverage: this guard does
not claim to prove data flow from a selected value into a decoder.
"""
import ast
from pathlib import Path
import re

from spendguard.store.call_corpus.content_compression import COMPRESSED_TEXT_COLUMNS

_SQL_TOKEN = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|[A-Za-z_][A-Za-z_0-9]*|!=|<>|<=|>=|[(),.*=<>+/-]")
_SQL_PREDICATE_START = frozenset(("where", "having", "on", "group", "order"))
_SQL_COMPARISONS = frozenset(("=", "!=", "<>", "<", ">", "<=", ">=", "is", "in", "like", "glob", "between"))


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


def verify_compressed_sql_guard():
    # These are the exact pre-fix failure shapes and their safe replacements.
    assert inspect_compressed_sql("SELECT substr(prompt,1,80) FROM call_io")[1] == {"prompt"}
    assert inspect_compressed_sql("SELECT substr(c.prompt,1,80) FROM call_io c")[1] == {"prompt"}
    assert inspect_compressed_sql("SELECT model FROM call_io WHERE req_schema='\"\"'")[1] == {"req_schema"}
    assert inspect_compressed_sql("UPDATE call_io SET truncated=1 WHERE length(prompt)=?")[1] == {"prompt"}
    assert inspect_compressed_sql("SELECT prompt FROM call_io WHERE intent=?") == ({"prompt"}, set())
    unsafe_reader = ast.parse("def reader(db): return db.execute('SELECT prompt FROM call_io').fetchall()")
    assert not compressed_sql_owner_has_decoder(unsafe_reader)
    problems = []
    root = Path(__file__).resolve().parents[1] / "src" / "spendguard"
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text())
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
            if selected and owner:
                if not compressed_sql_owner_has_decoder(owner):
                    problems.append(f"{path.relative_to(root)}:{node.lineno}: missing decoder for {sorted(selected)}")
            if unsafe:
                problems.append(f"{path.relative_to(root)}:{node.lineno}: {sorted(unsafe)}")
    assert not problems, "unsafe compressed SQL:\n" + "\n".join(problems)


if __name__ == "__main__":
    verify_compressed_sql_guard()
    print("compressed column SQL guard: PASS")
