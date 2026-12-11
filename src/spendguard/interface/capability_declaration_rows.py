"""Write registry and surface parameter declarations."""

import json

from .capability_sqlite_values import capability_compiler_json
from .capability_ast_source_extraction import CAPABILITY_CLI_MANUAL_RESOURCE, CAPABILITY_MCP_CONTRACT_RESOURCE, CAPABILITY_REGISTRY_RESOURCE, capability_compiler_parameter


def capability_write_declaration(connection, capability_id, reference, parameter, source):
    # Keep schema details not represented by the indexed type column in extra.
    # Distinguish a missing default from a declaration whose default is null.
    schema = parameter.get("schema") or {}
    declared_type = parameter.get("json_type", schema.get("type"))
    if declared_type is not None and not isinstance(declared_type, str):
        declared_type = capability_compiler_json(declared_type)
    default = capability_compiler_json(parameter["default"]) if "default" in parameter else None
    required = parameter.get("required")
    extra = {key: value for key, value in parameter.items()
             if key not in {"name", "json_type", "default", "required", "help"}}
    if isinstance(extra.get("schema"), dict):
        extra["schema"] = {key: value for key, value in extra["schema"].items() if key != "type"}
    extra_json = capability_compiler_json(extra)
    connection.execute("INSERT OR IGNORE INTO declaration_extra (extra_json) VALUES (?)", (extra_json,))
    extra_id = connection.execute("SELECT id FROM declaration_extra WHERE extra_json = ?", (extra_json,)).fetchone()[0]
    connection.execute("INSERT INTO parameter_declared VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (capability_id, reference, parameter["name"], source, declared_type, default,
                        None if required is None else int(required), parameter.get("help"), extra_id))

def capability_write_registry_declarations(connection, capability):
    for parameter in capability.parameters:
        capability_write_declaration(connection, capability.id, None, capability_compiler_parameter(vars(parameter) if hasattr(parameter, "__dict__") and not hasattr(parameter, "__dataclass_fields__") else parameter), CAPABILITY_REGISTRY_RESOURCE)
    for variant in capability.variants:
        for parameter in variant.parameters:
            capability_write_declaration(connection, capability.id, variant.reference, capability_compiler_parameter(vars(parameter) if hasattr(parameter, "__dict__") and not hasattr(parameter, "__dataclass_fields__") else parameter), CAPABILITY_REGISTRY_RESOURCE)

def capability_write_external_declarations(connection, capabilities, sources):
    source_data = {name: json.loads(content) for name, content in sources if name != CAPABILITY_REGISTRY_RESOURCE}
    for capability in capabilities:
        names = {name for surface in capability.surfaces if surface.surface == "CLI" for name in surface.names}
        for declaration in source_data[CAPABILITY_CLI_MANUAL_RESOURCE]:
            if names.intersection(declaration.get("commands", ())):
                capability_write_declaration(connection, capability.id, None, declaration, CAPABILITY_CLI_MANUAL_RESOURCE)
    for contract in source_data[CAPABILITY_MCP_CONTRACT_RESOURCE]:
        required = contract["schema"].get("required", ())
        for capability_id in contract["capability_ids"]:
            for name, schema in contract["schema"].get("properties", {}).items():
                declaration = {"name": name, "schema": schema, "required": name in required}
                capability_write_declaration(connection, capability_id, contract["reference"], declaration, CAPABILITY_MCP_CONTRACT_RESOURCE)



