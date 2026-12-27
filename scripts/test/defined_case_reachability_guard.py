"""Statically check that direct script paths reference their defined cases.

The repository's fixture bridge collects test functions, not assertion helpers or
classes: tests/_pytest_fixture_bridge.py:110-111,125. Inline namespace loops are
also used, e.g. tests/test_abandoned_calls_do_not_bill_invisibly.py:90-92.
"""
import ast
from pathlib import Path

CASE_FUNCTION_PREFIX = "test_"
ASSERT_FUNCTION_PREFIX = "assert_"
CASE_CLASS_PREFIX = "Test"
TEST_FILE_PATTERN = "test_*.py"
# Collector name -> collection evidence. These collectors only run functions.
NAMESPACE_COLLECTORS = {"run_pytest_style": "tests/_pytest_fixture_bridge.py:110-111,125"}
# Direct pytest invocation collects the named file's test functions and classes.
FILE_COLLECTORS = {"pytest": "tests/test_catalog_gateway_integrity.py:485"}
# (relative test path, case name, reviewed reason)
REACHABILITY_EXEMPTIONS = (
    ("test_runner.py", "test_script", "pytest suite orchestrator requires parametrized fixtures"),
    ("test_runner.py", "test_runner_subprocess_scratch_has_no_net_growth", "pytest runner fixture and subprocess orchestration"),
    ("test_runner.py", "test_session_temp_leak_guard_rejects_deliberate_directory", "pytest runner fixture"),
    ("test_runner.py", "test_runner_timeout_reaps_pipe_holding_descendant", "pytest parametrization and tmp_path fixture"),
    ("test_runner.py", "test_runner_rejects_conflicting_inherited_coverage_config", "pytest parametrization and fixtures"),
    ("test_runner.py", "test_runner_rejects_recorder_with_wrong_active_coverage_config", "pytest fixtures"),
)


def _reachability_nodes_without_definitions(nodes):
    """Walk executable code without entering unreferenced function/class bodies."""
    pending = list(nodes)
    bound_lambdas = set()
    while pending:
        node = pending.pop()
        yield node
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and isinstance(node.value, ast.Lambda):
            bound_lambdas.add(id(node.value))
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            comparison = node.test
            if (isinstance(comparison.left, ast.Name) and comparison.left.id == "__name__"
                    and len(comparison.ops) == len(comparison.comparators) == 1
                    and isinstance(comparison.comparators[0], ast.Constant)
                    and comparison.comparators[0].value == "__main__"):
                if isinstance(comparison.ops[0], ast.Eq):
                    pending.extend(node.body)
                    continue
                if isinstance(comparison.ops[0], ast.NotEq):
                    pending.extend(node.orelse)
                    continue
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and (
                not isinstance(node, ast.Lambda) or id(node) not in bound_lambdas):
            pending.extend(ast.iter_child_nodes(node))


def _reachability_namespace_expression(node):
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return node.func.id in {"globals", "vars"} and not node.args and not node.keywords
    return (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name) and node.value.value.id == "sys"
            and node.value.attr == "modules" and isinstance(node.slice, ast.Name)
            and node.slice.id == "__name__")


def _reachability_loop_names(target):
    return {item.id for item in ast.walk(target) if isinstance(item, ast.Name)}


def _reachability_inline_collector(nodes):
    """Recognize the repository's direct namespace loop and collected-list loop."""
    lists = set()
    for node in nodes:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.ListComp):
            continue
        comp = node.value
        if (len(comp.generators) == 1 and isinstance(comp.elt, ast.Name)
                and _reachability_namespace_pair(comp.generators[0].target, comp.generators[0].iter,
                                                 comp.generators[0].ifs, comp.elt.id)):
            lists.update(name.id for target in node.targets for name in ast.walk(target)
                         if isinstance(name, ast.Name))
    for node in nodes:
        if not isinstance(node, ast.For):
            continue
        subtree = list(ast.walk(node))
        list_iteration = isinstance(node.iter, ast.Name) and node.iter.id in lists
        called_names = {item.func.id for item in subtree if isinstance(item, ast.Call)
                        and isinstance(item.func, ast.Name)}
        if list_iteration and _reachability_loop_names(node.target) & called_names:
            return True
        for condition in node.body:
            if isinstance(condition, ast.If):
                guarded_calls = {item.func.id for statement in condition.body for item in ast.walk(statement)
                                 if isinstance(item, ast.Call) and isinstance(item.func, ast.Name)}
                if any(_reachability_namespace_pair(node.target, node.iter, [condition.test], called)
                       for called in guarded_calls):
                    return True
    return False


