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
from functools import cache
from pathlib import Path
from spendguard.platform import distribution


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
# Baseline debt for writes to the shared `time` module: this may ONLY shrink, and a fixed file must leave it.
SHARED_TIME_PATCH_ALLOWLIST = {
    "test_grouped_realtime_call_is_sent_once.py": "One moved clock must reach every module and worker thread of the grouped send; it only runs forward from real time.",
    "test_ledger_daily_rollup.py": "Freezes the process clock on purpose, to prove the rollup's own clock ignores it.",
    "test_ledger_query_deadline.py": "Moves the process clock on purpose, to prove the scan clock ignores it.",
    "test_queue_shared_maintenance_deadline.py": "One frozen tick is shared by the queue, snapshot, reclaim and ledger modules; no single module owns the clock.",
    "test_reclaim_confirmed_manifest_removal.py": "The fake tick spans four reclaim modules and the test's own stopwatch.",
    "test_reclaim_manifest_tick_budget.py": "The fake tick spans six reclaim and queue modules and the test's own stopwatch.",
    "test_rollup_owner_tick.py": "Freezes the process clock on purpose, to prove the owner tick's own clock ignores it.",
    "test_slow_plan_route_call_finishes_once.py": "One moved clock must reach every lane adapter and the queue; it only runs forward from real time.",
    "test_storm_contract_fault_isolation.py": "Freezes the process clock on purpose, to prove the contract's own clock ignores it.",
}
SHARED_TIME_ATTRIBUTES = frozenset(name for name in vars(time) if not name.startswith("_"))
SHARED_TIME_READERS = frozenset({"getattr", "hasattr"})
SHARED_TIME_ATTRIBUTE_WRITERS = frozenset({"object", "setattr", "delattr"})
SHARED_TIME_STRING_PATCHERS = frozenset({"patch", "setattr", "delattr"})
SHARED_TIME_COMPUTED_NAME = "*"
TIMING_RATCHET_SCOPE_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
CHILD_DEADLINE_SHORT_SECONDS = 10
CHILD_DEADLINE_SOURCE_INDEX_WALKS = 1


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


def _child_deadline_value(expression, bindings, seen=frozenset()):
    """Resolve only literal arithmetic and declared bindings; unknown values stay unknown."""
    if isinstance(expression, ast.Constant) and isinstance(expression.value, (int, float)):
        return expression.value
    if isinstance(expression, ast.Name) and expression.id in bindings and expression.id not in seen:
        return _child_deadline_value(bindings[expression.id], bindings, seen | {expression.id})
    if isinstance(expression, ast.Subscript):
        sought_key = expression.slice
        if isinstance(sought_key, ast.Name) and sought_key.id in bindings:
            sought_key = bindings[sought_key.id]
        if not isinstance(sought_key, ast.Constant):
            return None
        owner = expression.value
        while isinstance(owner, ast.Name) and owner.id in bindings and owner.id not in seen:
            seen = seen | {owner.id}
            owner = bindings[owner.id]
        if isinstance(owner, ast.Dict):
            for key, value in zip(owner.keys, owner.values):
                if isinstance(key, ast.Constant) and key.value == sought_key.value:
                    return _child_deadline_value(value, bindings, seen)
    if isinstance(expression, ast.BinOp):
        left = _child_deadline_value(expression.left, bindings, seen)
        right = _child_deadline_value(expression.right, bindings, seen)
        if left is not None and right is not None:
            if isinstance(expression.op, ast.Add):
                return left + right
            if isinstance(expression.op, ast.Mult):
                return left * right
    if isinstance(expression, ast.IfExp):
        # A supplied policy takes the else branch of `policy is None`.
        condition = expression.test
        if (isinstance(condition, ast.Compare) and len(condition.ops) == 1
                and isinstance(condition.ops[0], ast.Is)
                and isinstance(condition.left, ast.Name)
                and condition.left.id in bindings
                and isinstance(condition.comparators[0], ast.Constant)
                and condition.comparators[0].value is None):
            return _child_deadline_value(expression.orelse, bindings, seen)
    return None


def _child_deadline_is_process_call(call, aliases):
    return isinstance(call.func, ast.Attribute) and call.func.attr == "run" and (
        isinstance(call.func.value, ast.Name) and call.func.value.id == "subprocess"
        or isinstance(call.func.value, ast.Name) and call.func.value.id in aliases
    )


def _child_deadline_timeout_argument(call):
    return next((keyword.value for keyword in call.keywords if keyword.arg == "timeout"), None)


def _child_deadline_formal_bindings(function, call):
    parameters = [parameter.arg for parameter in function.args.args]
    bindings = dict(zip(parameters, call.args))
    bindings.update({keyword.arg: keyword.value for keyword in call.keywords if keyword.arg})
    return bindings


