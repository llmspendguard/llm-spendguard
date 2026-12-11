"""Immutable CLI parser projections owned by the capability registry."""

from __future__ import annotations

from dataclasses import dataclass
from importlib.resources import files
import json
from types import MappingProxyType
from typing import Any, Literal, Mapping

CAPABILITY_CLI_ARGUMENT_RESOURCE = 'capability_cli_projection_data.json'
CAPABILITY_CLI_MANUAL_RESOURCE = 'capability_cli_manual_schema_data.json'
CAPABILITY_CLI_GRAMMAR_RESOURCE = 'capability_cli_grammar_data.json'
CAPABILITY_CLI_DISPATCH_RESOURCE = 'capability_cli_dispatch_bindings.json'


def capability_build_variant_export_name(capability, variant):
    """Use implementation identity to distinguish callable variants."""
    module_name, qualified_name = variant.reference.split(':', 1)
    return 'capability_' + capability.semantic_id.replace('-', '_') + '_' + (
        module_name.removeprefix('spendguard.') + '_' + qualified_name
    ).replace('.', '_')


def capability_exported_variants(capability, surface):
    """Enumerate exactly the variants exported by the API or MCP generator."""
    exposure = next(item for item in capability.surfaces if item.surface == surface)
    if exposure.absence_classification == "DELIBERATE":
        return ()
    return tuple(variant for variant in capability.variants
                 if surface != "MCP" or "MCP" not in dict(getattr(variant, "surface_restrictions", ())))


def capability_callable_cli_projection(capabilities):
    """Enumerate registry variants that actually become callable CLI commands."""
    commands = {}
    for capability in capabilities:
        exposure = next(surface for surface in capability.surfaces if surface.surface == 'CLI')
        for variant in capability.variants if exposure.present else ():
            capability_add_cli_variant_commands(commands, capability, variant, exposure)
    return commands


def capability_legacy_mcp_export(contract):
    """Enumerate a legacy tool's name, target and capability mappings."""
    return contract.name, contract.reference, contract.capability_ids or (None,)


def capability_add_cli_variant_commands(commands, capability, variant, exposure):
    names = getattr(variant, 'cli_names', ()) or (capability_build_variant_export_name(capability, variant).replace('_', '-'),)
    for command in names:
        if command in exposure.names:
            if command in commands:
                raise ValueError(f'Duplicate generated CLI command: {command}')
            commands[command] = (capability, variant)


def capability_write_export_inventory(connection, capabilities, dispatch, contracts):
    """Store generator-selected bindings, including unmapped legacy contracts."""
    # The compiler consumes the same variant and CLI projections as the runtime
    # generators.  A surface may export several implementations for one
    # capability, so retaining only its preferred reference would give the
    # classifier incomplete evidence.  Legacy contracts use their own names
    # and may have no capability mapping; keep those rows with a null id so
    # their existence remains visible in the inventory and scorecard.
    commands = capability_callable_cli_projection(capabilities)
    for capability in capabilities:
        capability_write_cli_export_bindings(connection, capability, dispatch, commands)
        for surface in ('API', 'MCP'):
            for variant in capability_exported_variants(capability, surface):
                connection.execute('INSERT INTO capability_export_binding VALUES (?, ?, ?, ?, ?)',
                                   (capability.id, surface, capability_build_variant_export_name(capability, variant),
                                    variant.reference, 'generated'))
    from types import SimpleNamespace

    for contract in contracts:
        name, reference, capability_ids = capability_legacy_mcp_export(SimpleNamespace(**contract))
        for capability_id in capability_ids:
            connection.execute('INSERT INTO capability_export_binding VALUES (?, ?, ?, ?, ?)',
                               (capability_id, 'MCP', name, reference, 'legacy'))


