"""Generate additive callable CLI commands from canonical capability schemas."""

import argparse
import json

from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "embed_collection_cli_exit_code": "spendguard.generate.execution:embed_collection_cli_exit_code",
})



def registered_callable_cli_commands():
    """Project explicitly exposed variant command names from registry data."""
    from .capability_registry import CAPABILITIES
    from .capability_surface_generation import capability_variant_export_name

    commands = {}
    for capability in CAPABILITIES:
        exposure = next(surface for surface in capability.surfaces if surface.surface == 'CLI')
        for variant in capability.variants if exposure.present else ():
            names = variant.cli_names or (capability_variant_export_name(capability, variant).replace('_', '-'),)
            for command in names:
                if command not in exposure.names:
                    continue
                if command in commands:
                    raise ValueError(f'Duplicate generated CLI command: {command}')
                commands[command] = (capability, variant)
    return commands


def decode_callable_cli_json(value):
    """Accept a complete JSON value; malformed input is an argparse error."""
    try:
        return json.loads(value)
    except json.JSONDecodeError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def populate_callable_cli_parser(parser, capability, variant):
    """Declare real flags from canonical types, preserving omitted arguments."""
    public_parameter_names = {
        target: source for source, target in variant.parameter_renames.items()
    }
    parser.description = capability.description
    parser.epilog = 'Takes no flags.'
    for parameter in variant.parameters:
        if any(surface == 'CLI' for surface, _reason in parameter.surface_restrictions):
            continue
        parser.epilog = None
        converter = {'string': str, 'integer': int, 'number': float}.get(
            parameter.schema.type, decode_callable_cli_json)
        help_text = parameter.help
        if converter is decode_callable_cli_json:
            help_text += ' Supply a JSON value, including quotes around JSON strings.'
        public_name = public_parameter_names.get(parameter.name, parameter.name)
        option = '--' + public_name.replace('_', '-')
        if (parameter.schema.type == 'array'
                and getattr(parameter.schema.items, 'type', None) == 'string'):
            parser.add_argument(option, dest=public_name, action='append',
                                required=parameter.required, default=argparse.SUPPRESS, help=help_text)
        elif parameter.schema.type == 'boolean' and parameter.default is False:
            parser.add_argument(option, dest=public_name, action='store_true', default=argparse.SUPPRESS,
                                required=parameter.required, help=help_text)
        else:
            parser.add_argument(option, dest=public_name, type=converter,
                                required=parameter.required and parameter.kind not in {'VAR_POSITIONAL', 'VAR_KEYWORD'},
                                default=argparse.SUPPRESS, help=help_text)


def invoke_callable_cli_command(command, rest):
    """Call the same bound core and serialize its report without business logic."""
    from .capability_surface_generation import capture_capability_tool_call

    declaration = registered_callable_cli_commands().get(command)
    if declaration is None:
        return False, None
    capability, variant = declaration
    parser = argparse.ArgumentParser(prog='spendguard ' + command)
    populate_callable_cli_parser(parser, capability, variant)
    arguments = vars(parser.parse_args(rest))
    from .callable_cli_argument_validation import normalize_callable_cli_arguments
    normalize_callable_cli_arguments(parser, variant, arguments)
    if variant.cli_result_is_exit_code:
        from .capability_surface_generation import invoke_capability_tool_variant

        result = invoke_capability_tool_variant(variant, arguments)
        if not isinstance(result, int) or isinstance(result, bool):
            raise TypeError('Registered CLI exit-code result must be an integer')
        return True, result
    print(json.dumps(result := capture_capability_tool_call(variant, arguments), ensure_ascii=False))
    from spendguard.generate.execution import embed_collection_cli_exit_code
    payload = result['result'] if isinstance(result, dict) and {'result', 'stdout', 'stderr'} <= result.keys() else result
    return True, embed_collection_cli_exit_code(capability.semantic_id, payload)


def invoke_generated_cli_context(rest, command, argv):
    """Dispatch a registered callable command through its generated parser."""
    found, result = invoke_callable_cli_command(command, rest)
    if not found:
        raise ValueError(f"No generated CLI command registered: {command}")
    return result
