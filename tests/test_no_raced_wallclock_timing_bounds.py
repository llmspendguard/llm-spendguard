"""Ratchet load-sensitive timing in tests; the reviewed allowlists may only shrink.

This is syntax parsing, not a judgement about a test's purpose. Two forms are recognized:

1. A raw wall-clock upper bound. Only clock subtractions (including assignment aliases) and
   elapsed/duration/took variables count. Deadline forcing exempts only the enclosing lexical scope.
2. A write to an attribute of the process's one `time` module. `patch.object(module.time, "sleep", ...)`
   reaches through `module` to the object every thread shares, so another thread's sleep or clock read is
   recorded, moves the fake clock or receives the exception. Replace the `time` NAME inside the module
   under test instead (`_private_module_time.py`). Source held in strings is not parsed.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-no-raced-wallclock-timing-bounds-")

import ast
import time
from pathlib import Path


TIMING_RATCHET_TEST_GLOB = "*.py"
TIMING_RATCHET_CLOCK_NAMES = frozenset({"monotonic", "perf_counter"})
TIMING_RATCHET_DELTA_NAMES = frozenset({"elapsed", "duration", "took"})
# Baseline debt, never an invitation to add new exceptions: this may ONLY shrink.
TIMING_RATCHET_ALLOWLIST = {
    "test_delegate_timeout_kill.py": "Provider CLI cancellation deadline; separate delegate/vendor family, not yet migrated.",
    "test_dispatch_governor_bounds_concurrency.py": "Dispatch concurrency queue refusal deadline; separate dispatch family, not yet migrated.",
    "test_lane_hedging.py": "Provider lane hedge promptness; separate dispatch/vendor family, not yet migrated.",
    "test_storm_coalescer.py": "Dispatch coalescing and drain deadlines; separate dispatch family, not yet migrated.",
}
SHARED_TIME_FUNCTION_IMPORT_REASON = (
    "{} imports `time` inside its functions, so there is no module name to replace; "
    "only the calling thread gets the stand-in.")
# Baseline debt for writes to the shared `time` module: this may ONLY shrink, and a fixed file must leave it.
SHARED_TIME_PATCH_ALLOWLIST = {
    "test_anthropic_cache_residual.py": SHARED_TIME_FUNCTION_IMPORT_REASON.format("config_store"),
    "test_grouped_realtime_call_is_sent_once.py": "One moved clock must reach every module and worker thread of the grouped send; it only runs forward from real time.",
    "test_lane_queue_purge_throttle_durable.py": SHARED_TIME_FUNCTION_IMPORT_REASON.format("lane_queue.purge_due"),
    "test_ledger_daily_rollup.py": "Freezes the process clock on purpose, to prove the rollup's own clock ignores it.",
    "test_ledger_query_deadline.py": "Moves the process clock on purpose, to prove the scan clock ignores it.",
    "test_provider_get_retry.py": SHARED_TIME_FUNCTION_IMPORT_REASON.format("config_store"),
    "test_queue_durable_admission.py": SHARED_TIME_FUNCTION_IMPORT_REASON.format("lane_queue.hold_free_recovery"),
    "test_queue_shared_maintenance_deadline.py": "One frozen tick is shared by the queue, snapshot, reclaim and ledger modules; no single module owns the clock.",
    "test_reclaim_confirmed_manifest_removal.py": "The fake tick spans four reclaim modules and the test's own stopwatch.",
    "test_reclaim_manifest_tick_budget.py": "The fake tick spans six reclaim and queue modules and the test's own stopwatch.",
    "test_rollup_owner_tick.py": "Freezes the process clock on purpose, to prove the owner tick's own clock ignores it.",
    "test_scheduled_snapshot_retention.py": SHARED_TIME_FUNCTION_IMPORT_REASON.format("full_snapshot_retention"),
    "test_slow_plan_route_call_finishes_once.py": "One moved clock must reach every lane adapter and the queue; it only runs forward from real time.",
    "test_snapshot_journal_error_precedence.py": SHARED_TIME_FUNCTION_IMPORT_REASON.format("full_snapshot_retention"),
    "test_snapshot_retry_backlog_rereview.py": SHARED_TIME_FUNCTION_IMPORT_REASON.format("full_snapshot_retention"),
    "test_storm_contract_fault_isolation.py": "Freezes the process clock on purpose, to prove the contract's own clock ignores it.",
    "test_true_down_snapshot_write_reduction.py": SHARED_TIME_FUNCTION_IMPORT_REASON.format("budget.snapshot_once"),
}
SHARED_TIME_ATTRIBUTES = frozenset(name for name in vars(time) if not name.startswith("_"))
SHARED_TIME_READERS = frozenset({"getattr", "hasattr"})
SHARED_TIME_ATTRIBUTE_WRITERS = frozenset({"object", "setattr", "delattr"})
SHARED_TIME_STRING_PATCHERS = frozenset({"patch", "setattr", "delattr"})
SHARED_TIME_COMPUTED_NAME = "*"
TIMING_RATCHET_SCOPE_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _timing_ratchet_scope_nodes(scope):
    """Walk one lexical scope without mixing another test's assignments into it."""
    pending = list(scope.body)
    while pending:
        node = pending.pop()
        if isinstance(node, TIMING_RATCHET_SCOPE_TYPES):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def _timing_ratchet_assignment_bindings(nodes):
    bindings = {}
    for node in sorted(nodes, key=lambda item: getattr(item, "lineno", 0)):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                bindings[target.id] = value
    return bindings


