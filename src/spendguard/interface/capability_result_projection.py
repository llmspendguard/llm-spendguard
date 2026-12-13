"""Project declared capability result evidence across published surfaces."""
import json
from importlib import import_module

_RESULT_PROJECTION_LAZY_EXPORTS = {
    "describe_capability_result_contract": "spendguard.interface.capability_surface_generation:describe_capability_result_contract",
}


def __getattr__(name):
    """Resolve the public description only when a caller requests it.

    Surface generation uses this module's projection functions, so importing
    its description eagerly would create a cycle during package startup.
    """
    target = _RESULT_PROJECTION_LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute_name = target.split(":")
    return getattr(import_module(module_name), attribute_name)


def project_capability_result_disclosure(variant, result, envelope):
    """Project a declared result contract without losing its read evidence."""
    if variant.result_contract is not None:
        from spendguard.store.spend_search import CALL_TIME_DISCLOSURE_KEY, get_call_time_disclosure
        envelope[CALL_TIME_DISCLOSURE_KEY] = get_call_time_disclosure(result).to_dict()
    return envelope


def render_call_time_disclosure_text(disclosure):
    """Render each call-time boundary, or an explicit absence of bounds."""
    from spendguard.store.spend_search import CALL_TIME_NOT_APPLICABLE
    renderers = {"parameter": "parameter", "operator": "operator", "bound_text": "bound",
                 "granularity": "granularity", "day": "boundary day",
                 "day_resolution_rows": "day-resolution rows", "included": "status"}
    if set(disclosure) != {"rule_id", "bounds", "no_bounds"}:
        raise ValueError("unrendered call-time disclosure field")
    lines = [f"Call-time disclosure rule: {disclosure['rule_id']}."]
    for bound in disclosure["bounds"]:
        if set(bound) != set(renderers):
            raise ValueError("unrendered call-time bound field")
        parts = []
        for field, value in bound.items():
            if field == "included":
                if value is True:
                    value = "included"
                elif value is False:
                    value = "excluded (not included)"
                elif value == CALL_TIME_NOT_APPLICABLE:
                    value = CALL_TIME_NOT_APPLICABLE
                else:
                    raise ValueError("unknown call-time inclusion status")
            parts.append(f"{renderers[field]}: {value}")
        lines.append("Call-time boundary: " + "; ".join(parts) + ".")
    if disclosure["no_bounds"]:
        lines.append("Call-time disclosure: no bounds.")
    return tuple(lines)


def normalize_capability_tool_result(value):
    """Preserve structured return values using standard JSON representations."""
    from dataclasses import asdict, is_dataclass
    from datetime import date, datetime
    from enum import Enum
    from decimal import Decimal
    from pathlib import PurePath
    from collections.abc import Mapping

    if is_dataclass(value) and not isinstance(value, type):
        return normalize_capability_tool_result(asdict(value))
    if isinstance(value, Mapping):
        if all(isinstance(key, str) for key in value):
            return {key: normalize_capability_tool_result(item) for key, item in value.items()}
        return {"entries": [
            {"key": normalize_capability_tool_result(key), "value": normalize_capability_tool_result(item)}
            for key, item in value.items()
        ]}
    if isinstance(value, (tuple, list)):
        return [normalize_capability_tool_result(item) for item in value]
    if isinstance(value, (set, frozenset)):
        normalized = [normalize_capability_tool_result(item) for item in value]
        return sorted(normalized, key=lambda item: json.dumps(item, sort_keys=True))
    if isinstance(value, Enum):
        return normalize_capability_tool_result(value.value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, PurePath):
        return str(value)
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise TypeError(f"Capability returned unsupported JSON value: {type(value).__qualname__}")


def project_declared_callable_result(callable_, result):
    """Project the result using its uniquely declared callable identity."""
    from .capability_registry import CAPABILITIES
    variants = [variant for capability in CAPABILITIES for variant in capability.variants
                if variant.reference.rpartition(":")[2] == callable_.__name__]
    if len(variants) != 1:
        raise ValueError("Expected one capability declaration for callable")
    return project_capability_result_disclosure(variants[0], result, dict(result))


def print_capability_cli_result(result, output_format):
    """Print the declared CLI projection as JSON or readable disclosure text."""
    if output_format == 'text':
        from spendguard.store.spend_search import CALL_TIME_DISCLOSURE_KEY
        print(json.dumps(result['result'], ensure_ascii=False))
        for line in render_call_time_disclosure_text(result[CALL_TIME_DISCLOSURE_KEY]):
            print(line)
    else:
        print(json.dumps(result, ensure_ascii=False))


def print_realized_routing_cli_result(callable_, report, intent, as_json):
    """Print the routing report with its declared call-time evidence."""
    from spendguard.store.spend_search import CALL_TIME_DISCLOSURE_KEY
    projected = project_declared_callable_result(callable_, report)
    if as_json:
        print(json.dumps(projected, indent=2, default=str))
        return 0
    totals = report["totals"]
    print(f"route-realized — intent {intent!r} · {totals['jobs']} job(s) · billed ${totals['billed_cost']:.6f}")
    print(f"  {'EXECUTOR':<16} {'LANE':<16} {'JOBS':>6} {'BILLED':>12} {'$0 JOBS':>9}")
    for row in report["by_executor_lane"]:
        print(f"  {row['executor']:<16.16} {row['resolved_lane']:<16.16} {row['jobs']:>6} "
              f"${row['billed_cost']:>10.6f} {row['zero_cost_jobs']:>9}")
    for caveat in report["caveats"]:
        print(f"  caveat: {caveat}")
    for line in render_call_time_disclosure_text(projected[CALL_TIME_DISCLOSURE_KEY]):
        print(line)
    return 0
