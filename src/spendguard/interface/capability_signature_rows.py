"""Derive and write signature parameter facts."""

import ast
import hashlib

from .capability_sqlite_values import capability_compiler_json
from .capability_ast_signature_extraction import capability_annotation_names, capability_annotation_resolve
from .capability_binding_resolution import capability_binding_record, capability_reference_is_plain

def capability_docstring_parameter_text(docstring, name):
    """Extract an explicitly named Google-style parameter field, if present."""
    if not docstring:
        return None
    in_arguments = False
    lines = docstring.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped in ("Args:", "Arguments:", "Parameters:"):
            in_arguments = True
            continue
        if in_arguments and line and not line[0].isspace():
            in_arguments = False
        if in_arguments and ":" in stripped:
            label, text = stripped.split(":", 1)
            label = label.split(" (", 1)[0]
            if label == name and text.strip():
                indentation = len(line) - len(line.lstrip())
                continuation = []
                for following in lines[index + 1:]:
                    if following.strip() and len(following) - len(following.lstrip()) <= indentation:
                        break
                    continuation.append(following.strip())
                return "\n".join([text.strip(), *continuation]).rstrip()
    return None





def capability_write_signature(connection, capability, binding_index, binding):
    module, qualified, resolved, failure = capability_binding_record(binding)
    rows = []
    docstring = None
    fingerprint = None
    if resolved is not None:
        function, docstring = resolved
        rows = capability_signature_parameters(function)
        return_annotation, _ = capability_annotation_resolve(function.returns, capability_annotation_names(function))
        fingerprint = hashlib.sha256(capability_compiler_json([rows, return_annotation]).encode()).hexdigest()
    # A signature may exist for an unreviewed binding; its rows are evidence,
    # not proof that the runtime exposes the same callable.
    connection.execute("INSERT INTO core_binding VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (capability.id, binding_index, binding.reference, module, qualified, binding.kind, int(failure is None), failure, fingerprint, docstring, int(capability_reference_is_plain(binding.reference))))
    registry_docs = {p.name: p.help for p in capability.parameters if p.help}
    for row in rows:
        connection.execute("INSERT INTO parameter_from_signature VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (capability.id, binding_index, *row))
        text = capability_docstring_parameter_text(docstring, row[0])
        source = "docstring" if text else "UNREVIEWED" if docstring else "registry" if registry_docs.get(row[0]) else "none"
        text = text or registry_docs.get(row[0])
        connection.execute("INSERT INTO parameter_doc VALUES (?, ?, ?, ?, ?)",
                           (capability.id, binding_index, row[0], source, text))
    return [binding.reference, fingerprint, docstring, failure]


def capability_signature_record(parameter, position, kind, default, names):
    """Extract facts from an unevaluated AST parameter and its default."""
    annotation, schema_type = capability_annotation_resolve(parameter.annotation, names)
    has_default = default is not None
    required = not has_default and kind not in ("VAR_POSITIONAL", "VAR_KEYWORD")
    expression = capability_compiler_json(ast.unparse(default)) if has_default else None
    return (parameter.arg, position, kind, annotation, schema_type, expression, int(has_default), int(required))


def capability_signature_parameters(function):
    """Return parameters in Python signature order with source defaults."""
    args = function.args
    positional = [*args.posonlyargs, *args.args]
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    entries = [(arg, "POSITIONAL_ONLY" if index < len(args.posonlyargs) else "POSITIONAL_OR_KEYWORD", default)
               for index, (arg, default) in enumerate(zip(positional, defaults))]
    if args.vararg:
        entries.append((args.vararg, "VAR_POSITIONAL", None))
    entries.extend((arg, "KEYWORD_ONLY", default) for arg, default in zip(args.kwonlyargs, args.kw_defaults))
    if args.kwarg:
        entries.append((args.kwarg, "VAR_KEYWORD", None))
    names = capability_annotation_names(function)
    return [capability_signature_record(arg, index, kind, default, names) for index, (arg, kind, default) in enumerate(entries)]
