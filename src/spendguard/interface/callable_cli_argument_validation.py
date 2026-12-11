"""Validation of variadic arguments for generated callable CLI commands."""


def normalize_callable_cli_arguments(parser, variant, arguments):
    """Validate and merge variadic arguments parsed from the command line."""
    for parameter in variant.parameters:
        if (parameter.kind == 'VAR_POSITIONAL' and parameter.name in arguments
                and not isinstance(arguments[parameter.name], list)):
            parser.error(f'--{parameter.name.replace("_", "-")} requires a JSON array')
        if parameter.kind == 'VAR_KEYWORD' and parameter.name in arguments:
            additional = arguments.pop(parameter.name)
            if not isinstance(additional, dict):
                parser.error(f'--{parameter.name.replace("_", "-")} requires a JSON object')
            duplicate = set(additional).intersection(arguments)
            if duplicate:
                parser.error(f'Duplicate arguments in keyword object: {sorted(duplicate)}')
            arguments.update(additional)


