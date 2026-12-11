"""Reject module bindings whose identity can change at runtime."""

import ast

def capability_global_name_written(tree, name):
    """Find writes in function scopes that explicitly declare this name global."""
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        pending = list(function.body)
        nodes = []
        while pending:
            node = pending.pop()
            nodes.append(node)
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                pending.extend(ast.iter_child_nodes(node))
        if not any(isinstance(node, ast.Global) and name in node.names for node in nodes):
            continue
        if any(capability_global_write_node(node, name) for node in nodes):
            return True
    return False


def capability_global_write_node(node, name):
    """Recognize the syntactic forms that bind or delete a global name."""
    if isinstance(node, ast.Name):
        return node.id == name and isinstance(node.ctx, (ast.Store, ast.Del))
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name == name
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return any((alias.asname or alias.name.split('.')[0]) == name for alias in node.names)
    return False
