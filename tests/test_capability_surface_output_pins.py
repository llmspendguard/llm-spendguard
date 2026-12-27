"""Freeze complete generated surface projections at the baseline commit."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-surface-output-pins-", enabled=__name__ == "__main__")
import argparse
from dataclasses import asdict, is_dataclass
from functools import partial
import hashlib
import inspect
import json
from pathlib import Path
import sys
from types import MappingProxyType, UnionType
from typing import Union, get_args, get_origin

PIN_PATH = Path(__file__).parent / 'fixtures' / 'capability_surface_digests_e7bfc413.json'
EDITABLE_CATALOGUE_RESOURCE = 'capability_catalog_editable.sqlite3'


class PinnedOptionalAnnotation:
    def __init__(self, item):
        self.item = item

    def __repr__(self):
        return f'Optional[{inspect.formatannotation(self.item)}]'


def canonicalize_capability_pin_signature(signature):
    """Render declared optional annotations identically across Python minors."""
    def normalize_annotation(annotation):
        if get_origin(annotation) in (Union, UnionType):
            members = get_args(annotation)
            if len(members) == 2 and type(None) in members:
                return PinnedOptionalAnnotation(next(member for member in members if member is not type(None)))
        return annotation

    parameters = [parameter.replace(annotation=normalize_annotation(parameter.annotation))
                  for parameter in signature.parameters.values()]
    return str(signature.replace(parameters=parameters,
                                 return_annotation=normalize_annotation(signature.return_annotation)))


def normalize_pinned_default(value):
    """Preserve nested defaults without process-specific callable addresses."""
    if isinstance(value, partial):
        return {'partial': normalize_pinned_default(value.func),
                'args': normalize_pinned_default(value.args),
                'keywords': normalize_pinned_default(value.keywords)}
    if callable(value):
        return {'callable': [value.__module__, value.__qualname__]}
    if is_dataclass(value) and not isinstance(value, type):
        return normalize_pinned_default(asdict(value))
    if isinstance(value, (dict, MappingProxyType)):
        return {key: normalize_pinned_default(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [normalize_pinned_default(item) for item in value]
    return value


def digest_capability_surface_outputs(outputs):
    """Hash the same complete serializations used by the pin guard and writer."""
    return {name: hashlib.sha256(json.dumps(value, ensure_ascii=False,
                                           separators=(',', ':')).encode()).hexdigest()
            for name, value in outputs.items()}


def split_pinned_parser_help(parser):
    """Normalize only interpreter-specific usage wrapping; pin all remaining help."""
    usage, complete = parser.format_usage(), parser.format_help()
    assert complete.startswith(usage), complete
    return [" ".join(usage.split()), complete[len(usage):]]


def collect_capability_surface_output_pins():
    """Serialize generated output completely before computing each digest."""
    from spendguard.interface.capability_cli_callable_generation import registered_callable_cli_commands
    from spendguard.interface.capability_cli_help_generation import build_capability_cli_help_root, render_capability_cli_grouped_help
    from spendguard.interface.capability_documentation import render_capability_reference
    from spendguard.interface.capability_registry import (
        CAPABILITIES, CAPABILITY_ROUTING_GUIDANCE, CLI_ARGUMENT_PROJECTIONS,
        CLI_COMMAND_BINDINGS, CLI_COMMAND_GRAMMARS, CLI_MANUAL_OPTION_PROJECTIONS,
    )
    from spendguard.interface.capability_scorecard_rendering import render_capability_scorecard
    from spendguard.interface.capability_surface_generation import (
        build_capability_api_exports, build_generated_capability_tools, document_existing_capability_exports,
    )

    documented = {}
    for capability in CAPABILITIES:
        for variant in capability.variants:
            def contract_target():
                pass
            contract_target.__module__, contract_target.__qualname__ = variant.reference.split(':', 1)
            documented[variant.reference] = contract_target
    document_existing_capability_exports(documented)
    documented_output = {name: value.__doc__ for name, value in documented.items()}
    api, api_coverage = build_capability_api_exports()
    api_output = {}
    for name, wrapper in api.items():
        signature = inspect.signature(wrapper)
        defaults = {parameter.name: normalize_pinned_default(parameter.default)
                    for parameter in signature.parameters.values()
                    if isinstance(parameter.default, MappingProxyType)}
        parameters = [parameter.replace(default='<mappingproxy>')
                      if isinstance(parameter.default, MappingProxyType) else parameter
                      for parameter in signature.parameters.values()]
        api_output[name] = {'capability': wrapper.capability.id, 'variant': asdict(wrapper.variant),
                            'documentation': wrapper.__doc__, 'mapping_defaults': defaults,
                            'signature': canonicalize_capability_pin_signature(
                                signature.replace(parameters=parameters))}
    tools = {}

    class GeneratedSurfaceBindings:
        def generated_mcp_binding(self, capability_id, name):
            return (capability_id, name)

    def register_pinned_surface_tool(container, name, contract, *, capability_id):
        tools[name] = {'contract': contract, 'capability_id': capability_id}

    _, mcp_coverage = build_generated_capability_tools(register_pinned_surface_tool, GeneratedSurfaceBindings())
    root = build_capability_cli_help_root()
    choices = next(action.choices for action in root._actions if isinstance(action, argparse._SubParsersAction))
    cli_commands = {name: {'capability': capability.id, 'variant': asdict(variant)}
                    for name, (capability, variant) in registered_callable_cli_commands().items()}
    return {
        'api': [api_output, api_coverage],
        'api_existing_documentation': documented_output,
        'mcp': [tools, mcp_coverage],
        'cli_callable': cli_commands,
        'cli_dispatch': {name: asdict(binding) for name, binding in CLI_COMMAND_BINDINGS.items()},
        'cli_parser_projections': [
            {name: {'declaration_id': value.declaration_id, 'commands': value.commands,
                    'names': value.names, 'literal_attributes': dict(value.literal_attributes),
                    'dynamic_attributes': dict(value.dynamic_attributes), 'evidence': value.evidence}
             for name, value in CLI_ARGUMENT_PROJECTIONS.items()},
            {name: dict(value) for name, value in CLI_MANUAL_OPTION_PROJECTIONS.items()},
            {name: dict(value) for name, value in CLI_COMMAND_GRAMMARS.items()},
        ],
        'cli_grouped_help': render_capability_cli_grouped_help(),
        'cli_parser': split_pinned_parser_help(root),
        'cli_command_help': {name: split_pinned_parser_help(parser) for name, parser in choices.items()},
        'reference': render_capability_reference(CAPABILITIES, routing_guidance=CAPABILITY_ROUTING_GUIDANCE),
        'scorecard': render_capability_scorecard(),
    }


def verify_capability_surface_output_pins():
    """Compare every complete projection against its immutable baseline digest."""
    from spendguard.interface.capability_ast_source_extraction import capability_catalog_source_key
    from spendguard.interface.capability_catalog_connection import capability_open_matching_catalog

    editable = Path(__file__).resolve().parents[1] / 'src' / 'spendguard' / 'interface' / EDITABLE_CATALOGUE_RESOURCE
    if editable.is_file():
        current = capability_open_matching_catalog(editable, capability_catalog_source_key())
        assert current is not None, 'editable capability catalogue is stale'
        current.close()
    outputs = collect_capability_surface_output_pins()
    digests = digest_capability_surface_outputs(outputs)
    expected = json.loads(PIN_PATH.read_text())
    expected['api'] = expected.pop('api_hooked' if 'sitecustomize' in sys.modules else 'api_hookless')
    expected.pop('api_hookless' if 'sitecustomize' in sys.modules else 'api_hooked')
    assert digests == expected, {name: (expected.get(name), digests.get(name))
                                for name in expected.keys() | digests.keys()
                                if expected.get(name) != digests.get(name)}
    print('Complete generated surface output pins: PASS')


def test_capability_help_pins_split_normalized_usage():
    outputs = collect_capability_surface_output_pins()
    root = outputs['cli_parser']
    assert isinstance(root, list) and len(root) == 2
    assert root[0].startswith('usage: ')
    assert '\n' not in root[0]
    assert root[1]
    assert all(isinstance(value, list) and len(value) == 2 for value in outputs['cli_command_help'].values())


if __name__ == '__main__':
    test_capability_help_pins_split_normalized_usage()
    verify_capability_surface_output_pins()