def _child_deadline_expected_timeout(call, parents):
    """A caught TimeoutExpired proves the timeout itself, rather than successful completion."""
    for parent in parents:
        if isinstance(parent, ast.Try) and any(
            isinstance(handler.type, ast.Attribute) and handler.type.attr == "TimeoutExpired"
            for handler in parent.handlers
        ):
            return True
    return False


def _child_deadline_run_is_patched(parents):
    for parent in parents:
        if not isinstance(parent, ast.With):
            continue
        for item in parent.items:
            patch_call = item.context_expr
            if not isinstance(patch_call, ast.Call) or len(patch_call.args) < 2:
                continue
            owner, attribute = patch_call.args[:2]
            if (isinstance(attribute, ast.Constant) and attribute.value == "run"
                    and (isinstance(owner, ast.Name) and owner.id == "subprocess"
                         or isinstance(owner, ast.Attribute) and owner.attr == "subprocess")):
                return True
    return False


def _child_deadline_forwarding_calls(callback, bindings):
    keyword_parameter = callback.args.kwarg.arg if callback.args.kwarg else None
    if keyword_parameter is None:
        return []
    forwarding = []
    for call in _timing_ratchet_scope_nodes(callback):
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
            continue
        alias = bindings.get(call.func.id)
        if not (isinstance(alias, ast.Attribute) and isinstance(alias.value, ast.Name)
                and alias.value.id == "subprocess" and alias.attr == "run"):
            continue
        if any(keyword.arg is None and isinstance(keyword.value, ast.Name)
               and keyword.value.id == keyword_parameter for keyword in call.keywords):
            forwarding.append(call)
    return forwarding


def _child_deadline_source_run_is_short(source_function, test_call, source_globals,
                                        source_bindings, test_globals):
    bindings = {**source_globals, **test_globals,
                **_child_deadline_formal_bindings(source_function, test_call)}
    bindings.update(source_bindings)
    for product_call in _timing_ratchet_scope_nodes(source_function):
        if not isinstance(product_call, ast.Call) or not _child_deadline_is_process_call(product_call, set()):
            continue
        timeout = _child_deadline_timeout_argument(product_call)
        if timeout is None or not product_call.args:
            continue
        command = product_call.args[0]
        if not (isinstance(command, ast.List) and command.elts
                and isinstance(command.elts[0], ast.Constant)):
            continue
        value = _child_deadline_value(timeout, bindings)
        if value is not None and value < CHILD_DEADLINE_SHORT_SECONDS:
            return True
    return False


def _child_deadline_forwarded_lines(with_nodes, parents, test_globals, function_bindings,
                                    source_functions, source_globals, source_bindings):
    """A patched product run can still start a real child when its callback forwards kwargs."""
    lines = set()
    for with_node in with_nodes:
        for item in with_node.items:
            patch_call = item.context_expr
            if not isinstance(patch_call, ast.Call) or len(patch_call.args) < 2:
                continue
            callback_name = next((kw.value for kw in patch_call.keywords if kw.arg == "side_effect"), None)
            patched_owner, patched_attribute = patch_call.args[:2]
            if (not isinstance(callback_name, ast.Name) or not isinstance(patched_attribute, ast.Constant)
                    or patched_attribute.value != "run" or not isinstance(patched_owner, ast.Attribute)
                    or patched_owner.attr != "subprocess"):
                continue
            parent = parents.get(id(with_node))
            while parent is not None and not isinstance(parent, ast.FunctionDef):
                parent = parents.get(id(parent))
            if parent is None:
                continue
            parent_bindings = function_bindings[id(parent)]
            callbacks = [node for node in ast.walk(parent) if isinstance(node, ast.FunctionDef)
                         and node.name == callback_name.id]
            for callback in callbacks:
                forwarded_calls = _child_deadline_forwarding_calls(callback, parent_bindings)
                if not forwarded_calls:
                    continue
                for test_call in (node for body in with_node.body for node in ast.walk(body)
                                  if isinstance(node, ast.Call)):
                    source_function = source_functions.get(_shared_time_terminal_name(test_call.func))
                    if source_function is not None and _child_deadline_source_run_is_short(
                            source_function, test_call, source_globals,
                            source_bindings[id(source_function)], test_globals):
                        lines.update(call.lineno for call in forwarded_calls)
    return lines


def _child_deadline_direct_invocation_short(function, parameter, calls, parents, function_bindings,
                                            global_bindings):
    for invocation in (node for node in calls
                       if isinstance(node.func, ast.Name) and node.func.id == function.name):
        caller, cursor = None, invocation
        ancestors = []
        while id(cursor) in parents:
            cursor = parents[id(cursor)]
            ancestors.append(cursor)
            if isinstance(cursor, ast.FunctionDef):
                caller = cursor
                break
        if _child_deadline_run_is_patched(ancestors):
            continue
        bindings = function_bindings[id(caller)] if caller else global_bindings
        actual = _child_deadline_formal_bindings(function, invocation).get(parameter)
        if actual is not None:
            value = _child_deadline_value(actual, bindings)
            if value is not None and value < CHILD_DEADLINE_SHORT_SECONDS:
                return True
    return False


