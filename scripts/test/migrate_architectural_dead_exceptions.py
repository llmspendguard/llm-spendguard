"""One-time conversion of reviewed Vulture argument exceptions to symbol keys.

Run from the repository root with the baseline path as the sole argument. The
conversion refuses ambiguous names and writes only after every row resolves.
"""

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from spendguard.analyze.assurance.architectural_fitness import architectural_dead_symbol_identity


def migrate_architectural_dead_exception_rows(baseline):
    data = json.loads(baseline.read_text())
    for row in data["dead_allowlist"]:
        tree = ast.parse(Path(row["path"]).read_text())
        matching = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                arguments = (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
                             node.args.vararg, node.args.kwarg)
                if any(arg is not None and arg.arg == row["name"] for arg in arguments):
                    matching.append(node)
        if len(matching) != 1:
            raise ValueError(f"Cannot migrate exception: {row}")
        item = SimpleNamespace(name=row["name"], first_lineno=matching[0].lineno,
                               filename=row["path"], message=row["message"])
        identity = architectural_dead_symbol_identity(tree, item)
        kind, separator, suffix = row["message"].partition(" '")
        if not separator or suffix != row["name"] + "'":
            raise ValueError(f"Cannot migrate message: {row}")
        row["qualified_name"] = identity
        row["kind"] = kind
        del row["line"], row["name"], row["message"]
    baseline.write_text(json.dumps(data, indent=2) + "\n")


if __name__ == "__main__":
    migrate_architectural_dead_exception_rows(Path(sys.argv[1]))
