"""No test may write to a real user path. Enforced, because prose did not hold.

WHAT HAPPENED. A guard added on 2026-08-10 to prove the config cache re-reads a changed file did this:

    _cfg.CONFIG_JSON.write_text(json.dumps({"probe": {"k": "first"}}))

`_cfg.CONFIG_JSON` is ~/.spendguard/config.json, and the test that ran it shares the real HOME. It
OVERWROTE the user's settings — the file went from ~9KB to 26 bytes — and every knob in it was lost.
`calls.enabled` silently became False, so the next review wave recorded nothing to the call log, and that
wave's independent ledger cross-check read $0.00. A guard that damages the thing it guards is worse than
no guard, and this one was invisible: the suite stayed green throughout.

WORSE: there was no backup. ~/.spendguard holds the spend ledger too — 43,488 rows and $24,515 of
recorded spend at the time — and the machine's B2 job mirrors ~/.claude only. The standing rule here is
integrity before any mutation; a mutation with no recovery path is not a change, it is a gamble.

WHAT THIS ENFORCES. Every test script either:
  * re-execs itself into a temp SPENDGUARD_HOME before importing anything (the pattern most already use), or
  * appears in READ_ONLY below, meaning it was read and confirmed to write nothing outside a temp dir.

The list is deliberately explicit. A new test that touches real state has to be argued for in this file
rather than discovered later by the damage.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-no-test-touches-real-user-data-")
import ast
import pathlib
import sys

HERE = pathlib.Path(__file__).parent

# Isolation is a STRUCTURAL fact of the code, read with ast — not a substring/position guess. An earlier
# substring version was fooled by a COMMENTED-OUT `# os.environ["SPENDGUARD_HOME"] = home` sitting before the
# import (a comment isn't code, but it IS in the text); ast never sees comments or string literals, so it can't
# be. The sibling guard (test_no_call_can_be_silently_truncated) walks ast for exactly this reason.


def _is_home_target(node):
    """AST node is a real `os.environ["SPENDGUARD_HOME"]` subscript target (either quote style)."""
    if not isinstance(node, ast.Subscript):
        return False
    v = node.value
    if not (isinstance(v, ast.Attribute) and v.attr == "environ"
            and isinstance(v.value, ast.Name) and v.value.id == "os"):
        return False
    key = node.slice.value if isinstance(node.slice, ast.Constant) else getattr(node.slice, "value", None)
    return key == "SPENDGUARD_HOME"


def _is_mkdtemp_call(node):
    """AST node is a real `tempfile.mkdtemp(...)` (or bare `mkdtemp(...)`) call."""
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "mkdtemp"


def _isolation_facts(src):
    """(import_line, tempdir_home_lines) from the AST, proving the SEMANTIC link — not just co-occurrence. A
    `tempdir_home_line` is the line of an `os.environ["SPENDGUARD_HOME"] = <v>` whose VALUE is a throwaway temp
    dir: either `<v>` is a tempfile.mkdtemp() call directly (inline form), or `<v>` is a NAME that was assigned
    from a mkdtemp() call earlier (two-step form). A HOME set to a real string path, or to a variable never bound
    to mkdtemp, does NOT count — so `unused = mkdtemp(); os.environ["SPENDGUARD_HOME"] = "/real"` is correctly
    NOT isolated. This is a bounded data-flow FACT (deterministic), not a judgement about intent."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return (None, [])
    import_line, tempdir_vars, home_assigns = None, {}, []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            mod = node.module if isinstance(node, ast.ImportFrom) else None
            names = [n.name for n in node.names]
            if (mod and mod.split(".")[0] == "spendguard") or any(n.split(".")[0] == "spendguard" for n in names):
                if import_line is None or node.lineno < import_line:
                    import_line = node.lineno
        if isinstance(node, ast.Assign):
            if _is_mkdtemp_call(node.value):                    # X = tempfile.mkdtemp(...)  → X names a temp dir
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        tempdir_vars.setdefault(t.id, node.lineno)
            for t in node.targets:                              # os.environ["SPENDGUARD_HOME"] = <value>
                if _is_home_target(t):
                    home_assigns.append((node.lineno, node.value))
    tempdir_home_lines = []
    # The shared startup bridge preserves the runner's isolated HOME and reexecs
    # when the gate has already cached another HOME. Recognize its actual imported
    # binding and top-level invocation, never a comment, string, or lookalike stub.
    startup_home_bindings = set()
    for statement in tree.body:
        if isinstance(statement, ast.ImportFrom) and statement.module == "_pytest_fixture_bridge":
            for binding in statement.names:
                if binding.name == "align_test_startup_home":
                    startup_home_bindings.add(binding.asname or binding.name)
            continue
        startup_call = statement.value if isinstance(statement, (ast.Expr, ast.Assign)) else None
        if (isinstance(startup_call, ast.Call) and isinstance(startup_call.func, ast.Name)
                and startup_call.func.id in startup_home_bindings):
            tempdir_home_lines.append(statement.lineno)
        # Rebinding a recognized import invalidates the proof for later calls.
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            startup_home_bindings.discard(statement.name)
        for bound_node in ast.walk(statement):
            if isinstance(bound_node, ast.Name) and isinstance(bound_node.ctx, ast.Store):
                startup_home_bindings.discard(bound_node.id)
    for lineno, val in home_assigns:
        bound_to_temp = _is_mkdtemp_call(val) or (
            isinstance(val, ast.Name) and val.id in tempdir_vars and tempdir_vars[val.id] < lineno)
        if bound_to_temp:
            tempdir_home_lines.append(lineno)
    return (import_line, tempdir_home_lines)