def _child_deadline_patched_callback_short(function, parameter_index, with_nodes, source_functions,
                                           source_bindings, global_bindings):
    for with_node in with_nodes:
        for item in with_node.items:
            patch_call = item.context_expr
            if not isinstance(patch_call, ast.Call) or len(patch_call.args) < 2:
                continue
            callback = next((kw.value for kw in patch_call.keywords if kw.arg == "side_effect"), None)
            if not isinstance(callback, ast.Name) or callback.id != function.name:
                continue
            patched_attribute = patch_call.args[1]
            if not isinstance(patched_attribute, ast.Constant):
                continue
            for test_call in (node for body in with_node.body for node in ast.walk(body)
                              if isinstance(node, ast.Call)):
                source_function = source_functions.get(_shared_time_terminal_name(test_call.func))
                if source_function is None:
                    continue
                bindings = {**global_bindings, **_child_deadline_formal_bindings(source_function, test_call),
                            **source_bindings[id(source_function)]}
                for product_call in (node for node in _timing_ratchet_scope_nodes(source_function)
                                     if isinstance(node, ast.Call)
                                     and _shared_time_terminal_name(node.func) == patched_attribute.value):
                    if len(product_call.args) <= parameter_index:
                        continue
                    value = _child_deadline_value(product_call.args[parameter_index], bindings)
                    if value is not None and value < CHILD_DEADLINE_SHORT_SECONDS:
                        return True
    return False


@cache
def _child_deadline_source_index(source_tree):
    source_nodes = list(ast.walk(source_tree))
    source_functions = {node.name: node for node in source_nodes if isinstance(node, ast.FunctionDef)}
    source_globals = _timing_ratchet_assignment_bindings(_timing_ratchet_scope_nodes(source_tree))
    source_bindings = {
        id(function): _timing_ratchet_assignment_bindings(_timing_ratchet_scope_nodes(function))
        for function in source_functions.values()
    }
    return source_functions, source_globals, source_bindings


def _child_deadline_raced_lines(tree, source_tree):
    """Follow literal deadlines to real run calls, including callbacks patched into product calls."""
    global_bindings = _timing_ratchet_assignment_bindings(_timing_ratchet_scope_nodes(tree))
    nodes = list(ast.walk(tree))
    functions = {node.name: node for node in nodes if isinstance(node, ast.FunctionDef)}
    calls = [node for node in nodes if isinstance(node, ast.Call)]
    with_nodes = [node for node in nodes if isinstance(node, ast.With)]
    source_functions, source_globals, source_bindings = _child_deadline_source_index(source_tree)
    parents = {id(child): node for node in nodes for child in ast.iter_child_nodes(node)}
    function_bindings = {
        id(function): {**global_bindings,
                       **_timing_ratchet_assignment_bindings(_timing_ratchet_scope_nodes(function))}
        for function in nodes if isinstance(function, ast.FunctionDef)
    }
    lines = set()
    for function in functions.values():
        bindings = function_bindings[id(function)]
        aliases = {name for name, value in bindings.items()
                   if isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name)
                   and value.value.id == "subprocess" and value.attr == "run"}
        for call in _timing_ratchet_scope_nodes(function):
            if not isinstance(call, ast.Call) or not _child_deadline_is_process_call(call, aliases):
                continue
            timeout = _child_deadline_timeout_argument(call)
            if timeout is None:
                continue
            ancestors, cursor = [], call
            while id(cursor) in parents and cursor is not function:
                cursor = parents[id(cursor)]
                ancestors.append(cursor)
            if _child_deadline_expected_timeout(call, ancestors) or _child_deadline_run_is_patched(ancestors):
                continue
            value = _child_deadline_value(timeout, bindings)
            if value is not None and value < CHILD_DEADLINE_SHORT_SECONDS:
                lines.add(call.lineno)
                continue
            parameters = [argument.arg for argument in function.args.args]
            if not isinstance(timeout, ast.Name) or timeout.id not in parameters:
                continue
            if (_child_deadline_direct_invocation_short(
                    function, timeout.id, calls, parents, function_bindings, global_bindings)
                    or _child_deadline_patched_callback_short(
                        function, parameters.index(timeout.id), with_nodes, source_functions,
                        source_bindings, global_bindings)):
                lines.add(call.lineno)
    return sorted(lines | _child_deadline_forwarded_lines(
        with_nodes, parents, global_bindings, function_bindings,
        source_functions, source_globals, source_bindings))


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