def _timing_ratchet_is_clock_call(node):
    if not isinstance(node, ast.Call):
        return False
    function = node.func
    return (
        isinstance(function, ast.Attribute)
        and isinstance(function.value, ast.Name)
        and function.value.id == "time"
        and function.attr in TIMING_RATCHET_CLOCK_NAMES
    )


def _timing_ratchet_expression_has_clock(node, bindings, seen=frozenset()):
    if _timing_ratchet_is_clock_call(node):
        return True
    if isinstance(node, ast.Name) and node.id in bindings and node.id not in seen:
        return _timing_ratchet_expression_has_clock(
            bindings[node.id], bindings, seen | {node.id},
        )
    return any(
        _timing_ratchet_expression_has_clock(child, bindings, seen)
        for child in ast.iter_child_nodes(node)
    )


def _timing_ratchet_is_delta(node, bindings, seen=frozenset()):
    if isinstance(node, ast.Name):
        if node.id in bindings and node.id not in seen:
            return _timing_ratchet_is_delta(bindings[node.id], bindings, seen | {node.id})
        if TIMING_RATCHET_DELTA_NAMES.intersection(node.id.lower().split("_")):
            return True
    return (
        isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub)
        and _timing_ratchet_expression_has_clock(node, bindings)
    )


def _timing_ratchet_bound_has_scale(node, bindings, seen=frozenset()):
    if isinstance(node, ast.Name):
        if "scale" in node.id.lower():
            return True
        if node.id in bindings and node.id not in seen:
            return _timing_ratchet_bound_has_scale(
                bindings[node.id], bindings, seen | {node.id},
            )
    return any(
        _timing_ratchet_bound_has_scale(child, bindings, seen)
        for child in ast.iter_child_nodes(node)
    )


def _timing_ratchet_forces_deadline(nodes, before_line):
    for node in nodes:
        if getattr(node, "lineno", before_line) >= before_line:
            continue
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if _timing_ratchet_is_clock_call(value) and any(
            isinstance(target, ast.Attribute) and target.attr == "deadline_at"
            for target in targets
        ):
            return True
    return False