def _reachability_namespace_pair(target, iterable, conditions, value_name):
    """Match the repository's name/value namespace iteration and its case-name filter."""
    if not isinstance(target, (ast.Tuple, ast.List)) or len(target.elts) != 2:
        return False
    name, value = target.elts
    if not isinstance(name, ast.Name) or not isinstance(value, ast.Name) or value.id != value_name:
        return False
    if (isinstance(iterable, ast.Call) and isinstance(iterable.func, ast.Name)
            and iterable.func.id == "sorted" and len(iterable.args) == 1 and not iterable.keywords):
        iterable = iterable.args[0]
    if not (isinstance(iterable, ast.Call) and not iterable.args and not iterable.keywords
            and isinstance(iterable.func, ast.Attribute) and iterable.func.attr == "items"
            and _reachability_namespace_expression(iterable.func.value)):
        return False
    return any(isinstance(part, ast.Call) and isinstance(part.func, ast.Attribute)
               and isinstance(part.func.value, ast.Name) and part.func.value.id == name.id
               and part.func.attr == "startswith" and len(part.args) == 1
               and isinstance(part.args[0], ast.Constant) and part.args[0].value == CASE_FUNCTION_PREFIX
               for condition in conditions for part in _reachability_required_conditions(condition))


def _reachability_required_conditions(condition):
    if isinstance(condition, ast.BoolOp) and isinstance(condition.op, ast.And):
        return [part for value in condition.values for part in _reachability_required_conditions(value)]
    return [condition]


def _reachability_collections(nodes):
    """Find known namespace runners and explicit inline namespace iteration."""
    function_collector = _reachability_inline_collector(nodes)
    class_collector = False
    for node in nodes:
        if isinstance(node, ast.Call):
            if (isinstance(node.func, ast.Attribute) and node.func.attr == "main"
                    and isinstance(node.func.value, ast.Name) and node.func.value.id in FILE_COLLECTORS
                    and node.args and isinstance(node.args[0], (ast.List, ast.Tuple))
                    and any(isinstance(item, ast.Name) and item.id == "__file__"
                            for item in node.args[0].elts)):
                function_collector = class_collector = True
            if (isinstance(node.func, ast.Attribute) and node.func.attr == "main"
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "unittest"
                    and not node.args
                    and all(keyword.arg != "module" or (
                        isinstance(keyword.value, ast.Constant) and keyword.value.value == "__main__"
                    ) for keyword in node.keywords)):
                class_collector = True
            if (isinstance(node.func, ast.Name) and node.func.id in NAMESPACE_COLLECTORS
                    and any(_reachability_namespace_expression(arg) for arg in node.args)):
                function_collector = True
    return function_collector, class_collector


def defined_case_reachability_failures(test_directory):
    """Return file-to-case mapping for definitions absent from direct-run paths."""
    root = Path(test_directory)
    failures = {}
    for path in sorted(root.glob(TEST_FILE_PATTERN)):
        tree = ast.parse(path.read_text(), filename=str(path))
        functions = {node.name: node for node in tree.body
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        cases = {name for name in functions if name.startswith((CASE_FUNCTION_PREFIX, ASSERT_FUNCTION_PREFIX))}
        classes = {node.name for node in tree.body
                   if isinstance(node, ast.ClassDef) and node.name.startswith(CASE_CLASS_PREFIX)}
        reached = set()
        pending = [[node for node in tree.body if not isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]]
        visited_functions = set()
        visited_nested = set()
        functions_collected = classes_collected = False
        while pending:
            nodes = list(_reachability_nodes_without_definitions(pending.pop()))
            function_collector, class_collector = _reachability_collections(nodes)
            functions_collected |= function_collector
            classes_collected |= class_collector
            references = {node.id for node in nodes if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
            nested = {node.name: node for node in nodes
                      if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
            for node in nodes:
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Lambda):
                    nested.update({target.id: node.value for target in node.targets
                                   if isinstance(target, ast.Name)})
                if isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and isinstance(
                        node.value, ast.Lambda) and isinstance(node.target, ast.Name):
                    nested[node.target.id] = node.value
            if function_collector:
                references.update(name for name in cases if name.startswith(CASE_FUNCTION_PREFIX))
            reached.update((references - nested.keys()) & cases)
            for name in references & nested.keys():
                definition = nested[name]
                if id(definition) not in visited_nested:
                    visited_nested.add(id(definition))
                    pending.append(definition.body if isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef))
                                   else [definition.body])
            for name in references & functions.keys() - nested.keys() - visited_functions:
                visited_functions.add(name)
                pending.append(functions[name].body)
        if functions_collected:
            reached.update(name for name in cases if name.startswith(CASE_FUNCTION_PREFIX))
        if classes_collected:
            reached.update(classes)
        exempt = {name for filename, name, reason in REACHABILITY_EXEMPTIONS
                  if filename == path.name and reason}
        missing = sorted((cases | classes) - reached - exempt)
        if missing:
            failures[path] = missing
    return failures