def _isolated_before_import(src):
    """True if the test redirects SPENDGUARD_HOME to a value PROVABLY bound to a tempfile.mkdtemp dir BEFORE
    importing the package — so it cannot resolve a real user path. Structural + bounded data-flow (ast), so it
    recognizes both the inline and two-step forms, is immune to comments, and rejects a HOME set to a real path
    even when an unrelated mkdtemp() sits nearby."""
    import_line, tempdir_home_lines = _isolation_facts(src)
    if not tempdir_home_lines:
        return False
    if import_line is None:                    # no package import at all → nothing resolves a real path anyway
        return True
    return min(tempdir_home_lines) < import_line

# Tests confirmed by reading to write nothing outside a temp directory: pure functions, source inspection,
# in-memory fixtures, or their own tempfile.mkdtemp. Adding a name here is a claim you have checked it.
READ_ONLY = {
    "test_runner.py", "test_no_test_touches_real_user_data.py",
}

failures = 0


def check(label, cond, extra=""):
    global failures
    if not cond:
        failures += 1
    print(f"  [{'OK' if cond else 'FAIL'}] {label}{('  — ' + extra) if extra and not cond else ''}")


_startup_bridge_import = "from _pytest_fixture_bridge import align_test_startup_home\n"
_startup_bridge_call = "align_test_startup_home(prefix=__name__)\n"
_startup_package_import = "from spendguard import config\n"
check("shared startup bridge is recognized before package import",
      _isolated_before_import(_startup_bridge_import + _startup_bridge_call + _startup_package_import))
check("assigned shared startup bridge result is recognized",
      _isolated_before_import(_startup_bridge_import + "home = " + _startup_bridge_call + _startup_package_import))
for startup_unproven_source in (
        _startup_bridge_import + "# " + _startup_bridge_call + _startup_package_import,
        _startup_bridge_import + repr(_startup_bridge_call) + "\n" + _startup_package_import,
        _startup_bridge_call + _startup_package_import,
        _startup_bridge_import + "def align_test_startup_home(**kwargs): pass\n"
        + _startup_bridge_call + _startup_package_import,
        _startup_bridge_import + _startup_package_import + _startup_bridge_call):
    check("unexecuted, unbound, rebound, or late bridge calls do not prove isolation",
          not _isolated_before_import(startup_unproven_source))


# The writes that reach real user state. These are attribute/callable references, not arbitrary paths:
# a test naming one of them without isolation is writing where the user's data lives.
REAL_PATHS = ("CONFIG_JSON", "saas_path()", "user_prices_path()", "db_path()", "config.HOME")
WRITES = (".write_text(", ".write_bytes(", "open(", "os.remove(", "os.replace(", "shutil.")

unisolated = []
for f in sorted(HERE.glob("test_*.py")):
    if f.name in READ_ONLY:
        continue
    src = f.read_text()
    if _isolated_before_import(src):
        continue                       # redirects HOME to a temp dir before import: cannot reach real state
    hits = [p for p in REAL_PATHS if p in src and any(w in src for w in WRITES)]
    if hits:
        unisolated.append((f.name, hits))

