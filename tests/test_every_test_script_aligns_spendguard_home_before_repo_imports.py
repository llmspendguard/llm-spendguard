"""Enforce startup home alignment before test scripts import repository code."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-every-test-script-aligns-spendguard-home-before-repo-imports-")

import ast
import sys
from pathlib import Path


STARTUP_HOME_EXEMPTIONS = {}


def startup_home_executed_imports(statement):
    """Find imports in module-level statements without descending into deferred scopes."""
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return
    if isinstance(statement, (ast.Import, ast.ImportFrom)):
        yield statement
    for child in ast.iter_child_nodes(statement):
        yield from startup_home_executed_imports(child)


def startup_home_alignment_violations(source):
    tree = ast.parse(source)
    preceding = []
    for statement in tree.body:
        value = statement.value if isinstance(statement, (ast.Expr, ast.Assign, ast.AnnAssign)) else None
        if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                and value.func.id == "align_test_startup_home"
                and not any(k.arg == "enabled" and isinstance(k.value, ast.Constant)
                            and k.value.value is False for k in value.keywords)):
            break
        preceding.append(statement)
    else:
        return ["missing enabled module-level alignment call"]
    violations = []
    for statement in preceding:
        for node in startup_home_executed_imports(statement):
            if isinstance(node, ast.Import):
                modules = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if (node.level == 0 and node.module == "_pytest_fixture_bridge"
                        and all(alias.name == "align_test_startup_home" for alias in node.names)):
                    continue
                modules = [(node.module or "").split(".")[0]] if not node.level else [""]
            else:
                continue
            if any(module != "__future__" and module not in sys.stdlib_module_names for module in modules):
                violations.append(f"disallowed import at line {node.lineno}")
    return violations


def check_startup_home_guard_synthetic_cases():
    call = 'align_test_startup_home(prefix="test-")\n'
    assert startup_home_alignment_violations("import os\n")
    assert startup_home_alignment_violations("from spendguard import config\n" + call)
    assert startup_home_alignment_violations('if __name__ == "__main__":\n    ' + call)
    assert startup_home_alignment_violations('align_test_startup_home(prefix="test-", enabled=False)\n')
    assert not startup_home_alignment_violations("import os\nfrom _pytest_fixture_bridge import align_test_startup_home\n" + call + "from spendguard import config\n")


def check_every_test_script_startup_home():
    files = sorted(Path(__file__).parent.glob("test_*.py"))
    files = [path for path in files if path.name != "test_runner.py"]
    failures = {}
    for path in files:
        if path.name not in STARTUP_HOME_EXEMPTIONS:
            problems = startup_home_alignment_violations(path.read_text(encoding="utf-8"))
            if problems:
                failures[path.name] = problems
    exempt = sum(path.name in STARTUP_HOME_EXEMPTIONS for path in files)
    coverage = f"files checked={len(files)}, compliant={len(files) - exempt - len(failures)}, exempt={exempt}"
    assert not failures, f"{len(failures)} violations; {coverage}\n" + "\n".join(f"{name}: {', '.join(problems)}" for name, problems in failures.items())
    return coverage


if __name__ == "__main__":
    check_startup_home_guard_synthetic_cases()
    print("PASS: " + check_every_test_script_startup_home())