def _timing_ratchet_raced_lines(tree):
    module_nodes = list(_timing_ratchet_scope_nodes(tree))
    global_bindings = _timing_ratchet_assignment_bindings(module_nodes)
    scopes = [tree] + [
        node for node in ast.walk(tree) if isinstance(node, TIMING_RATCHET_SCOPE_TYPES)
    ]
    raced_lines = set()
    # Control-flow timeout/pacing predicates are not upper-bound test assertions.
    control_predicates = {
        id(child)
        for control in ast.walk(tree) if isinstance(control, (ast.If, ast.While, ast.IfExp))
        for child in ast.walk(control.test)
    }
    control_predicates.update(
        id(child)
        for comprehension in ast.walk(tree) if isinstance(comprehension, ast.comprehension)
        for predicate in comprehension.ifs for child in ast.walk(predicate)
    )
    for scope in scopes:
        nodes = list(_timing_ratchet_scope_nodes(scope))
        bindings = dict(global_bindings)
        bindings.update(_timing_ratchet_assignment_bindings(nodes))
        for node in nodes:
            if not isinstance(node, ast.Compare) or id(node) in control_predicates:
                continue
            if _timing_ratchet_forces_deadline(nodes, node.lineno):
                continue
            left = node.left
            for operator, right in zip(node.ops, node.comparators):
                delta, bound = left, right
                if isinstance(operator, (ast.Gt, ast.GtE)):
                    delta, bound = right, left
                if isinstance(operator, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                    if _timing_ratchet_is_delta(delta, bindings) and not (
                        _timing_ratchet_bound_has_scale(bound, bindings)
                    ):
                        raced_lines.add(node.lineno)
                left = right
    return sorted(raced_lines)


def _shared_time_module_aliases(tree):
    """Names bound to the `time` module: by an import, or by assignment from an expression that is it."""
    aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update(name.asname or name.name for name in node.names if name.name == "time")
        elif isinstance(node, ast.ImportFrom) and node.module != "time":
            aliases.update(name.asname or name.name for name in node.names if name.name == "time")
    while True:
        found = {
            target.id
            for node in ast.walk(tree) if isinstance(node, ast.Assign)
            and _shared_time_is_module(node.value, aliases)
            for target in node.targets if isinstance(target, ast.Name)
        } - aliases
        if not found:
            return aliases
        aliases |= found


def _shared_time_is_module(node, aliases):
    """True for `time`, an alias of it, `<module>.time`, and the import-system spellings of it."""
    if isinstance(node, ast.Name):
        return node.id in aliases
    if isinstance(node, ast.Attribute):
        return node.attr == "time"
    if isinstance(node, ast.Call) and node.args:
        return _shared_time_terminal_name(node.func) in {"import_module", "__import__"} and (
            _shared_time_constant(node.args[0]) == "time")
    # sys.modules["time"], or the `time` entry of a module's own namespace
    return isinstance(node, ast.Subscript) and _shared_time_constant(node.slice) == "time"


def _shared_time_terminal_name(node):
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", None)


def _shared_time_constant(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _shared_time_patch_path(node):
    """The dotted parts of a patch target; a part computed at run time is a placeholder."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts = (node.left, node.right)
    elif isinstance(node, ast.JoinedStr):
        parts = node.values
    else:
        parts = (node,)
    return "".join(_shared_time_constant(part) or SHARED_TIME_COMPUTED_NAME for part in parts).split(".")


def _shared_time_call_writes_module(call, aliases, string_patchers):
    function = _shared_time_terminal_name(call.func)
    if function in SHARED_TIME_READERS:
        return False
    arguments = list(call.args) + [
        keyword.value for keyword in call.keywords if keyword.arg in {"target", "attribute"}]
    # patch.object(<time>, "sleep"), setattr(<time>, "sleep", ...), or any helper given the same pair
    if any(_shared_time_is_module(owner, aliases) and _shared_time_constant(name) in SHARED_TIME_ATTRIBUTES
           for owner, name in zip(arguments, arguments[1:])):
        return True
    if not arguments:
        return False
    # the same writers with the attribute name computed at run time
    if function in SHARED_TIME_ATTRIBUTE_WRITERS and _shared_time_is_module(arguments[0], aliases):
        return True
    path = _shared_time_patch_path(arguments[0])
    if function == "multiple":                 # patch.multiple(<time> or "module.time", sleep=...)
        return (path[-1] == "time" or _shared_time_is_module(arguments[0], aliases)) and any(
            keyword.arg in SHARED_TIME_ATTRIBUTES for keyword in call.keywords)
    # patch("time.sleep") and patch("module.time.sleep"); patch("module.time") replaces only the name
    return (function in string_patchers and len(path) > 1
            and path[-2] == "time" and (path[-1] in SHARED_TIME_ATTRIBUTES or path[-1] == SHARED_TIME_COMPUTED_NAME))


def _shared_time_patch_lines(tree):
    aliases = _shared_time_module_aliases(tree)
    string_patchers = SHARED_TIME_STRING_PATCHERS | {
        name.asname
        for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        for name in node.names if name.name == "patch" and name.asname
    }
    lines = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if _shared_time_call_writes_module(node, aliases, string_patchers):
                lines.add(node.lineno)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if node.attr in SHARED_TIME_ATTRIBUTES and _shared_time_is_module(node.value, aliases):
                lines.add(node.lineno)
    return sorted(lines)


SHARED_TIME_OFFENDING_SOURCES = (
    'patch.object(module.time, "sleep", side_effect=record)',
    'patch.object(package.module.time, "monotonic", return_value=0)',
    'import time\npatch.object(time, "perf_counter")',
    'import time as clock\npatch.object(clock, "sleep")',
    'shared = module.time\npatch.object(shared, "sleep")',
    'patch.object(target=module.time, attribute="sleep")',
    'patch("time.sleep")',
    'patch("package.module.time.sleep", record)',
    'from unittest.mock import patch as replace\nreplace("time.sleep")',
    '@patch("time.sleep")\ndef case(sleep): pass',
    'patch.multiple("time", sleep=record)',
    'patch.multiple(module.time, sleep=record)',
    'import time\nmonkeypatch.setattr(time, "sleep", record)',
    'monkeypatch.setattr("time.sleep", record)',
    'setattr(module.time, "sleep", record)',
    'import time\ntime.sleep = record',
    'module.run, module.time.sleep = run, record',
    'patch.object(sys.modules["time"], "sleep")',
    'patch.object(vars(module)["time"], "sleep")',
    'patch.object(module.time, name)',
    'patch("time." + name)',
    'patch(f"time.{name}")',
    'patch.object(importlib.import_module("time"), "sleep")',
)
SHARED_TIME_ACCEPTED_SOURCES = (
    'patch.object(module, "time", private_module_time(module, sleep=record))',
    'patch.object(module, "time", SimpleNamespace(sleep=record))',
    'patch("package.module.time", stand_in)',
    'monkeypatch.setattr(module, "time", stand_in)',
    'module.time = SimpleNamespace(sleep=record)',
    'clock = SimpleNamespace()\nclock.sleep = record',
    'patch("package.module.sleep")',
    'patch.object(module, "sleep")',
    'patch("package." + name)',
    'patch.object(module, name)',
    'import time\ntime.sleep(0)\ngetattr(time, "sleep")',
)


def test_shared_time_patch_forms_are_told_from_private_replacements():
    missed = [source for source in SHARED_TIME_OFFENDING_SOURCES if not _shared_time_patch_lines(ast.parse(source))]
    refused = [source for source in SHARED_TIME_ACCEPTED_SOURCES if _shared_time_patch_lines(ast.parse(source))]
    assert not missed, missed
    assert not refused, refused


def _timing_ratchet_verdict(label, lines_by_file, allowlist):
    """Fail on a new offender and on an entry whose file no longer needs it."""
    unexplained = sorted(name for name, reason in allowlist.items() if not reason.strip())
    stale = sorted(name for name in allowlist if not lines_by_file.get(name))
    new = [f"{name}:{line}" for name, lines in sorted(lines_by_file.items())
           if name not in allowlist for line in lines]
    clean = sum(not lines for lines in lines_by_file.values())
    print(f"{label}: {len(lines_by_file)} files scanned; {clean} clean; {len(allowlist)} allow-listed; "
          f"{len(new)} unlisted; {len(stale)} stale entries")
    return [f"{label}: {problem}: {', '.join(names)}" for problem, names in (
        ("new offenders", new), ("remove these stale allowlist entries", stale),
        ("allowlist entries without a reason", unexplained)) if names]


def test_timing_ratchet_refuses_new_offenders_and_stale_entries():
    assert not _timing_ratchet_verdict("fixture", {"listed.py": [3], "clean.py": []}, {"listed.py": "reason"})
    assert _timing_ratchet_verdict("fixture", {"new.py": [3]}, {})
    assert _timing_ratchet_verdict("fixture", {"fixed.py": []}, {"fixed.py": "reason"})
    assert _timing_ratchet_verdict("fixture", {}, {"deleted.py": "reason"})
    assert _timing_ratchet_verdict("fixture", {"listed.py": [3]}, {"listed.py": " "})


def test_no_raced_wallclock_timing_bounds():
    test_directory = Path(__file__).resolve().parent
    raced_lines, shared_time_lines, unreviewed = {}, {}, []
    for path in sorted(test_directory.glob(TIMING_RATCHET_TEST_GLOB)):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, UnicodeError) as error:
            unreviewed.append(f"{path.name}: {error}")
            continue
        raced_lines[path.name] = _timing_ratchet_raced_lines(tree)
        shared_time_lines[path.name] = _shared_time_patch_lines(tree)
    problems = (_timing_ratchet_verdict("Raced wall-clock bounds", raced_lines, TIMING_RATCHET_ALLOWLIST)
                + _timing_ratchet_verdict("Shared time module patches", shared_time_lines, SHARED_TIME_PATCH_ALLOWLIST))
    assert not unreviewed, "\n".join(unreviewed)
    assert not problems, "\n".join(problems)


if __name__ == "__main__":
    test_shared_time_patch_forms_are_told_from_private_replacements()
    test_timing_ratchet_refuses_new_offenders_and_stale_entries()
    test_no_raced_wallclock_timing_bounds()