check("no test writes to a real user path without isolating SPENDGUARD_HOME first",
      not unisolated,
      "; ".join(f"{n} references {h}" for n, h in unisolated)
      + " — re-exec into a tempfile.mkdtemp SPENDGUARD_HOME, or redirect the path for the duration")

# And the redirect must come BEFORE the package import, or the module has already resolved its paths from the real
# home and the redirect is decorative. A test that sets a temp HOME but only AFTER importing spendguard is flagged.
# Read from the AST (real assignment/import line numbers), so a comment or a string can't move the verdict.
late = []
for f in sorted(HERE.glob("test_*.py")):
    import_line, tempdir_home_lines = _isolation_facts(f.read_text())
    if not tempdir_home_lines or import_line is None:
        continue                           # no temp-home redirect + import pair to order — not this check's concern
    if min(tempdir_home_lines) > import_line:   # every tempdir HOME redirect lands AFTER the import → decorative
        late.append(f.name)
check("isolation happens BEFORE spendguard is imported",
      not late, ", ".join(late) + " — the package resolves its paths at import time")


def _unisolated_project_retag_calls(source):
    """Find retag calls without a preceding unconditional redirect in the same lexical scope."""
    tree = ast.parse(source)
    calls = []

    class ProjectRetagIsolationVisitor(ast.NodeVisitor):
        def __init__(self):
            self.redirects = []

        def visit_scope(self, node):
            self.redirects.append([])
            for statement in node.body:
                if isinstance(statement, ast.Assign) and _is_mkdtemp_call(statement.value):
                    for target in statement.targets:
                        if (isinstance(target, ast.Attribute) and target.attr == "_DEFAULT_TDIR"
                                and isinstance(target.value, ast.Name) and target.value.id == "conv"):
                            self.redirects[-1].append(statement.lineno)
                self.visit(statement)
            self.redirects.pop()

        visit_Module = visit_scope
        visit_FunctionDef = visit_scope
        visit_AsyncFunctionDef = visit_scope
        visit_ClassDef = visit_scope

        def visit_Call(self, node):
            if (isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"backfill_project_from_venv", "retag_deterministic"}
                    and not any(line < node.lineno for scope in self.redirects for line in scope)):
                calls.append(node.lineno)
            self.generic_visit(node)

    ProjectRetagIsolationVisitor().visit(tree)
    return calls


_backfill_violation = "tag.backfill_project_from_venv(ledger)\n"
_backfill_redirect = 'conv._DEFAULT_TDIR = tempfile.mkdtemp()\n'
check("unisolated indirect transcript read is detected", bool(_unisolated_project_retag_calls(_backfill_violation)))
check("temporary transcript redirect is recognized", not _unisolated_project_retag_calls(
    _backfill_redirect + _backfill_violation))
check("late transcript redirect is rejected", bool(_unisolated_project_retag_calls(
    _backfill_violation + _backfill_redirect)))
check("uncalled function redirect is rejected", bool(_unisolated_project_retag_calls(
    "def unused():\n    " + _backfill_redirect + _backfill_violation)))
check("conditional redirect is rejected", bool(_unisolated_project_retag_calls(
    "if False:\n    " + _backfill_redirect + _backfill_violation)))
_unisolated_backfills = [(f.name, _unisolated_project_retag_calls(f.read_text()))
                         for f in sorted(HERE.glob("test_*.py")) if f.name not in READ_ONLY]
_unisolated_backfills = [(name, lines) for name, lines in _unisolated_backfills if lines]
check("project retag tests isolate the transcript corpus", not _unisolated_backfills,
      str(_unisolated_backfills))

def _direct_host_helper_import_and_redirect(src):
    """Return direct helper import and proven temporary redirect assignment lines."""
    tree = ast.parse(src)
    imports, redirects, temporary = [], [], {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            module = node.module or "" if isinstance(node, ast.ImportFrom) else ""
            names = [alias.name for alias in node.names]
            if module.endswith("host_scheduler_boundary") or "host_scheduler_boundary" in names:
                imports.append(node.lineno)
        if isinstance(node, ast.Assign):
            if _is_mkdtemp_call(node.value):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        temporary[target.id] = node.lineno
            for target in node.targets:
                if (isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant)
                        and target.slice.value == "SPENDGUARD_LAUNCHAGENTS_DIR"
                        and isinstance(target.value, ast.Attribute) and target.value.attr == "environ"
                        and isinstance(target.value.value, ast.Name) and target.value.value.id == "os"):
                    redirects.append((node.lineno, node.value))
    proven = [line for line, value in redirects if _is_mkdtemp_call(value) or (
        isinstance(value, ast.Name) and temporary.get(value.id, line) < line)]
    return imports, proven


