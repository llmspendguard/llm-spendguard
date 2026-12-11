"""Resolve callable references using repository source without executing it."""

import ast
from pathlib import Path

from .capability_source_location import capability_module_source
from .capability_static_source_lookup import capability_attribute_parts, capability_static_lookup

CAPABILITY_SOURCE_ROOT = Path(__file__).resolve().parents[2]


def capability_reference_is_plain(reference):
    """Classify only the syntax of a module-qualified object reference."""
    parts = reference.split(":")
    return (len(parts) == 2 or "." in reference) and len(parts) <= 2 and all(
        part and all(component.isidentifier() for component in part.split(".")) for part in parts
    )



def capability_binding_record(binding):
    """Resolve a binding exclusively from syntactic source declarations."""
    reference = binding.reference
    module, separator, qualified = reference.partition(":")
    try:
        if separator:
            components = qualified.split(".")
        else:
            expression = ast.parse(reference, mode="eval").body
            if isinstance(expression, ast.Call):
                raise ValueError("call expression requires runtime resolution")
            parts = capability_attribute_parts(expression)
            if not parts:
                raise ValueError("reference is not a dotted callable")
            for index in range(len(parts) - 1, 0, -1):
                candidate = ".".join(parts[:index])
                if capability_module_source(candidate, CAPABILITY_SOURCE_ROOT)[0] is not None:
                    module, components = candidate, parts[index:]
                    break
            else:
                raise ValueError("source module prefix unavailable")
            qualified = ".".join(components)
        function = capability_static_lookup(module, components, set(), CAPABILITY_SOURCE_ROOT)
        # A class body's syntax supplies useful parameters even though the
        # runtime member may have been replaced by a metaclass or base class.
        reason = getattr(function, "capability_unreviewed_reason", None)
        return module, qualified, (function, ast.get_docstring(function)), reason
    except (OSError, SyntaxError, ValueError) as exc:
        return module, qualified, None, f"UNREVIEWED: {exc}"

