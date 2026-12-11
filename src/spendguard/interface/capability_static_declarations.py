"""Find source declarations and reject ambiguous callable shapes."""

import ast
from functools import lru_cache

def capability_source_last_declaration(tree, name, module, before_line=None):
    """Find a unique declaration, optionally at an alias assignment point."""
    matches = []
    for node in tree.body:
        if before_line is not None and node.lineno >= before_line:
            continue
        if capability_conditional_rebinds(node, name):
            raise ValueError(f"multiple bindings or conditional binding (rebound): {module}:{name}")
        capability_reject_ambiguous_import(node, name, module)
        matches.extend(capability_declarations_for_name(node, name))
    if not matches:
        raise ValueError(f"static export unavailable or dynamic: {module}:{name}")
    if len(matches) != 1:
        raise ValueError(f"multiple bindings: {module}:{name}")
    return matches[-1]


def capability_declarations_for_name(node, name):
    """List the bindings contributed by a single unconditional statement."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
        return [node]
    if isinstance(node, ast.ImportFrom):
        return [(node, alias) for alias in node.names if (alias.asname or alias.name) == name]
    if isinstance(node, (ast.Assign, ast.AnnAssign)) and capability_source_assigns_name(node, name):
        return [node]
    return []


def capability_reject_ambiguous_import(node, name, module):
    """Reject module and wildcard imports that can obscure a source binding."""
    if isinstance(node, ast.Import) and any((alias.asname or alias.name.split(".")[0]) == name for alias in node.names):
        raise ValueError(f"module import binding requires review: {module}:{name}")
    if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
        raise ValueError(f"wildcard import binding requires review: {module}:{name}")


def capability_source_callable_node(node, remaining, module, qualified):
    """Reject callables whose runtime shape cannot be established statically."""
    if isinstance(node, ast.ClassDef):
        if not remaining:
            raise ValueError(f"class callable requires runtime signature: {module}:{qualified[0]}")
        if len(remaining) != 1:
            raise ValueError(f"static class member unavailable: {module}:{'.'.join(qualified)}")
        members = [item for item in node.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and item.name == remaining[0]]
        if len(members) != 1:
            raise ValueError("class member: runtime identity not established")
        node = members[0]
        node.capability_unreviewed_reason = "UNREVIEWED: class member: runtime identity not established"
    elif remaining:
        raise ValueError(f"function attribute requires runtime resolution: {module}:{qualified[0]}")
    if node.decorator_list and not getattr(node, "capability_unreviewed_reason", None):
        decorators = ", ".join(ast.unparse(item) for item in node.decorator_list)
        raise ValueError(f"decorated callable requires review: {decorators}")
    return node


def capability_review_class_binding(tree, declaration, remaining, module):
    """Require a unique, unaliased class without an explicit or dynamic metaclass.

    A class body describes the resulting member only if later module statements
    cannot modify that class through another name. Inspect assignment values in
    module control-flow blocks as well as direct statements. Nested scopes are
    intentionally excluded because they are not module-scope assignments.

    The full module is checked even when the declaration was reached through a
    prior alias: a subsequent binding can invalidate a member on the same class.
    Class decorators are rejected by the callable-node validation that follows.
    """
    if not isinstance(declaration, ast.ClassDef) or not remaining:
        return
    if any(keyword.arg == "metaclass" or keyword.arg is None for keyword in declaration.keywords):
        raise ValueError(f"class metaclass requires review: {module}:{declaration.name}")
    capability_source_last_declaration(tree, declaration.name, module)
    pending = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value:
            if any(isinstance(part, ast.Name) and isinstance(part.ctx, ast.Load)
                   and part.id == declaration.name for part in ast.walk(node.value)):
                raise ValueError(f"class alias requires review: {module}:{declaration.name}")
        pending.extend(ast.iter_child_nodes(node))


def capability_source_assigns_name(node, name):
    """Check whether an assignment declares the requested exact identifier."""
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return any(isinstance(part, ast.Name) and isinstance(part.ctx, ast.Store) and part.id == name
               for target in targets for part in ast.walk(target))


def capability_conditional_rebinds(statement, name):
    """Find ambiguous writes in control flow, excluding nested lexical scopes."""
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)):
        return False
    if isinstance(statement, (ast.Assign, ast.AnnAssign)):
        pending = [statement.value] if statement.value else []
    else:
        pending = list(ast.iter_child_nodes(statement))
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == name:
                return True
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)) and node.id == name:
            return True
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if any((alias.asname or alias.name.split(".")[0]) in (name, "*") for alias in node.names):
                return True
            continue
        pending.extend(ast.iter_child_nodes(node))
    return False


def capability_member_rebound(tree, qualified):
    """Find module-scope writes to the exact requested class member."""
    if len(qualified) != 2:
        return False
    pending = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if (isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del))
                and isinstance(node.value, ast.Name) and [node.value.id, node.attr] == qualified):
            return True
        pending.extend(ast.iter_child_nodes(node))
    return False


def capability_namespace_self_reference(node, module, sys_names, self_names):
    """Recognize syntactic references to this module or its namespace."""
    if isinstance(node, ast.Name):
        return node.id in self_names
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return capability_namespace_call_reference(node, module, sys_names, self_names)
    if isinstance(node, ast.Attribute) and node.attr == '__dict__':
        return capability_namespace_self_reference(node.value, module, sys_names, self_names)
    if not isinstance(node, ast.Subscript) or not isinstance(node.value, ast.Attribute):
        return False
    return capability_namespace_module_index(node, module, sys_names)


def capability_namespace_call_reference(node, module, sys_names, self_names):
    """Recognize namespace dictionaries returned by builtins."""
    if node.keywords:
        return False
    if node.func.id in {'globals', 'vars'} and not node.args:
        return True
    return (node.func.id == 'vars' and len(node.args) == 1
            and capability_namespace_self_reference(node.args[0], module, sys_names, self_names))


def capability_namespace_module_index(node, module, sys_names):
    """Recognize a reference to this module in sys.modules."""
    owner = node.value
    return (owner.attr == 'modules' and isinstance(owner.value, ast.Name)
            and owner.value.id in sys_names
            and (isinstance(node.slice, ast.Name) and node.slice.id == '__name__'
                 or isinstance(node.slice, ast.Constant) and node.slice.value == module))


@lru_cache(maxsize=None)
def capability_dynamic_namespace(tree, module):
    """Detect syntax that can mutate the current module's runtime namespace."""
    # The source can assign through globals, vars, or its own module object.
    # Inspect all scopes because a later call may execute a nested mutation.
    # Treat dynamic execution as unknown: the string can construct bindings.
    # Track imported aliases of sys and explicit aliases of the module object.
    # These facts only identify constructs; no source code is executed here.
    nodes = list(ast.walk(tree))
    sys_names = {alias.asname or alias.name for node in nodes if isinstance(node, ast.Import)
                 for alias in node.names if alias.name == 'sys'}
    self_names = {alias.asname or alias.name for node in nodes if isinstance(node, ast.Import)
                  for alias in node.names if alias.name == module}
    capability_namespace_aliases(nodes, module, sys_names, self_names)
    return any(capability_namespace_mutation(node, module, sys_names, self_names) for node in nodes)


