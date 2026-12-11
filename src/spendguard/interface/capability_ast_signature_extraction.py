"""Normalize AST annotations and extract signature parameter rows."""

import ast
import builtins
import typing

from .capability_annotation_canonicalization import capability_canonical_annotation

CAPABILITY_SIGNATURE_SCHEMA_TYPES = {"str": "string", "int": "integer", "float": "number", "bool": "boolean", "list": "array", "tuple": "array", "dict": "object"}
CAPABILITY_ANNOTATION_UNREVIEWED = "UNREVIEWED: "


def capability_annotation_statement_bindings(statement):
    """Collect syntactic module bindings without entering a function body."""
    if isinstance(statement, ast.ImportFrom) and statement.module in ("typing", "builtins") and not statement.level:
        return capability_annotation_typing_bindings(statement)
    if isinstance(statement, ast.ImportFrom):
        return capability_annotation_unknown_imports(statement)
    if isinstance(statement, ast.Import):
        return capability_annotation_import_bindings(statement)
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [(statement.name, None)]
    return capability_annotation_assigned_bindings(statement)


def capability_annotation_typing_bindings(statement):
    return [(alias.asname or alias.name, f"{statement.module}.{alias.name}") for alias in statement.names]


def capability_annotation_import_bindings(statement):
    return [(alias.asname or alias.name.split(".")[0], alias.name) for alias in statement.names]


def capability_annotation_unknown_imports(statement):
    return [(alias.asname or alias.name, None) for alias in statement.names]


def capability_annotation_assigned_bindings(statement):
    names = [(node.id, None) for node in ast.walk(statement)
             if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))]
    for node in ast.walk(statement):
        names.extend(capability_annotation_conditional_imports(node))
    return names


def capability_annotation_conditional_imports(node):
    if isinstance(node, ast.ImportFrom):
        return capability_annotation_unknown_imports(node)
    if isinstance(node, ast.Import):
        return [(name, None) for name, _ in capability_annotation_import_bindings(node)]
    return []


def capability_annotation_names(function):
    """Resolve only unambiguous builtin and typing names in the defining module."""
    names = {name: f"builtins.{name}" for name, value in vars(builtins).items() if isinstance(value, type)}
    names["builtins"] = "builtins"
    bindings = {}
    for statement in function.capability_source_tree.body:
        for name, value in capability_annotation_statement_bindings(statement):
            bindings.setdefault(name, []).append(value)
    return capability_annotation_name_table(names, bindings)


def capability_annotation_name_table(names, bindings):
    if "*" in bindings:
        return {}
    names.update({name: values[0] if len(values) == 1 else None for name, values in bindings.items()})
    return names


def capability_annotation_literal_node(node, names):
    """Identify a typing.Literal subscription without evaluating its contents."""
    if not isinstance(node, ast.Subscript):
        return False
    value = node.value
    if isinstance(value, ast.Name):
        return names.get(value.id) == "typing.Literal"
    return (isinstance(value, ast.Attribute) and value.attr == "Literal" and
            isinstance(value.value, ast.Name) and names.get(value.value.id) == "typing")


def capability_annotation_name_known(node, names):
    """Accept unambiguous builtins and existing typing exports."""
    resolved = names.get(node.id)
    if resolved is None:
        return False
    if resolved.startswith("builtins."):
        return hasattr(builtins, resolved.removeprefix("builtins."))
    if resolved in ("typing", "builtins"):
        return True
    return resolved.startswith("typing.") and hasattr(typing, resolved[7:])


def capability_annotation_attribute_known(node, names):
    """Accept attributes only on the known typing and builtins modules."""
    if not isinstance(node.value, ast.Name):
        return False
    module = names.get(node.value.id)
    if module not in ("typing", "builtins"):
        return False
    return hasattr(typing if module == "typing" else builtins, node.attr)


def capability_annotation_node_known(node, names, literal_strings):
    """Reject unsupported expressions and unknown names in annotations."""
    allowed = (ast.Name, ast.Attribute, ast.Subscript, ast.Tuple, ast.List, ast.BinOp,
               ast.BitOr, ast.Load, ast.Constant, ast.UnaryOp, ast.USub)
    if not isinstance(node, allowed):
        return False
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return id(node) in literal_strings
    if isinstance(node, ast.Name):
        return capability_annotation_name_known(node, names)
    if isinstance(node, ast.Attribute):
        return capability_annotation_attribute_known(node, names)
    return True


def capability_annotation_resolve(annotation, names):
    """Mark annotations whose names or expressions cannot be established statically."""
    if annotation is None:
        return None, None
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        try:
            annotation = ast.parse(annotation.value, mode="eval").body
        except SyntaxError:
            return CAPABILITY_ANNOTATION_UNREVIEWED + annotation.value, None
    return capability_annotation_resolved_expression(annotation, names)


def capability_annotation_literal_strings(annotation, names):
    return {id(part) for node in ast.walk(annotation) if capability_annotation_literal_node(node, names)
            for part in ast.walk(node.slice) if isinstance(part, ast.Constant)}


def capability_annotation_resolved_expression(annotation, names):
    text = ast.unparse(annotation)
    literal_strings = capability_annotation_literal_strings(annotation, names)
    if not all(capability_annotation_node_known(node, names, literal_strings) for node in ast.walk(annotation)):
        return CAPABILITY_ANNOTATION_UNREVIEWED + text, None
    annotation = capability_canonical_annotation(annotation, names)
    text = ast.unparse(annotation)
    base = ast.unparse(annotation.value) if isinstance(annotation, ast.Subscript) else text
    return text, CAPABILITY_SIGNATURE_SCHEMA_TYPES.get(base)
