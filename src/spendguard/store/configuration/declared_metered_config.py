"""Configuration and validation for declared metered workloads."""

import math

from .config_store import _cfg_get

DECLARED_METERED_PLACEHOLDERS = {"owner": "REPLACE_WITH_OWNER", "reason": "REPLACE_WITH_REASON"}

DECLARED_METERED_WORKLOADS_DEFAULT = {
    "spendguard:reliability-sweep": {
        "owner": "spendguard",
        "reason": "Scheduled metered provider reliability probe",
        "rate_per_hour": 2,
    },
}


def declared_metered_workloads():
    """Resolve explicit provider-billing declarations, including shipped defaults."""
    return validate_declared_metered_workloads(_cfg_get("tripwire", "declared_metered", {}))


def validate_declared_metered_workloads(configured):
    """Validate and merge operator declarations before use or persistence."""
    if not isinstance(configured, dict):
        raise ValueError("tripwire.declared_metered must be a JSON object")
    declarations = {**DECLARED_METERED_WORKLOADS_DEFAULT, **configured}
    for intent, declaration in declarations.items():
        if not isinstance(intent, str) or not intent.strip() or not isinstance(declaration, dict):
            raise ValueError("tripwire.declared_metered requires nonempty intent keys and object values")
        for field in ("owner", "reason"):
            if not isinstance(declaration.get(field), str) or not declaration[field].strip():
                raise ValueError(f"tripwire.declared_metered[{intent!r}].{field} must be nonempty")
            if declaration[field].strip() == DECLARED_METERED_PLACEHOLDERS[field]:
                raise ValueError(f"tripwire.declared_metered[{intent!r}].{field} must replace the placeholder")
        rate = declaration.get("rate_per_hour")
        if rate is not None and (isinstance(rate, bool) or not isinstance(rate, (int, float))
                                 or not math.isfinite(rate) or rate < 0):
            raise ValueError(f"tripwire.declared_metered[{intent!r}].rate_per_hour must be finite and nonnegative")
    return {intent: dict(declaration) for intent, declaration in declarations.items()}


