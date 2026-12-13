"""Canonical serialization of catalog values."""

import json

CAPABILITY_NONCOMPILER_DATA_DIRECTORIES = frozenset(("domain_context_assignments", "architectural_complexity_records"))

CAPABILITY_SOURCE_SUFFIXES = frozenset((".py", ".json", ".jsonl", ".sql"))


def capability_compiler_json(value):
    """Serialize declaration and signature values without runtime addresses."""
    def stable_default(item):
        return {"unreviewed_python_value_type": f"{type(item).__module__}.{type(item).__qualname__}"}
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=stable_default)
