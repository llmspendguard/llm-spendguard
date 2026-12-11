"""Conservatively identify common implementations from static source facts.

Runtime rebinding by another module (monkeypatching) is outside this static proof.
"""

import ast

from .capability_binding_resolution import (
    CAPABILITY_SOURCE_ROOT, capability_callable_identity, capability_classification_candidate,
    capability_surface_reference_kind,
)
from .capability_static_source_lookup import capability_static_lookup


def capability_adapter_callee(function):
    """Prove only a direct delegation with no computed arguments or other work."""
    # Returning a call is insufficient evidence on its own: a call that fails
    # argument binding never enters the target.  Similarly, constructing a
    # coroutine does not execute an async target.  Resolve the target from the
    # captured source, require compatible await semantics, and bind the entire
    # statically extracted signature before claiming a common implementation.
    # Any unresolved fact leaves the delegation unproven rather than clean.
    # CLI and MCP serialize the direct result; API returns it to its caller.
    # None of the three invokers awaits the binding, so an async adapter's
    # body (and therefore its core) is not entered by the surface.
    if isinstance(function, ast.AsyncFunctionDef):
        return None
    call, awaited = capability_adapter_return_call(function)
    if call is None or not capability_adapter_forwards_parameters(function, call):
        return None
    try:
        target = capability_static_lookup(function.capability_source_module, [call.func.id], set(), CAPABILITY_SOURCE_ROOT)
    except (OSError, SyntaxError, ValueError):
        return None
    if getattr(target, "capability_unreviewed_reason", None):
        return None
    if any(isinstance(node, (ast.Yield, ast.YieldFrom)) for node in ast.walk(target)):
        return None
    if isinstance(target, ast.AsyncFunctionDef) != awaited:
        return None
    if awaited and not isinstance(function, ast.AsyncFunctionDef):
        return None
    if not capability_adapter_call_binds(target, call):
        return None
    return capability_callable_identity(target)


def capability_adapter_return_call(function):
    """Accept only a returned direct call, optionally awaited."""
    body = function.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
        body = body[1:]
    if len(body) != 1 or not isinstance(body[0], ast.Return):
        return None, False
    result = body[0].value
    awaited = isinstance(result, ast.Await)
    call = result.value if awaited else result
    if not isinstance(call, ast.Call):
        return None, False
    if not isinstance(call.func, ast.Name):
        return None, False
    return call, awaited


def capability_adapter_call_binds(target, call):
    """Check the complete statically extracted callee signature without evaluating source."""
    from inspect import Parameter, Signature
    from .capability_signature_rows import capability_signature_parameters

    parameters = [Parameter(row[0], getattr(Parameter, row[2]),
                            default=None if row[6] else Parameter.empty)
                  for row in capability_signature_parameters(target)]
    try:
        Signature(parameters).bind(*([None] * len(call.args)),
                                   **{keyword.arg: None for keyword in call.keywords})
    except (TypeError, ValueError):
        return False
    return True


def capability_adapter_forwards_parameters(function, call):
    """Reject shadowed callees and argument expressions that can do work."""
    parameters = {arg.arg for arg in (*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs)}
    if function.args.vararg:
        parameters.add(function.args.vararg.arg)
    if function.args.kwarg:
        parameters.add(function.args.kwarg.arg)
    return (call.func.id not in parameters
            and all(capability_adapter_argument(arg, parameters) for arg in call.args)
            and all(keyword.arg is not None and capability_adapter_argument(keyword.value, parameters)
                    for keyword in call.keywords))


def capability_adapter_argument(argument, parameters):
    """Accept literal values and direct forwarding of the adapter's parameters."""
    return isinstance(argument, ast.Constant) or isinstance(argument, ast.Name) and argument.id in parameters


def capability_classify_core_bindings(bindings):
    """Return the class, core identity and all resolved or unresolved candidates."""
    candidates = []
    functions = {}
    for binding in bindings:
        identity, function, reason = capability_classification_candidate(binding)
        candidates.append((identity, reason))
        if identity is not None:
            functions[identity] = function
    if not candidates or any(identity is None for identity, _ in candidates):
        resolved = len(functions)
        kind = "UNREVIEWED_NONE" if not resolved else "UNREVIEWED_PARTIAL" if resolved == 1 else "UNREVIEWED_SPLIT"
        return kind, None, candidates
    if len(functions) == 1:
        return "SINGLE", next(iter(functions)), candidates
    calls = {identity: capability_adapter_callee(function) for identity, function in functions.items()}
    cores = [identity for identity in functions if all(other == identity or calls[other] == identity for other in functions)]
    if len(cores) == 1:
        return "ADAPTED", cores[0], candidates
    return "DIVERGENT", None, candidates


def capability_write_core_classifications(connection, capabilities, dispatch):
    """Persist every candidate and the conservative classification."""
    for capability in capabilities:
        bindings = capability_classification_bindings(capability, dispatch, connection)
        classification, core, candidates = capability_classify_core_bindings(bindings)
        identities = {identity for identity, _ in candidates if identity is not None}
        candidate = next(iter(identities)) if classification == "UNREVIEWED_PARTIAL" else None
        unresolved = sum(identity is None for identity, _ in candidates)
        connection.execute("INSERT INTO capability_core_classification VALUES (?, ?, ?, ?, ?)",
                           (capability.id, classification, core, candidate, unresolved))
        connection.executemany("INSERT INTO capability_core_candidate VALUES (?, ?, ?, ?)",
                               ((capability.id, index, identity, reason)
                                for index, (identity, reason) in enumerate(candidates)))