_direct_helper_import = "from spendguard.platform import host_scheduler_boundary\n"
_temporary_launchagents = 'os.environ["SPENDGUARD_LAUNCHAGENTS_DIR"] = tempfile.mkdtemp()\n'
_probe_imports, _probe_redirects = _direct_host_helper_import_and_redirect(
    _temporary_launchagents + _direct_helper_import)
check("temporary LaunchAgents redirect is recognized before direct helper import",
      bool(_probe_imports and _probe_redirects and min(_probe_redirects) < min(_probe_imports)))
_probe_imports, _probe_redirects = _direct_host_helper_import_and_redirect(
    _direct_helper_import + _temporary_launchagents)
check("late LaunchAgents redirect is rejected", min(_probe_redirects) > min(_probe_imports))
from test_host_scheduler_mutation_boundary import AUTHORITY_HANDLERS


def _test_can_mint_host_scheduler_authority(source):
    """Detect references to minting handlers and literal CLI subprocess commands."""
    tree = ast.parse(source)
    handlers = {name for _, name in AUTHORITY_HANDLERS if name != "test_host_scheduler_authority"}
    module_aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                module_aliases[alias.asname or alias.name] = f"{node.module or ''}.{alias.name}".strip(".")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                module_aliases[alias.asname or alias.name.split(".")[0]] = alias.name
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if any((path.removesuffix(".py").replace("/", ".") == module and
                    any(alias.name == name for alias in node.names))
                   for path, name in AUTHORITY_HANDLERS if name in handlers):
                return True
        if isinstance(node, ast.Attribute) and node.attr in handlers:
            if node.attr not in {"main", "cmd"} or (isinstance(node.value, ast.Name)
                    and (node.value.id in {"schedule", "mcp_server"} or any(
                        module_aliases.get(node.value.id) == path.removesuffix(".py").replace("/", ".")
                        for path, name in AUTHORITY_HANDLERS if name == node.attr))):
                return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"run", "Popen", "check_call", "check_output"} and node.args:
                argv = node.args[0]
                if isinstance(argv, (ast.List, ast.Tuple)):
                    words = [item.value for item in argv.elts if isinstance(item, ast.Constant)
                             and isinstance(item.value, str)]
                    if any(pathlib.Path(word).name == "spendguard" for word in words):
                        if "deploy" in words or "schedule" in words or (
                                "mcp" in words and {"--install-http", "--migrate-http"} & set(words)):
                            return True
    return False


check("authority handler reference is detected", _test_can_mint_host_scheduler_authority(
    "from spendguard.interface.cli import cli_core_deploy\n"))
check("scheduler CLI subprocess is detected", _test_can_mint_host_scheduler_authority(
    "subprocess.run(['spendguard', 'schedule'])\n"))
check("aliased handler import is detected", _test_can_mint_host_scheduler_authority(
    "from spendguard.platform.schedule import main as invoke\n"))
check("module CLI subprocess is detected", _test_can_mint_host_scheduler_authority(
    "subprocess.run([sys.executable, '-m', 'spendguard', 'schedule'])\n"))
_unisolated_minting_tests = []
for _test_file in sorted(HERE.glob("test_*.py")):
    _test_source = _test_file.read_text()
    if not _test_can_mint_host_scheduler_authority(_test_source):
        continue
    _, _helper_redirects = _direct_host_helper_import_and_redirect(_test_source)
    _package_line, _ = _isolation_facts(_test_source)
    if not _helper_redirects or (_package_line is not None and min(_helper_redirects) > _package_line):
        _unisolated_minting_tests.append(_test_file.name)
check("authority-minting tests redirect LaunchAgents before importing spendguard",
      not _unisolated_minting_tests, ", ".join(_unisolated_minting_tests))

print(f"\n{'[FAIL]' if failures else 'OK'} test_no_test_touches_real_user_data: {failures} failure(s)")
sys.exit(1 if failures else 0)
