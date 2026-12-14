"""Every OS temporary-directory API use has an explicit durability verdict."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-os-temp-dir-uses-have-durability-verdicts-')

import ast
import json
from pathlib import Path


OS_TEMP_SOURCE_ROOT = Path(__file__).resolve().parent.parent / "src" / "spendguard"
OS_TEMP_VERDICT_REGISTRY = OS_TEMP_SOURCE_ROOT / "os_temp_dir_use_verdicts.json"
OS_TEMP_API_NAMES = frozenset({
    "gettempdir", "mkdtemp", "mkstemp", "NamedTemporaryFile", "TemporaryDirectory",
    "TemporaryFile", "SpooledTemporaryFile",
})
OS_TEMP_ENVIRONMENT_NAME = "TMPDIR"
OS_TEMP_ACCEPTED_VERDICTS = frozenset({"ephemeral_by_design", "legacy_read_only_or_last_resort"})


def collect_os_temp_uses_in_source_file(source_path):
    """Collect OS temporary-directory uses in one source file."""
    uses = set()
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    module_name = ".".join((OS_TEMP_SOURCE_ROOT.name, *source_path.relative_to(OS_TEMP_SOURCE_ROOT).with_suffix("").parts))
    imports = {}
    constants = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module in {"tempfile", "os"}:
            for alias in node.names:
                imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = node.value

    def os_temp_qualified_expression(node):
        if isinstance(node, ast.Name):
            return imports.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{os_temp_qualified_expression(node.value)}.{node.attr}"
        return ""

    def os_temp_key_contains_target(node, seen=frozenset()):
        if isinstance(node, ast.Constant):
            return node.value == OS_TEMP_ENVIRONMENT_NAME
        if isinstance(node, ast.Name) and node.id not in seen and node.id in constants:
            return os_temp_key_contains_target(constants[node.id], seen | {node.id})
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return any(os_temp_key_contains_target(item, seen) for item in node.elts)
        return False

    # A comprehension or loop may read environ using a variable drawn from a constant tuple.
    for node in ast.walk(tree):
        if isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)) and isinstance(node.target, ast.Name):
            if os_temp_key_contains_target(node.iter):
                constants[node.target.id] = ast.Constant(OS_TEMP_ENVIRONMENT_NAME)

    def visit_os_temp_nodes(node, scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = (*scope, node.name)
        callee = None
        if isinstance(node, ast.Call):
            name = os_temp_qualified_expression(node.func)
            if name in {f"tempfile.{api}" for api in OS_TEMP_API_NAMES}:
                callee = name
            elif name in {"os.getenv", "os.environ.get"} and node.args and os_temp_key_contains_target(node.args[0]):
                callee = name
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            if os_temp_qualified_expression(node.value) == "os.environ" and os_temp_key_contains_target(node.slice):
                callee = "os.environ[]"
        if callee:
            uses.add((module_name, ".".join(scope) or "<module>", callee))
        for child in ast.iter_child_nodes(node):
            visit_os_temp_nodes(child, scope)

    visit_os_temp_nodes(tree, ())
    return uses


def collect_os_temp_durability_uses():
    """Collect syntactic API calls and TMPDIR reads, including imported aliases."""
    uses = set()
    for source_path in sorted(OS_TEMP_SOURCE_ROOT.rglob("*.py")):
        uses.update(collect_os_temp_uses_in_source_file(source_path))
    return uses

def test_os_temp_directory_uses_have_reviewed_durability_verdicts():
    recorded = json.loads(OS_TEMP_VERDICT_REGISTRY.read_text(encoding="utf-8"))
    verdicts = {(row["module"], row["qualname"], row["callee"]): row for row in recorded}
    assert len(verdicts) == len(recorded), "Duplicate OS-temp verdict keys"
    assert all(row.get("verdict") in OS_TEMP_ACCEPTED_VERDICTS and row.get("reason", "").strip() for row in recorded)
    observed = collect_os_temp_durability_uses()
    assert observed, "No OS-temp uses found; inventory is broken"
    assert observed == set(verdicts), f"Unreviewed: {sorted(observed - set(verdicts))}; stale: {sorted(set(verdicts) - observed)}"


if __name__ == "__main__":
    test_os_temp_directory_uses_have_reviewed_durability_verdicts()
