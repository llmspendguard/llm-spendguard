"""Read capability declaration resources and adapt them for catalog compilation."""

import ast
import hashlib
from importlib.resources import files
from pathlib import Path
import json
import os
import sys


class CapabilityDuplicateRegistryIdError(ValueError):
    """A registry identifier occurs on multiple source lines."""


def capability_source_digest_and_rows(sources):
    """Hash all declaration inputs and retain complete registry rows."""
    from .capability_sqlite_values import capability_compiler_json

    registry_content = next(content for name, content in sources if name == CAPABILITY_REGISTRY_RESOURCE)
    rows = {}
    lines = {}
    for line_number, line in enumerate(registry_content.splitlines(), 1):
        row = json.loads(line)
        identifier = row["id"]
        if identifier in rows:
            raise CapabilityDuplicateRegistryIdError(
                f"duplicate capability id {identifier!r} on lines {lines[identifier]} and {line_number}"
            )
        rows[identifier] = row
        lines[identifier] = line_number
    digest = hashlib.sha256()
    for name, content in sources:
        digest.update(capability_compiler_json(name).encode())
        digest.update(content)
    return digest, rows



from .capability_sqlite_values import CAPABILITY_NONCOMPILER_DATA_DIRECTORIES, CAPABILITY_SOURCE_SUFFIXES

def capability_catalog_source_key(sources=None, interpreter_identity=None, package_root=None):
    """Identify the source snapshot and interpreter that determine catalog contents.

    Runtime AST and typing behavior can differ across Python implementations and
    versions. Include that identity even when all packaged source bytes match;
    callers can supply an identity to verify this distinction without a second
    interpreter. Separators retain file boundaries in the digest input.
    """
    digest = hashlib.sha256(json.dumps(interpreter_identity or (sys.implementation.name, *sys.version_info[:2])).encode())
    package_root = Path(package_root) if package_root is not None else Path(__file__).resolve().parents[1]
    for source in sorted(capability_catalog_input_paths(package_root)):
        digest.update(str(source.relative_to(package_root)).encode())
        digest.update(b"\0")
        digest.update(source.read_bytes())
        digest.update(b"\0")
    for name, content in sources if sources is not None else capability_compiler_sources():
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(content)
        digest.update(b"\0")
    return digest.hexdigest()

def capability_compiler_walk_error(error):
    """Fail closed when a compiler input directory cannot be read."""
    raise error


def capability_catalog_input_paths(package_root):
    """Walk compiler inputs while pruning independent architecture facts."""
    for directory, subdirectories, names in os.walk(package_root, onerror=capability_compiler_walk_error):
        if Path(directory) == package_root:
            subdirectories[:] = [name for name in subdirectories if name not in CAPABILITY_NONCOMPILER_DATA_DIRECTORIES]
        yield from (Path(directory) / name for name in names if Path(name).suffix in CAPABILITY_SOURCE_SUFFIXES)


def capability_read_resource_constants(module_path, names):
    """Read literal resource names without executing their declaring module."""
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))
    values = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in names:
                    values[target.id] = ast.literal_eval(node.value)
    if values.keys() != set(names):
        raise ValueError(f"missing resource constants in {module_path}: {set(names) - values.keys()}")
    return values