def capability_namespace_aliases(nodes, module, sys_names, self_names):
    """Follow syntactic aliases of the module or namespace to a fixed point."""
    # Aliases can themselves be assigned to other names later in the source.
    # Iterate until every syntactically reachable alias has been discovered.
    assignments = [node for node in nodes if isinstance(node, (ast.Assign, ast.AnnAssign))]
    while True:
        prior = len(self_names)
        for node in assignments:
            if node.value and capability_namespace_self_reference(node.value, module, sys_names, self_names):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                self_names.update(target.id for target in targets if isinstance(target, ast.Name))
        if len(self_names) == prior:
            break


def capability_namespace_mutation(node, module, sys_names, self_names):
    """Recognize dynamic execution, module setattr, and namespace item writes."""
    # Dictionary mutators and item assignments both change name resolution.
    # Attribute writes and setattr can change the module object directly.
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id in {'exec', 'eval'}:
            return True
        if node.func.id in {'setattr', 'delattr'} and node.args:
            return capability_namespace_self_reference(node.args[0], module, sys_names, self_names)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr in {'update', 'clear', 'pop', 'popitem', 'setdefault', '__setitem__', '__delitem__'}:
            return capability_namespace_self_reference(node.func.value, module, sys_names, self_names)
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return capability_namespace_self_reference(node.value, module, sys_names, self_names)
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return capability_namespace_self_reference(node.value, module, sys_names, self_names)
    return False
