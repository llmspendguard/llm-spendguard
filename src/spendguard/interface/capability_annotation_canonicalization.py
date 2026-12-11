"""Canonicalize statically resolved annotation names without evaluation."""

import ast
import copy


def capability_canonical_annotation(annotation, names):
    """Return a normalized copy, preserving the source AST."""
    return CapabilityAnnotationCanonicalizer(names).visit(copy.deepcopy(annotation))


class CapabilityAnnotationCanonicalizer(ast.NodeTransformer):
    """Normalize known imported names while retaining ordinary builtin spelling."""

    def __init__(self, names):
        self.names = names

    def visit_Name(self, node):
        resolved = self.names.get(node.id)
        if resolved and resolved.startswith("builtins.") and resolved != "builtins.object":
            resolved = resolved.removeprefix("builtins.")
        if resolved and (resolved.startswith("typing.") or resolved == "builtins.object"
                         or resolved in ("typing", "builtins") or resolved != node.id):
            return ast.copy_location(ast.parse(resolved, mode="eval").body, node)
        return node