_RESOURCE_DIRECTORY = Path(__file__).parent
_REGISTRY_CONSTANTS = capability_read_resource_constants(_RESOURCE_DIRECTORY / "capability_registry.py", ("CAPABILITY_MCP_CONTRACT_RESOURCE", "CAPABILITY_REGISTRY_RESOURCE"))
_CLI_CONSTANTS = capability_read_resource_constants(_RESOURCE_DIRECTORY / "capability_cli_projection_models.py", ("CAPABILITY_CLI_ARGUMENT_RESOURCE", "CAPABILITY_CLI_DISPATCH_RESOURCE", "CAPABILITY_CLI_GRAMMAR_RESOURCE", "CAPABILITY_CLI_MANUAL_RESOURCE"))
CAPABILITY_REGISTRY_RESOURCE = _REGISTRY_CONSTANTS["CAPABILITY_REGISTRY_RESOURCE"]
CAPABILITY_MCP_CONTRACT_RESOURCE = _REGISTRY_CONSTANTS["CAPABILITY_MCP_CONTRACT_RESOURCE"]
CAPABILITY_CLI_ARGUMENT_RESOURCE = _CLI_CONSTANTS["CAPABILITY_CLI_ARGUMENT_RESOURCE"]
CAPABILITY_CLI_DISPATCH_RESOURCE = _CLI_CONSTANTS["CAPABILITY_CLI_DISPATCH_RESOURCE"]
CAPABILITY_CLI_GRAMMAR_RESOURCE = _CLI_CONSTANTS["CAPABILITY_CLI_GRAMMAR_RESOURCE"]
CAPABILITY_CLI_MANUAL_RESOURCE = _CLI_CONSTANTS["CAPABILITY_CLI_MANUAL_RESOURCE"]

CAPABILITY_DOMAIN_REGISTRY_RESOURCE = "domain_context_registry.json"

CAPABILITY_SQLITE_RESOURCE_SOURCES = (
    ("spendguard.interface", CAPABILITY_REGISTRY_RESOURCE),
    ("spendguard", CAPABILITY_DOMAIN_REGISTRY_RESOURCE),
    ("spendguard.interface", CAPABILITY_MCP_CONTRACT_RESOURCE),
    ("spendguard", CAPABILITY_CLI_ARGUMENT_RESOURCE),
    ("spendguard", CAPABILITY_CLI_MANUAL_RESOURCE),
    ("spendguard", CAPABILITY_CLI_GRAMMAR_RESOURCE),
    ("spendguard", CAPABILITY_CLI_DISPATCH_RESOURCE),
)


def capability_compiler_sources():
    """Read all declaration resources once and hash their entire content."""
    contents = [(name, files(package).joinpath(name).read_bytes()) for package, name in CAPABILITY_SQLITE_RESOURCE_SOURCES]
    return contents


def capability_compiler_schema(schema):
    """Match the registry's normalized schema representation as data."""
    return {"type": schema["type"], "properties": tuple((key, capability_compiler_schema(value)) for key, value in schema.get("properties", {}).items()), "items": capability_compiler_schema(schema["items"]) if schema.get("items") else None, "enum": tuple(schema.get("enum", ())), "python_annotation": schema.get("python_annotation"), "alternatives": tuple(capability_compiler_schema(value) for value in schema.get("alternatives", ()))}


def capability_compiler_parameter(parameter):
    """Normalize JSON parameters or accept the public dataclass input."""
    from dataclasses import asdict, is_dataclass
    if is_dataclass(parameter):
        return asdict(parameter)
    return {"name": parameter["name"], "schema": capability_compiler_schema(parameter["schema"]), "required": parameter["required"], "default": parameter.get("default"), "default_declared": parameter.get("default_declared", False), "default_source": parameter.get("default_source"), "help": parameter["help"], "kind": parameter.get("kind", "POSITIONAL_OR_KEYWORD"), "cli_projection_id": parameter.get("cli_projection_id"), "surface_restrictions": tuple(parameter.get("surface_restrictions", {}).items()), "json_conversion": parameter.get("json_conversion")}


def capability_compiler_records(rows):
    """Adapt registry JSON to the compiler's attribute-based input contract."""
    from types import SimpleNamespace
    result = []
    for row in rows.values():
        record = dict(row)
        record["parameters"] = tuple(SimpleNamespace(**parameter) for parameter in row["parameters"])
        record["core_bindings"] = tuple(SimpleNamespace(**binding) for binding in row["core_bindings"])
        record["surfaces"] = tuple(SimpleNamespace(**surface) for surface in row["surfaces"])
        record["variants"] = tuple(SimpleNamespace(**variant) for variant in row.get("variants", ()))
        result.append(SimpleNamespace(**record))
    return tuple(result)
