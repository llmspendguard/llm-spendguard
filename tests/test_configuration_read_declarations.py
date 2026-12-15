"""Ratchet undeclared configuration reads; run with --shrink to remove resolved debt.

Regeneration refuses new settings, sites, modules, and dynamic reads. Intentional
new debt requires a reviewed hand edit of the fixture.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-configuration-read-declarations-')

import ast
import json
import sys
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

from spendguard.manage.token_operations import dispatch
from spendguard.store.configuration.config_schema import SETTINGS

CONFIG_READ_SOURCE_ROOT = Path(__file__).resolve().parent.parent / "src" / "spendguard"
CONFIG_READ_DEBT_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "configuration_read_debt.json"
CONFIG_READ_SHRINK_COMMAND = "./.venv.nosync/bin/python tests/test_configuration_read_declarations.py --shrink"


def configuration_read_analysis():
    """Follow statically bound callback parameters and record unresolved escapes."""
    trees = {path: ast.parse(path.read_text()) for path in sorted(CONFIG_READ_SOURCE_ROOT.rglob("*.py"))}
    definitions = defaultdict(list)
    parents = {}
    for path, tree in trees.items():
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                definitions[node.name].append(node)
    bindings = {}
    unresolved = defaultdict(int)
    references = []
    for path, tree in trees.items():
        for node in ast.walk(tree):
            name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None
            if name in ("_cfg_get", "_limit"):
                if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
                    references.append((path, node, name))

    def bind_receiver(node, kind):
        parent = parents.get(node)
        if isinstance(parent, ast.Assign) and len(parent.targets) == 1 and isinstance(parent.targets[0], ast.Name):
            scope = parent
            while scope in parents and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
                scope = parents[scope]
            alias = parent.targets[0].id
            uses = [item for item in ast.walk(scope) if isinstance(item, ast.Name)
                    and item.id == alias and isinstance(item.ctx, ast.Load)]
            writes = [item for item in ast.walk(scope) if isinstance(item, ast.Name)
                      and item.id == alias and isinstance(item.ctx, ast.Store)]
            if uses and len(writes) == 1:
                bindings[(scope, alias)] = kind
                return True
        call = parents.get(parent) if isinstance(parent, ast.keyword) else parent
        if not isinstance(call, ast.Call) or call.func is node:
            return False
        callee = call.func.id if isinstance(call.func, ast.Name) else (
            call.func.attr if isinstance(call.func, ast.Attribute) else None)
        candidates = definitions.get(callee, [])
        if len(candidates) != 1:
            return False
        function = candidates[0]
        positional = function.args.posonlyargs + function.args.args
        if isinstance(parent, ast.keyword):
            parameter = parent.arg
        else:
            try:
                index = call.args.index(node)
            except ValueError:
                return False
            # Method calls may have an implicit receiver.
            if isinstance(call.func, ast.Attribute) and positional and positional[0].arg in ("self", "cls"):
                index += 1
            parameter = positional[index].arg if index < len(positional) else None
        valid = {arg.arg for arg in positional + function.args.kwonlyargs}
        if parameter not in valid:
            return False
        bindings[(function, parameter)] = kind
        return True

    for path, node, kind in references:
        parent = parents.get(node)
        if isinstance(parent, ast.Call) and parent.func is node:
            continue
        if not bind_receiver(node, kind):
            unresolved[str(path.relative_to(CONFIG_READ_SOURCE_ROOT.parent.parent))] += 1

    # Propagate a callback forwarded to another statically resolved parameter.
    processed = set()
    callback_calls = []
    while set(bindings) - processed:
        function, parameter = next(iter(set(bindings) - processed))
        processed.add((function, parameter))
        kind = bindings[(function, parameter)]
        path = next(path for path, tree in trees.items() if function in ast.walk(tree))
        for node in ast.walk(function):
            if not isinstance(node, ast.Name) or node.id != parameter or not isinstance(node.ctx, ast.Load):
                continue
            parent = parents.get(node)
            if isinstance(parent, ast.Call) and parent.func is node:
                callback_calls.append((path, parent, kind))
            elif not bind_receiver(node, kind):
                unresolved[str(path.relative_to(CONFIG_READ_SOURCE_ROOT.parent.parent))] += 1

    sites = []
    for path, tree in trees.items():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.id if isinstance(node.func, ast.Name) else (
                node.func.attr if isinstance(node.func, ast.Attribute) else None)
            if name in ("_cfg_get", "_limit"):
                sites.append((path, node, name))
    for path, node, kind in sites + callback_calls:
        args = node.args[:2] if kind == "_cfg_get" else [ast.Constant(value="dispatch"), *node.args[:1]]
        fixed = (len(args) == 2 and all(isinstance(arg, ast.Constant)
                 and isinstance(arg.value, str) for arg in args))
        yield path, node.lineno, tuple(arg.value for arg in args) if fixed else None
    yield None, None, dict(sorted(unresolved.items()))


def configuration_debt_snapshot():
    """Measure current undeclared literal sites and unevaluable dynamic sites."""
    declared = {(entry["section"], entry["key"]) for entry in SETTINGS}
    modules = defaultdict(list)
    dynamic = declared_sites = 0
    escapes = {}
    for path, _, key in configuration_read_analysis():
        if path is None:
            escapes = key
        elif key is None:
            dynamic += 1
        elif key in declared:
            declared_sites += 1
        else:
            modules[key].append(str(path.relative_to(CONFIG_READ_SOURCE_ROOT.parent.parent)))
    entries = [{"section": section, "key": key, "read_sites": len(paths), "modules": sorted(set(paths))}
               for (section, key), paths in sorted(modules.items())]
    return {"dynamic_reads": dynamic, "unreviewed_escapes": escapes, "undeclared": entries}, declared_sites


def configuration_debt_growth(recorded, current):
    """Describe all increases, including new sites and reader modules."""
    old = {(entry["section"], entry["key"]): entry for entry in recorded["undeclared"]}
    problems = []
    for entry in current["undeclared"]:
        key = (entry["section"], entry["key"])
        previous = old.get(key)
        if previous is None:
            problems.append(f"new undeclared setting {key[0]}.{key[1]}")
        elif entry["read_sites"] > previous["read_sites"] or not set(entry["modules"]) <= set(previous["modules"]):
            problems.append(f"undeclared reads grew or moved: {key[0]}.{key[1]}")
    if current["dynamic_reads"] > recorded["dynamic_reads"]:
        problems.append("unreviewed dynamic reads increased")
    for module, count in current["unreviewed_escapes"].items():
        if count > recorded.get("unreviewed_escapes", {}).get(module, 0):
            problems.append(f"unreviewed escapes increased: {module}")
    return problems


def verify_configuration_declared_defaults():
    """Check the literal probe fallback and the Codex inherited fallback."""
    defaults = {(entry["section"], entry["key"]): entry["default"] for entry in SETTINGS}
    probe_path = CONFIG_READ_SOURCE_ROOT / "platform" / "lanes.py"
    probe_tree = ast.parse(probe_path.read_text())
    probe_reads = [node for node in ast.walk(probe_tree) if isinstance(node, ast.Call)
                   and isinstance(node.func, ast.Attribute) and node.func.attr == "_cfg_get"
                   and len(node.args) >= 3 and isinstance(node.args[0], ast.Constant)
                   and isinstance(node.args[1], ast.Constant)
                   and (node.args[0].value, node.args[1].value) == ("reliability", "lane_timeouts_s")]
    assert len(probe_reads) == 1
    assert defaults[("reliability", "lane_timeouts_s")] == ast.literal_eval(probe_reads[0].args[2])
    assert defaults[("dispatch", "lane_concurrency_codex")] is None
    inherited = defaults[("dispatch", "lane_concurrency")]
    observed = {}

    def capture_codex_read_default(key, default, **kwargs):
        observed[key] = default
        if key == "lane_concurrency_codex":
            return default, False
        return inherited if key == "lane_concurrency" else default

    with patch.object(dispatch, "_limit", side_effect=capture_codex_read_default):
        dispatch.codex_concurrency_with_reason(pool_size=dispatch.DEFAULT_GLOBAL_CONCURRENCY)
    assert observed["lane_concurrency"] == dispatch.DEFAULT_LANE_CONCURRENCY
    assert observed["lane_concurrency_codex"] == inherited


def verify_configuration_read_ratchet():
    recorded = json.loads(CONFIG_READ_DEBT_FIXTURE.read_text())
    current, declared_sites = configuration_debt_snapshot()
    print(f"declared reads: {declared_sites}; recorded-undeclared settings: {len(current['undeclared'])} "
          f"({sum(entry['read_sites'] for entry in current['undeclared'])} sites); "
          f"unreviewed-dynamic reads: {current['dynamic_reads']}; "
          f"unreviewed escapes: {sum(current['unreviewed_escapes'].values())}", flush=True)
    growth = configuration_debt_growth(recorded, current)
    assert not growth, "\n".join(growth) + f"\nTo remove resolved debt: {CONFIG_READ_SHRINK_COMMAND}"
    if sys.argv[1:] == ["--shrink"]:
        CONFIG_READ_DEBT_FIXTURE.write_text(json.dumps(current, indent=2) + "\n")
    else:
        assert not sys.argv[1:], "unknown arguments"
        assert current["unreviewed_escapes"] == recorded["unreviewed_escapes"]
        assert current["undeclared"] == recorded["undeclared"], (
            f"stale configuration debt; regenerate with {CONFIG_READ_SHRINK_COMMAND}")
    verify_configuration_declared_defaults()
    verify_configuration_callback_escape_regression()
    print("ok — configuration read debt ratchet and declared defaults")


def verify_configuration_callback_escape_regression():
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "src" / "spendguard"
        root.mkdir(parents=True)
        (root / "caller.py").write_text('consume(getter=config._cfg_get)\nlost = config._cfg_get\n'
                                        'alias = config._cfg_get\nalias("deid", "engine", "regex")\n')
        (root / "callee.py").write_text('def consume(getter):\n    return getter("deid", "engine", "regex")\n')
        with patch.object(sys.modules[__name__], "CONFIG_READ_SOURCE_ROOT", root):
            snapshot, _ = configuration_debt_snapshot()
            sites = list(configuration_read_analysis())
        assert sum(key == ("deid", "engine") for _, _, key in sites) == 2
        assert snapshot["unreviewed_escapes"] == {"src/spendguard/caller.py": 1}


if __name__ == "__main__":
    verify_configuration_read_ratchet()