def test_child_deadline_flow_catches_constant_policy_and_callback():
    source = ast.parse('''
def install_fixture(policy):
    setup.refresh_package("python", policy["install_timeout_s"])
''')
    fixture = ast.parse('''
import subprocess
from unittest.mock import patch
SHORT = 3
POLICY = {"install_timeout_s": SHORT}
def direct():
    subprocess.run(["python"], timeout=SHORT)
def helper(python, timeout):
    subprocess.run([python], timeout=timeout)
def invoke():
    with patch.object(setup, "refresh_package", side_effect=helper):
        install_fixture(POLICY)
''')
    assert _child_deadline_raced_lines(fixture, source) == [7, 9]
    revised = ast.parse('''
import subprocess
from unittest.mock import patch
SHORT = product_default
POLICY = {"install_timeout_s": SHORT}
def direct():
    subprocess.run(["python"], timeout=SHORT)
def helper(python, timeout):
    subprocess.run([python], timeout=timeout)
def invoke():
    with patch.object(setup, "refresh_package", side_effect=helper):
        install_fixture(POLICY)
''')
    assert _child_deadline_raced_lines(revised, source) == []
    stand_in = ast.parse('''
import subprocess
from unittest.mock import patch
def test_stubbed_run():
    with patch.object(subprocess, "run", return_value=None):
        subprocess.run(["python"], timeout=3)
''')
    assert _child_deadline_raced_lines(stand_in, source) == []
    direct_helper = ast.parse('''
import subprocess
def helper(timeout):
    subprocess.run(["python"], timeout=timeout)
def test_helper():
    helper(3)
''')
    assert _child_deadline_raced_lines(direct_helper, source) == [4]


def test_child_deadline_flow_catches_forwarded_real_run():
    source = ast.parse('''
def build_wheel(settings):
    subprocess.run(["git", "archive"], timeout=settings["install_timeout_s"])
''')
    fixture = ast.parse('''
import subprocess
from unittest.mock import patch
POLICY = {"install_timeout_s": 3}
def test_build():
    real_run = subprocess.run
    def build(command, **options):
        return real_run(command, **options)
    with patch.object(product.subprocess, "run", side_effect=build):
        build_wheel(POLICY)
''')
    assert _child_deadline_raced_lines(fixture, source) == [8]


def test_child_deadline_source_tree_is_indexed_once_for_multiple_files():
    source = ast.parse('def install_fixture(policy):\n    subprocess.run([executable], timeout=policy)')
    fixture = ast.parse('def test_install():\n    install_fixture(policy)')
    original_walk = ast.walk
    source_walks = 0

    def count_source_walks(node):
        nonlocal source_walks
        if node is source:
            source_walks += 1
        return original_walk(node)

    ast.walk = count_source_walks
    try:
        assert _child_deadline_raced_lines(fixture, source) == []
        assert _child_deadline_raced_lines(ast.parse('def test_again():\n    install_fixture(other_policy)'), source) == []
    finally:
        ast.walk = original_walk
    assert source_walks == CHILD_DEADLINE_SOURCE_INDEX_WALKS


def test_no_raced_wallclock_timing_bounds():
    test_directory = Path(__file__).resolve().parent
    source_path = Path(distribution.__file__).resolve()
    source_tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    raced_lines, shared_time_lines, child_deadline_lines, unreviewed = {}, {}, {}, []
    for path in sorted(test_directory.glob(TIMING_RATCHET_TEST_GLOB)):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, UnicodeError) as error:
            unreviewed.append(f"{path.name}: {error}")
            continue
        raced_lines[path.name] = _timing_ratchet_raced_lines(tree)
        shared_time_lines[path.name] = _shared_time_patch_lines(tree)
        child_deadline_lines[path.name] = _child_deadline_raced_lines(tree, source_tree)
    problems = (_timing_ratchet_verdict("Raced wall-clock bounds", raced_lines, TIMING_RATCHET_ALLOWLIST)
                + _timing_ratchet_verdict("Shared time module patches", shared_time_lines, SHARED_TIME_PATCH_ALLOWLIST)
                + _timing_ratchet_verdict("Short real-child deadlines", child_deadline_lines, {}))
    assert not unreviewed, "\n".join(unreviewed)
    assert not problems, "\n".join(problems)


if __name__ == "__main__":
    test_shared_time_patch_forms_are_told_from_private_replacements()
    test_timing_ratchet_refuses_new_offenders_and_stale_entries()
    test_child_deadline_flow_catches_constant_policy_and_callback()
    test_child_deadline_flow_catches_forwarded_real_run()
    test_child_deadline_source_tree_is_indexed_once_for_multiple_files()
    test_no_raced_wallclock_timing_bounds()
