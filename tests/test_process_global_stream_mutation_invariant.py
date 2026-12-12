"""Review stream mutations through these lexical routes only:

* import-sys: import sys and alias it.
* import-modules: import sys.modules and alias it.
* module-registry: access sys through sys.modules.
* module-dict: access sys.__dict__ and alias it.
* import-dict: import sys.__dict__ and alias it.
* vars-sys: access vars(sys).
* globals-sys: access globals() in sys itself.
* tuple-binding: bind aliases by tuple unpacking.
* named-binding: bind aliases by named expression.
* with-binding: bind aliases in a with statement.
* default-binding: bind aliases in default arguments.
* attribute-store: store a stream attribute.
* attribute-delete: delete a stream attribute.
* setattr: call setattr on sys.
* delattr: call delattr on sys.
* dict-store: assign a dictionary item.
* dict-delete: delete a dictionary item.
* dict-setitem: call __setitem__.
* dict-delitem: call __delitem__.
* dict-pop: call pop.
* dict-update: call update.
* dict-setdefault: call setdefault.
* dict-clear: call clear.
* operator-setitem: call operator.setitem.
* redirect: call a contextlib stream redirect.
* partial-redirect: call a partial of a stream redirect.

Other routes, including exec, ctypes, C extensions, importlib-loaded aliases,
cross-module aliases and other reflection, are outside this invariant's sight.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-process-global-stream-mutation-invariant-", enabled=__name__ == "__main__")
import ast
from collections import Counter
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parent.parent / "src" / "spendguard"
REVIEWED_STREAM_MUTATIONS = {
    ("interface/capability_capture_ownership.py", "unwind_capability_fork_stream"): Counter({
        ("setattr", "*"): 1,
    }),
    ("interface/capability_capture_fork_reset.py", "install_capability_routers_with_fork_recovery"): Counter({
        ("store", "stdout"): 1, ("store", "stderr"): 1,
    }),
    ("interface/capability_capture_fork_reset.py", "restore_capability_streams_with_fork_recovery"): Counter({
        ("store", "stdout"): 1, ("store", "stderr"): 1,
    }),
}
STREAM_NAMES = {"stdout", "stderr", "__stdout__", "__stderr__"}
REDIRECT_STREAMS = {"redirect_stdout": "stdout", "redirect_stderr": "stderr"}


def collect_process_stream_mutations(path):
    """Track lexical aliases conservatively within a source file."""
    tree = ast.parse(path.read_text(), filename=str(path))
    found = []
    scope_types = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)

    def stream_scope_nodes(root):
        yield root
        for child in ast.iter_child_nodes(root):
            if not isinstance(child, scope_types):
                yield from stream_scope_nodes(child)

    def inspect_stream_scope(root, scope, inherited):
        aliases = {name: set(kinds) for name, kinds in inherited.items()}
        nodes = list(stream_scope_nodes(root))

        def stream_alias_kinds(expr):
            if isinstance(expr, ast.Name):
                return aliases.get(expr.id, set())
            if isinstance(expr, ast.NamedExpr):
                return stream_alias_kinds(expr.value)
            if isinstance(expr, ast.Attribute):
                base = stream_alias_kinds(expr.value)
                if "sys" in base and expr.attr == "__dict__":
                    return {"sys_dict"}
                if "sys" in base and expr.attr in STREAM_NAMES:
                    return {"stream:" + expr.attr}
                if "contextlib" in base and expr.attr in REDIRECT_STREAMS:
                    return {"redirect:" + REDIRECT_STREAMS[expr.attr]}
                if "functools" in base and expr.attr == "partial":
                    return {"partial"}
                if "operator" in base and expr.attr == "setitem":
                    return {"setitem"}
                if "sys" in base and expr.attr == "modules":
                    return {"sys_modules"}
            if isinstance(expr, ast.Subscript):
                if "sys_modules" in stream_alias_kinds(expr.value) and isinstance(expr.slice, ast.Constant) and expr.slice.value == "sys":
                    return {"sys"}
                if "sys_dict" in stream_alias_kinds(expr.value) and isinstance(expr.slice, ast.Constant) and expr.slice.value in STREAM_NAMES:
                    return {"stream:" + expr.slice.value}
            if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "globals" and path.stem == "sys":
                return {"sys_dict"}
            if isinstance(expr, ast.Call) and expr.args:
                if isinstance(expr.func, ast.Name) and expr.func.id == "vars" and "sys" in stream_alias_kinds(expr.args[0]):
                    return {"sys_dict"}
                if "partial" in stream_alias_kinds(expr.func):
                    return stream_alias_kinds(expr.args[0])
            return set()

        def bind_stream_alias_target(target, value):
            changed = False
            if isinstance(target, ast.Name):
                previous = aliases.setdefault(target.id, set())
                before = len(previous)
                previous.update(value)
                changed = len(previous) != before
            return changed

        def bind_stream_alias_pairs(target, value):
            if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)):
                return any([bind_stream_alias_pairs(left, right) for left, right in zip(target.elts, value.elts)])
            return bind_stream_alias_target(target, stream_alias_kinds(value))

        changed = True
        while changed:
            changed = False
            for node in nodes:
                if isinstance(node, ast.Import):
                    for item in node.names:
                        if item.name in {"sys", "contextlib", "functools", "operator"}:
                            changed |= bind_stream_alias_target(ast.Name(id=item.asname or item.name), {item.name})
                elif isinstance(node, ast.ImportFrom):
                    for item in node.names:
                        kind = ("redirect:" + REDIRECT_STREAMS[item.name] if node.module == "contextlib" and item.name in REDIRECT_STREAMS else
                                "sys_modules" if node.module == "sys" and item.name == "modules" else
                                "sys_dict" if node.module == "sys" and item.name == "__dict__" else
                                "partial" if node.module == "functools" and item.name == "partial" else
                                "setitem" if node.module == "operator" and item.name == "setitem" else None)
                        if kind:
                            changed |= bind_stream_alias_target(ast.Name(id=item.asname or item.name), {kind})
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        changed |= bind_stream_alias_pairs(target, node.value)
                elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                    changed |= bind_stream_alias_pairs(node.target, node.value)
                elif isinstance(node, (ast.With, ast.AsyncWith)):
                    for item in node.items:
                        if item.optional_vars:
                            changed |= bind_stream_alias_pairs(item.optional_vars, item.context_expr)

        qualified_scope = ".".join(scope) or "<module>"

        def record_stream_mutation(operation, stream, node):
            found.append((qualified_scope, (operation, stream), node.lineno))

        def stream_dictionary_key(expr):
            if isinstance(expr, ast.Constant) and expr.value in STREAM_NAMES:
                return expr.value
            if not isinstance(expr, ast.Constant):
                return "*"
            return None

        for node in nodes:
            if isinstance(node, ast.Call):
                target = node.func
                for kind in stream_alias_kinds(target):
                    if kind.startswith("redirect:"):
                        record_stream_mutation("redirect", kind.removeprefix("redirect:"), node)
                if isinstance(target, ast.Name) and target.id in {"setattr", "delattr"} and len(node.args) >= 2:
                    if "sys" in stream_alias_kinds(node.args[0]):
                        key = stream_dictionary_key(node.args[1])
                        if key:
                            record_stream_mutation(target.id, key, node)
                if "setitem" in stream_alias_kinds(target) and len(node.args) >= 2 and "sys_dict" in stream_alias_kinds(node.args[0]):
                    key = stream_dictionary_key(node.args[1])
                    if key:
                        record_stream_mutation("dict_store", key, node)
                if isinstance(target, ast.Attribute) and "sys_dict" in stream_alias_kinds(target.value):
                    if target.attr in {"__setitem__", "__delitem__", "pop", "setdefault"} and node.args:
                        key = stream_dictionary_key(node.args[0])
                        if key:
                            operation = "dict_delete" if target.attr in {"__delitem__", "pop"} else "dict_store"
                            record_stream_mutation(operation, key, node)
                    if target.attr == "clear":
                        record_stream_mutation("dict_delete", "*", node)
                    if target.attr == "update":
                        for argument in node.args:
                            if isinstance(argument, ast.Dict):
                                for key_node in argument.keys:
                                    key = stream_dictionary_key(key_node) if key_node else "*"
                                    if key:
                                        record_stream_mutation("dict_store", key, node)
                            else:
                                record_stream_mutation("dict_store", "*", node)
                        for keyword in node.keywords:
                            if keyword.arg is None or keyword.arg in STREAM_NAMES:
                                record_stream_mutation("dict_store", keyword.arg or "*", node)
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
                if node.attr in STREAM_NAMES and "sys" in stream_alias_kinds(node.value):
                    record_stream_mutation("store" if isinstance(node.ctx, ast.Store) else "delete", node.attr, node)
            if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
                if "sys_dict" in stream_alias_kinds(node.value):
                    key = stream_dictionary_key(node.slice)
                    if key:
                        record_stream_mutation("dict_store" if isinstance(node.ctx, ast.Store) else "dict_delete", key, node)
        for node in nodes:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, scope_types):
                    child_aliases = {name: set(values) for name, values in aliases.items()}
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                        arguments = child.args
                        positional = arguments.posonlyargs + arguments.args
                        defaults = list(zip(positional[len(positional) - len(arguments.defaults):], arguments.defaults)) if arguments.defaults else []
                        defaults += [(arg, value) for arg, value in zip(arguments.kwonlyargs, arguments.kw_defaults) if value]
                        for arg, value in defaults:
                            child_aliases[arg.arg] = stream_alias_kinds(value)
                    inspect_stream_scope(child, (*scope, getattr(child, "name", "<lambda>")), child_aliases)

    inspect_stream_scope(tree, (), {})
    return found


def assert_stream_mutation_review(observed, reviewed):
    actual = {key: Counter(operation for operation, _ in entries) for key, entries in observed.items()}
    assert actual == reviewed, f"stream mutation review mismatch: observed={observed}; reviewed={reviewed}"


def exercise_stream_mutation_fixtures():
    import tempfile

    fixtures = {
        "import-sys": ('import sys as system\nsystem.stdout = None', ("store", "stdout")),
        "import-modules": ('from sys import modules as registry\nalias = registry\nalias["sys"].stdout = None', ("store", "stdout")),
        "module-registry": ('import sys\nregistry = sys.modules\nregistry["sys"].stderr = None', ("store", "stderr")),
        "module-dict": ('import sys\na = sys.__dict__\nb = a\nb["stdout"] = None', ("dict_store", "stdout")),
        "import-dict": ('from sys import __dict__ as streams\nalias = streams\nalias["stderr"] = None', ("dict_store", "stderr")),
        "vars-sys": ('import sys\nvars(sys)["stdout"] = None', ("dict_store", "stdout")),
        "globals-sys": ('globals()["stdout"] = None', ("dict_store", "stdout")),
        "tuple-binding": ('import sys\na, b = sys, sys.__dict__\nb["stdout"] = None', ("dict_store", "stdout")),
        "named-binding": ('import sys\n(streams := sys.__dict__)["stdout"] = None', ("dict_store", "stdout")),
        "with-binding": ('import sys\nwith sys.__dict__ as streams:\n streams["stdout"] = None', ("dict_store", "stdout")),
        "default-binding": ('import sys\ndef fixture_default(streams=sys.__dict__):\n streams["stdout"] = None', ("dict_store", "stdout")),
        "attribute-store": ('import sys\nsys.stderr = None', ("store", "stderr")),
        "attribute-delete": ('import sys\ndel sys.stderr', ("delete", "stderr")),
        "setattr": ('import sys\nsetattr(sys, "stderr", None)', ("setattr", "stderr")),
        "delattr": ('import sys\ndelattr(sys, "stderr")', ("delattr", "stderr")),
        "dict-store": ('import sys\nsys.__dict__["stderr"] = None', ("dict_store", "stderr")),
        "dict-delete": ('from sys import __dict__ as streams\ndel streams["stderr"]', ("dict_delete", "stderr")),
        "dict-setitem": ('import sys\nvars(sys).__setitem__("stdout", None)', ("dict_store", "stdout")),
        "dict-delitem": ('from sys import __dict__ as streams\nstreams.__delitem__("stderr")', ("dict_delete", "stderr")),
        "dict-pop": ('from sys import __dict__ as streams\nstreams.pop("stderr")', ("dict_delete", "stderr")),
        "dict-update": ('import sys\nsys.__dict__.update({"stdout": None})', ("dict_store", "stdout")),
        "dict-setdefault": ('from sys import __dict__ as streams\nstreams.setdefault("stderr", None)', ("dict_store", "stderr")),
        "dict-clear": ('from sys import __dict__ as streams\nstreams.clear()', ("dict_delete", "*")),
        "operator-setitem": ('import sys, operator\noperator.setitem(sys.__dict__, "stdout", None)', ("dict_store", "stdout")),
        "redirect": ('import contextlib\ncontextlib.redirect_stdout(None)', ("redirect", "stdout")),
        "partial-redirect": ('import contextlib, functools\np = functools.partial(contextlib.redirect_stdout)\np(None)', ("redirect", "stdout")),
    }
    documented_routes = {
        line.strip().removeprefix("* ").partition(":")[0]
        for line in __doc__.splitlines() if line.strip().startswith("* ")
    }
    assert documented_routes == fixtures.keys(), (documented_routes, fixtures.keys())
    with tempfile.TemporaryDirectory(prefix="spendguard-agent-stream-invariant-") as directory:
        for route, (source, expected) in fixtures.items():
            fixture = Path(directory) / ("sys.py" if route == "globals-sys" else "fixture.py")
            fixture.write_text(source)
            found = collect_process_stream_mutations(fixture)
            assert [operation for _, operation, _ in found] == [expected], (route, source, found)
            try:
                assert_stream_mutation_review({("fixture", scope): [(operation, line)] for scope, operation, line in found}, {})
            except AssertionError:
                pass
            else:
                raise AssertionError(f"unreviewed mutation accepted: {source}")
        fixture = Path(directory) / "fixture.py"
        fixture.write_text('from sys import stdout\n')
        assert not collect_process_stream_mutations(fixture), "import is not stream mutation"
        fixture.write_text('import sys\ndef approved():\n sys.stdout = None\n sys.stdout = None\n')
        found = collect_process_stream_mutations(fixture)
        observed = {("fixture", "approved"): [(operation, line) for _, operation, line in found]}
        reviewed = {("fixture", "approved"): Counter({("store", "stdout"): 1})}
        try:
            assert_stream_mutation_review(observed, reviewed)
        except AssertionError:
            pass
        else:
            raise AssertionError("extra operation accepted")
        fixture.write_text('import sys\nclass Other:\n def approved(self):\n  sys.stdout = None\n')
        found = collect_process_stream_mutations(fixture)
        observed = {("fixture", scope): [(operation, line)] for scope, operation, line in found}
        try:
            assert_stream_mutation_review(observed, reviewed)
        except AssertionError:
            pass
        else:
            raise AssertionError("same-named function in different scope accepted")


exercise_stream_mutation_fixtures()
observed = {}
for source in SOURCE_ROOT.rglob("*.py"):
    for scope, operation, line in collect_process_stream_mutations(source):
        key = (str(source.relative_to(SOURCE_ROOT)), scope)
        observed.setdefault(key, []).append((operation, line))
assert_stream_mutation_review(observed, REVIEWED_STREAM_MUTATIONS)
print("process-global stream mutation invariant passed")
