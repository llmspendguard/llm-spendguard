"""Locate package source modules and resolve legacy paths."""

from functools import lru_cache
import json

@lru_cache(maxsize=None)
def capability_legacy_module_map(source_root):
    """Read the repository's declared legacy module relocations as data."""
    registry = source_root / "spendguard" / "domain_context_registry.json"
    if not registry.is_file():
        return {}
    declarations = json.loads(registry.read_text(encoding="utf-8"))["domain_legacy_path_shims"]
    return {row["legacy_module"]: row["current_module"] for row in declarations}


def capability_module_source(module, source_root):
    """Locate a Python module in the source tree, including package initializers."""
    module = capability_legacy_module_map(source_root).get(module, module)
    path = source_root.joinpath(*module.split("."))
    source = path.with_suffix(".py")
    if source.is_file():
        return source, False
    source = path / "__init__.py"
    if source.is_file():
        return source, True
    return None, False

