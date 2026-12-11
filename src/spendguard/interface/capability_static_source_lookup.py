"""Follow syntactic imports and aliases to source callable definitions."""

import ast
from functools import lru_cache

from .capability_source_location import capability_legacy_module_map, capability_module_source
from .capability_static_declarations import (
    capability_source_last_declaration, capability_source_callable_node, capability_dynamic_namespace,
)

from .capability_rebinding_analysis import capability_global_name_written

CAPABILITY_CACHE_STATIC_SNAPSHOT = False


def capability_attribute_parts(expression):
    """Extract the components of a syntactic name or attribute chain."""
    parts = []
    while isinstance(expression, ast.Attribute):
        parts.append(expression.attr)
        expression = expression.value
    if not isinstance(expression, ast.Name):
        return None
    return [expression.id, *reversed(parts)]


def capability_import_target(module, is_package, statement):
    """Compute an absolute module name for a static from-import."""
    if not statement.level:
        return statement.module or ""
    parent = module.split(".") if is_package else module.split(".")[:-1]
    remove = statement.level - 1
    if remove > len(parent):
        raise ValueError("relative import escapes source root")
    base = parent[:len(parent) - remove] if remove else parent
    return ".".join([*base, *([statement.module] if statement.module else [])])


@lru_cache(maxsize=None)
def capability_parse_static_source(path):
    """Parse each immutable snapshot source once."""
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def capability_checked_source_tree(path, module):
    """Read a module and reject dynamic namespace mutation."""
    parse = capability_parse_static_source if CAPABILITY_CACHE_STATIC_SNAPSHOT else capability_parse_static_source.__wrapped__
    check = capability_dynamic_namespace if CAPABILITY_CACHE_STATIC_SNAPSHOT else capability_dynamic_namespace.__wrapped__
    tree = parse(path)
    if check(tree, module):
        raise ValueError("dynamic_namespace")
    return tree


def capability_static_lookup(module, qualified, seen, source_root, before_line=None):
    """Follow definitions, static imports and assignment aliases to a function.

    The lookup uses source syntax only, so importing a target module cannot run
    its code. A visited set prevents cycles across imports and assignment chains.
    The assignment line bounds the lookup of its right-hand side, preserving the
    binding that existed when the alias was created. Class members receive an
    additional whole-module check before their signature can be considered safe.
    """
    module = capability_legacy_module_map(source_root).get(module, module)
    key = (module, tuple(qualified), before_line)
    if key in seen:
        raise ValueError("cyclic static alias")
    seen.add(key)
    path, is_package = capability_module_source(module, source_root)
    if path is None:
        raise ValueError(f"source module unavailable: {module}")
    tree = capability_checked_source_tree(path, module)
    name, *remaining = qualified
    if capability_global_name_written(tree, name):
        raise ValueError('dynamic_namespace')
    node = capability_source_last_declaration(tree, name, module, before_line)
    if isinstance(node, tuple):
        statement, alias = node
        return capability_static_lookup(capability_import_target(module, is_package, statement), [alias.name, *remaining], seen, source_root)
    if isinstance(node, (ast.Assign, ast.AnnAssign)):
        parts = capability_attribute_parts(node.value) if node.value else None
        if not parts:
            raise ValueError(f"runtime-created or unsupported alias: {module}:{name}")
        return capability_static_lookup(module, [*parts, *remaining], seen, source_root, node.lineno)
    function = capability_source_callable_node(node, remaining, module, qualified)
    function.capability_source_tree = tree
    function.capability_source_module = module
    function.capability_source_qualified = ".".join(qualified)
    return function
