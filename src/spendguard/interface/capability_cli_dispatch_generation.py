"""Dispatch registered commands to existing owning callables lazily."""

import sys

EMBED_BATCH_COLLECT_CAPABILITY = 'embed_batch_collect'
EMBED_PARTIAL_NAME_PATTERN = '{name}.partial-{state}'
EMBED_UNKNOWN_RECONCILIATION_STATE = 'reconciliation-unknown'
EMBED_UNKNOWN_RECONCILIATION_ERROR = 'MISSING_UNKNOWN'
EMBED_INCOMPLETE_VENDOR_ERROR = 'VENDOR_FILE_INCOMPLETE'
EMBED_INCOMPLETE_VENDOR_STATE = 'vendor-file-incomplete'
EMBED_PARTIAL_MARKERS = {EMBED_UNKNOWN_RECONCILIATION_ERROR: EMBED_UNKNOWN_RECONCILIATION_STATE,
                         EMBED_INCOMPLETE_VENDOR_ERROR: EMBED_INCOMPLETE_VENDOR_STATE}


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
    """Dispatch collection publication lazily to the CLI implementation."""
    from spendguard.store.call_corpus import write_collected_embeddings_jsonl
    from .capability_registry import CAPABILITIES, resolve_capability_callable
    return write_collected_embeddings_jsonl(batch_id, output_path, intent=intent, model=model,
                                            capabilities=CAPABILITIES, resolver=resolve_capability_callable,
                                            capability_id=EMBED_BATCH_COLLECT_CAPABILITY,
                                            marker_states=EMBED_PARTIAL_MARKERS,
                                            partial_name_pattern=EMBED_PARTIAL_NAME_PATTERN)
