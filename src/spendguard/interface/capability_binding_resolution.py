"""Resolve callable references using repository source without executing it."""

import ast
from functools import lru_cache
from pathlib import Path

from .capability_source_location import capability_module_source
from .capability_static_source_lookup import capability_attribute_parts, capability_static_lookup

CAPABILITY_CACHE_SNAPSHOT = False

CAPABILITY_SOURCE_ROOT = Path(__file__).resolve().parents[2]


def capability_reference_is_plain(reference):
    """Classify only the syntax of a module-qualified object reference."""
    parts = reference.split(":")
    return (len(parts) == 2 or "." in reference) and len(parts) <= 2 and all(
        part and all(component.isidentifier() for component in part.split(".")) for part in parts
    )



def capability_binding_record(binding):
    """Resolve a binding exclusively from syntactic source declarations."""
    resolver = capability_resolve_reference if CAPABILITY_CACHE_SNAPSHOT else capability_resolve_reference.__wrapped__
    return resolver(binding.reference)


@lru_cache(maxsize=None)
def capability_resolve_reference(reference):
    """Reuse the extracted binding evidence within a compiler process."""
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



def capability_callable_identity(function):
    """Name the defining declaration reached through static aliases."""
    return f"{function.capability_source_module}:{function.capability_source_qualified}"


def capability_surface_reference_kind(reference, core, adapter_callee):
    """Resolve a surface target against its core using the supplied adapter proof."""
    from types import SimpleNamespace

    # A missing or ambiguous target must retain its reason; neither can
    # establish whether the surface reaches the declared implementation.
    if reference is None:
        return 'unreviewed', 'UNREVIEWED: surface dispatch target not statically declared'
    _, _, result, failure = capability_binding_record(SimpleNamespace(reference=reference))
    if failure or result is None:
        return 'unreviewed', failure or 'UNREVIEWED: surface target unresolved'
    function = result[0]
    if not core:
        return 'distinct', ''
    if capability_callable_identity(function) == core:
        return 'core', ''
    if adapter_callee(function) == core:
        return 'adapter-of-core', ''
    return 'distinct', ''


def capability_classification_candidate(binding):
    """Resolve a candidate, preserving an explicit unresolved surface target."""
    if binding is None:
        return None, None, "UNREVIEWED: surface dispatch target not statically declared"
    if getattr(binding, "unreviewed_reason", None):
        return None, None, binding.unreviewed_reason
    _, _, result, reason = capability_binding_record(binding)
    if result is None or reason is not None:
        return None, None, reason
    return capability_callable_identity(result[0]), result[0], None
