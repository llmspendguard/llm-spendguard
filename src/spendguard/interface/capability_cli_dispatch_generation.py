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
    """Atomically publish streamed JSONL and report counts and any partial lifecycle state."""
    import json
    import os
    import tempfile
    from pathlib import Path
    from spendguard.store.call_corpus import BatchTerminalError
    from .capability_registry import CAPABILITIES, resolve_capability_callable

    capability = next(item for item in CAPABILITIES if item.semantic_id == EMBED_BATCH_COLLECT_CAPABILITY)
    (binding,) = capability.core_bindings
    collect = resolve_capability_callable(binding.reference)

    destination = Path(output_path)
    rows = 0
    partial = None
    descriptor, temporary = tempfile.mkstemp(dir=destination.parent, prefix=f".{destination.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            try:
                for custom_id, vector, info in collect(batch_id, intent=intent, model=model):
                    output.write(json.dumps({"custom_id": custom_id, "vector": vector, "info": info}) + "\n")
                    rows += 1
            except BatchTerminalError as error:
                if error.state not in {"expired", "cancelled"} or not error.output_available:
                    raise
                partial = {"state": error.state, "reason": error.reason, "yielded": error.yielded,
                           "failed": error.failed, "missing": error.missing}
        # Hard-link publication is atomic and fails rather than replacing a destination
        # created by a competing writer; the staging file is on the same filesystem.
        os.link(temporary, destination)
    finally:
        os.unlink(temporary)
    result = {"output_path": str(output_path), "rows": rows}
    if partial is not None:
        result.update(partial)
        result["message"] = "File holds only the completed rows of the batch."
    return result