def capability_write_cli_export_bindings(connection, capability, dispatch, commands):
    """Honor dispatch precedence before falling back to generated commands."""
    # A declared command can be handled by the legacy dispatch table even
    # when a generated callable command has the same spelling.  Match runtime
    # dispatch precedence so the catalog records the function actually called.
    cli = next(item for item in capability.surfaces if item.surface == 'CLI')
    for name in cli.names if cli.present else ():
        reference = capability_cli_export_reference(name, capability.id, dispatch, commands)
        if reference:
            connection.execute('INSERT INTO capability_export_binding VALUES (?, ?, ?, ?, ?)',
                               (capability.id, 'CLI', name, reference, 'projection'))


def capability_cli_export_reference(name, capability_id, dispatch, commands):
    """Return the implementation selected by the CLI's dispatch precedence."""
    if name in dispatch:
        return dispatch[name]['handler_ref']
    if name in commands and commands[name][0].id == capability_id:
        return commands[name][1].reference
    return None


def load_capability_cli_projection_resource(resource_name):
    """Read a packaged CLI projection using the registry's resource root."""
    return json.loads(files('spendguard').joinpath(resource_name).read_text(encoding='utf-8'))


@dataclass(frozen=True)
class CapabilityCliDispatchBinding:
    """Existing owning callable and its exact legacy argument transport."""

    handler_ref: str
    invocation_policy: Literal['rest', 'none', 'command_prefix', 'context']
    source_evidence: str
    legacy_argv_prefix: str | None = None


def load_capability_cli_dispatch_bindings() -> Mapping[str, CapabilityCliDispatchBinding]:
    """Load reviewed command routing without importing implementations."""
    records = load_capability_cli_projection_resource(CAPABILITY_CLI_DISPATCH_RESOURCE)
    return MappingProxyType({name: CapabilityCliDispatchBinding(**record) for name, record in records.items()})


@dataclass(frozen=True)
class CapabilityCliArgumentProjection:
    """One declaration shared by command execution and generated documentation."""

    declaration_id: str
    commands: tuple[str, ...]
    names: tuple[str, ...]
    literal_attributes: Mapping[str, Any]
    dynamic_attributes: Mapping[str, str]
    evidence: str


def load_capability_cli_argument_projections() -> Mapping[str, CapabilityCliArgumentProjection]:
    """Load the registry's packaged declarative CLI argument projections."""
    records = load_capability_cli_projection_resource(CAPABILITY_CLI_ARGUMENT_RESOURCE)
    projections = {}
    for record in records:
        attributes = record['attributes']
        # JSON arrays marked as tuple literals must recover their original
        # container type before argparse receives the declared attributes.
        # Both attribute mappings are read-only, like the outer projection,
        # so consumers cannot alter the registry's shared parser contract.
        projection = CapabilityCliArgumentProjection(
            declaration_id=record['declaration_id'],
            commands=tuple(record['commands']),
            names=tuple(record['names']),
            literal_attributes=MappingProxyType({
                key: tuple(value['literal']) if value.get('literal_container') == 'tuple' else value['literal']
                for key, value in attributes.items() if 'literal' in value
            }),
            dynamic_attributes=MappingProxyType({key: value['expression'] for key, value in attributes.items() if 'expression' in value}),
            evidence=record['evidence'],
        )
        if projection.declaration_id in projections:
            raise ValueError(f'Duplicate CLI declaration {projection.declaration_id}')
        projections[projection.declaration_id] = projection
    return MappingProxyType(projections)


def load_capability_cli_manual_projections() -> Mapping[str, Mapping[str, Any]]:
    """Load reviewed raw-argv controls without changing compatibility policy."""
    records = load_capability_cli_projection_resource(CAPABILITY_CLI_MANUAL_RESOURCE)
    return MappingProxyType({record['token_id']: MappingProxyType(record) for record in records})


def load_capability_cli_grammars() -> Mapping[str, Mapping[str, Any]]:
    """Load canonical command/alias topology and explicit no-flags contracts."""
    records = load_capability_cli_projection_resource(CAPABILITY_CLI_GRAMMAR_RESOURCE)
    return MappingProxyType({record['command']: MappingProxyType(record) for record in records})