def capability_surface_references(capability, surface, dispatch):
    """Read the actual declared dispatch targets for a surface, preserving unknowns."""
    return [row[0] for row in dispatch.execute(
        'SELECT reference FROM capability_export_binding WHERE capability_id = ? AND surface = ?',
        (capability.id, surface.surface))]


def capability_surface_binding_kind(connection, capability, surface, dispatch):
    """Describe only relationships supported by binding and dispatch evidence."""
    import json
    references = capability_surface_references(capability, surface, dispatch)
    if not surface.present and not references:
        kind = 'absent-deliberate' if surface.absence_classification == 'DELIBERATE' and surface.reason else 'absent-undeclared'
        return kind, None, surface.reason or 'No declared reason for absence'
    if not references:
        return 'absent-undeclared', None, 'No surface binding declared'
    row = connection.execute('SELECT class, core_reference FROM capability_core_classification WHERE capability_id = ?',
                             (capability.id,)).fetchone()
    results = [capability_surface_reference_kind(reference, row[1], capability_adapter_callee)
               for reference in references]
    kinds = [kind for kind, _ in results]
    reasons = [reason for _, reason in results if reason]
    if row[0] in ('UNREVIEWED_PARTIAL', 'UNREVIEWED_SPLIT', 'UNREVIEWED_NONE'):
        reasons.extend(reason for (reason,) in connection.execute(
            'SELECT DISTINCT unresolved_reason FROM capability_core_candidate '
            'WHERE capability_id = ? AND unresolved_reason IS NOT NULL', (capability.id,)))
        return 'unreviewed', json.dumps(references), '; '.join(dict.fromkeys(reasons))
    kind = capability_combined_surface_kind(kinds)
    return kind, json.dumps(references), '; '.join(dict.fromkeys(reasons))


def capability_combined_surface_kind(kinds):
    """Keep a cell unreviewed if any of its exports cannot be resolved."""
    if 'unreviewed' in kinds:
        return 'unreviewed'
    return kinds[0] if kinds and len(set(kinds)) == 1 else 'distinct'


def capability_classification_bindings(capability, dispatch, connection):
    """Include declared core candidates and every present surface target."""
    from types import SimpleNamespace

    bindings = list(capability.core_bindings)
    raw_handlers = {row[0] for row in connection.execute(
        "SELECT reference FROM capability_raw_argument_bindings WHERE capability_id = ?", (capability.id,))}
    for surface in capability.surfaces:
        references = capability_surface_references(capability, surface, dispatch)
        if surface.present or references:
            references = references or [None]
            bindings.extend(SimpleNamespace(reference=ref, unreviewed_reason=(
                "UNREVIEWED: raw-argv CLI handler" if surface.surface == "CLI" and ref in raw_handlers else None))
                if ref else None for ref in references)
    return bindings




def capability_write_compiled_catalog(connection, capabilities, registry_rows, digest, sources):
    """Write declarations, core classifications and surface binding facts."""
    import json
    from .capability_ast_source_extraction import CAPABILITY_MCP_CONTRACT_RESOURCE
    from .capability_catalog_regeneration import capability_write_catalog_capabilities
    from .capability_cli_projection_models import capability_write_export_inventory

    capability_write_catalog_capabilities(connection, capabilities, registry_rows, digest)
    dispatch = capability_catalog_dispatch(sources)
    contracts = json.loads(next(content for name, content in sources if name == CAPABILITY_MCP_CONTRACT_RESOURCE))
    capability_write_export_inventory(connection, capabilities, dispatch, contracts)
    capability_write_core_classifications(connection, capabilities, connection)
    capability_write_surface_bindings(connection, capabilities, connection)
    connection.execute("UPDATE capability_core_classification SET unresolved_count = "
                       "(SELECT count(*) FROM capability_surface_binding s WHERE "
                       "s.capability_id = capability_core_classification.capability_id AND s.binding_kind = 'unreviewed')")


def capability_catalog_dispatch(sources):
    """Load the dispatch declarations already included in the catalog content key."""
    import json
    from .capability_ast_source_extraction import CAPABILITY_CLI_DISPATCH_RESOURCE

    return json.loads(next(content for name, content in sources if name == CAPABILITY_CLI_DISPATCH_RESOURCE))


def capability_write_surface_bindings(connection, capabilities, dispatch):
    """Record one cell per surface using the same dispatch inputs as the CLI."""
    for capability in capabilities:
        declared = {surface.surface: surface for surface in capability.surfaces}
        for name in ('CLI', 'API', 'MCP'):
            surface = declared.get(name)
            if surface is None:
                values = ('absent-undeclared', None, 'No surface declaration')
            else:
                values = capability_surface_binding_kind(connection, capability, surface, dispatch)
            connection.execute('INSERT INTO capability_surface_binding VALUES (?, ?, ?, ?, ?)',
                               (capability.id, name, *values))
