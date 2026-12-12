"""Static boundary for host scheduler mutations, plus an injected regression probe."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-host-scheduler-mutation-boundary-", enabled=__name__ == "__main__")
import ast
import pathlib
import shutil
import tempfile

SOURCE_ROOT = pathlib.Path(__file__).resolve().parents[1] / "src"
BOUNDARY_FILE = "host_scheduler_boundary.py"
HOST_PROGRAMS = {"launchctl", "crontab", "schtasks"}
AUTHORITY_CONSTRUCTOR = "HostSchedulerAuthority"
AUTHORITY_HANDLERS = {
    ("spendguard/interface/cli.py", "cli_core_deploy"),
    ("spendguard/platform/host_scheduler_boundary.py", "test_host_scheduler_authority"),
    ("spendguard/platform/schedule.py", "main"),
    ("spendguard/interface/mcp_server.py", "cmd"),
}


def find_host_scheduler_authority_constructions(source_root):
    """Find authority constructions outside explicit operator handlers."""
    violations = []
    for source in source_root.rglob("*.py"):
        tree = ast.parse(source.read_text(), filename=str(source))
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        aliases = {AUTHORITY_CONSTRUCTOR}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                aliases.update(alias.asname or alias.name for alias in node.names
                               if alias.name == AUTHORITY_CONSTRUCTOR)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if not ((isinstance(fn, ast.Name) and fn.id in aliases)
                    or (isinstance(fn, ast.Attribute) and fn.attr == AUTHORITY_CONSTRUCTOR)):
                continue
            ancestor = parents.get(node)
            while ancestor is not None and not isinstance(ancestor, (ast.FunctionDef, ast.AsyncFunctionDef)):
                ancestor = parents.get(ancestor)
            handler = ancestor.name if ancestor else None
            relative = source.relative_to(source_root).as_posix()
            if (relative, handler) not in AUTHORITY_HANDLERS:
                violations.append((source, node.lineno, "unauthorized authority construction"))
    return violations


PATH_WRITERS = {"write_text", "write_bytes", "unlink", "rename", "replace", "mkdir", "touch"}


def find_host_scheduler_mutation_bypasses(source_root):
    """Find literal scheduler invocations and writes derived from LaunchAgents path parts."""
    violations = []
    for source in source_root.rglob("*.py"):
        if source.name == BOUNDARY_FILE:
            continue
        tree = ast.parse(source.read_text(), filename=str(source))
        tainted = set()
        assignments = [node for node in ast.walk(tree) if isinstance(node, (ast.Assign, ast.AnnAssign))]
        # Follow local path bindings until no additional name can be reached.
        while True:
            before = len(tainted)
            for assignment in assignments:
                value = assignment.value
                if value is None:
                    continue
                parts = list(ast.walk(value))
                if any(isinstance(part, ast.Constant) and part.value == "LaunchAgents" for part in parts) or any(
                    isinstance(part, ast.Name) and part.id in tainted for part in parts
                ):
                    targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
                    tainted.update(part.id for target in targets for part in ast.walk(target)
                                   if isinstance(part, ast.Name))
            if len(tainted) == before:
                break
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                if fn.value.id in {"subprocess", "os"} and node.args:
                    argv = node.args[0]
                    if isinstance(argv, (ast.List, ast.Tuple)) and argv.elts:
                        first = argv.elts[0]
                        if isinstance(first, ast.Constant) and first.value in HOST_PROGRAMS:
                            violations.append((source, node.lineno, "scheduler command"))
                    if fn.value.id == "os" and fn.attr == "system" and isinstance(argv, ast.Constant):
                        if isinstance(argv.value, str) and argv.value.split()[:1] in [[p] for p in HOST_PROGRAMS]:
                            violations.append((source, node.lineno, "scheduler command"))
            if isinstance(fn, ast.Attribute) and fn.attr in PATH_WRITERS:
                parts = list(ast.walk(fn.value))
                if any(isinstance(part, ast.Constant) and part.value == "LaunchAgents" for part in parts) or any(
                    isinstance(part, ast.Name) and part.id in tainted for part in parts
                ):
                    violations.append((source, node.lineno, "LaunchAgents write"))
            # Built-in open(path, mode) and os/shutil path mutations do not use a
            # Path method, but are subject to the same path provenance rule.
            path_argument = None
            if isinstance(fn, ast.Name) and fn.id == "open" and len(node.args) > 1:
                mode = node.args[1]
                if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and any(
                    flag in mode.value for flag in "wax+"
                ):
                    path_argument = node.args[0]
            if (isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name)
                    and fn.value.id in {"os", "shutil"}
                    and fn.attr in {"remove", "unlink", "replace", "rename", "move", "copy", "copyfile"}
                    and node.args):
                path_argument = ast.Tuple(elts=node.args, ctx=ast.Load())
            if path_argument is not None:
                parts = list(ast.walk(path_argument))
                if any(isinstance(part, ast.Constant) and part.value == "LaunchAgents" for part in parts) or any(
                    isinstance(part, ast.Name) and part.id in tainted for part in parts
                ):
                    violations.append((source, node.lineno, "LaunchAgents write"))
    return violations


def prove_host_scheduler_boundary_detects_injection():
    """A temp source copy with a real AST violation must fail the same scanner."""
    with tempfile.TemporaryDirectory(prefix="host-scheduler-guard-") as temporary:
        copy = pathlib.Path(temporary) / "src"
        shutil.copytree(SOURCE_ROOT, copy)
        injected = copy / "injected_host_scheduler_violation.py"
        injected.write_text('import subprocess\nsubprocess.run(["schtasks", "/delete"])\n')
        assert any(path == injected for path, _, _ in find_host_scheduler_mutation_bypasses(copy))
        injected.write_text("from spendguard.platform.host_scheduler_boundary import HostSchedulerAuthority\n"
                            "def client():\n    HostSchedulerAuthority()\n")
        assert any(path == injected for path, _, _ in find_host_scheduler_authority_constructions(copy))
        injected.write_text('from spendguard.platform.host_scheduler_boundary import HostSchedulerAuthority\n'
                            'def client():\n    HostSchedulerAuthority()\n')
        assert any(path == injected for path, _, _ in find_host_scheduler_authority_constructions(copy))


def find_host_scheduler_leaf_import_violations(source):
    """Keep the scheduler boundary dependent only on the standard library and config."""
    tree = ast.parse(source)
    return [node.lineno for node in ast.walk(tree)
            if (isinstance(node, ast.Import) and any(
                alias.name == "spendguard" or alias.name.startswith("spendguard.") for alias in node.names))
            or (isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").startswith("spendguard"))
                and not (node.level == 2 and node.module is None
                         and all(alias.name == "config" for alias in node.names)))]


def prove_host_scheduler_leaf_guard():
    """The former package import must be rejected and the real helper remain a leaf."""
    assert find_host_scheduler_leaf_import_violations("def probe():\n    import spendguard\n")
    assert not find_host_scheduler_leaf_import_violations(
        (SOURCE_ROOT / "spendguard" / "platform" / BOUNDARY_FILE).read_text())


if __name__ == "__main__":
    prove_host_scheduler_boundary_detects_injection()
    prove_host_scheduler_leaf_guard()
    found = (find_host_scheduler_mutation_bypasses(SOURCE_ROOT)
             + find_host_scheduler_authority_constructions(SOURCE_ROOT))
    for path, line, reason in found:
        print(f"[FAIL] {path}:{line}: {reason}")
    print(f"{'[FAIL]' if found else '[OK]'} host scheduler mutation boundary: {len(found)} violation(s)")
    raise SystemExit(bool(found))
