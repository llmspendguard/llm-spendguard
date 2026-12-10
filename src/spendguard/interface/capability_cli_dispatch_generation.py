"""Dispatch registered commands to existing owning callables lazily."""

import sys

EMBED_BATCH_COLLECT_CAPABILITY = 'embed_batch_collect'


def invoke_registered_cli_command(command, rest, argv, *, handler_kwargs=None):
    """Preserve each registered handler's legacy argument and exit contract."""
    from .capability_registry import CLI_COMMAND_BINDINGS, resolve_capability_callable

    binding = CLI_COMMAND_BINDINGS.get(command)
    if binding is None:
        from .capability_cli_callable_generation import invoke_callable_cli_command

        return invoke_callable_cli_command(command, rest)
    handler = resolve_capability_callable(binding.handler_ref)
    if binding.legacy_argv_prefix is not None:
        sys.argv = [binding.legacy_argv_prefix] + rest
    arguments = {
        'rest': ((rest,), handler_kwargs or {}),
        'none': ((), {}),
        'command_prefix': (([command] + rest,), {}),
        'context': ((rest, command, argv), {}),
    }
    if binding.invocation_policy not in arguments:
        raise ValueError(f'Unknown CLI invocation policy: {binding.invocation_policy}')
    positional, keywords = arguments[binding.invocation_policy]
    return True, handler(*positional, **keywords)


def write_embed_batch_jsonl(batch_id, output_path, *, intent, model=None):
    """Stream embedding batch rows to a new JSONL file and return the row count."""
    import json
    from .capability_registry import CAPABILITIES, resolve_capability_callable

    capability = next(item for item in CAPABILITIES if item.semantic_id == EMBED_BATCH_COLLECT_CAPABILITY)
    (binding,) = capability.core_bindings
    collect = resolve_capability_callable(binding.reference)

    # A batch can be larger than memory. Write each result before requesting
    # the next, including per-row errors and anomalies in the same format.
    # Exclusive creation protects an existing caller-selected destination.
    rows = 0
    with open(output_path, "x", encoding="utf-8") as output:
        for custom_id, vector, info in collect(batch_id, intent=intent, model=model):
            output.write(json.dumps({"custom_id": custom_id, "vector": vector, "info": info}) + "\n")
            rows += 1
    return {"output_path": str(output_path), "rows": rows}
