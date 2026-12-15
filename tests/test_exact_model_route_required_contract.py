"""The exact-model route requires a typed model on every generated surface."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-exact-model-route-required-contract-")
import inspect
from pathlib import Path

import spendguard
from spendguard.interface.capability_registry import CAPABILITIES
from spendguard.interface.capability_surface_generation import capability_variant_tool_schema


def test_exact_route_model_required_contract():
    capability = next(item for item in CAPABILITIES if item.semantic_id == "exact_model_routes")
    parameter = next(item for item in capability.parameters if item.name == "model")
    variant = capability.variants[0]
    variant_parameter = next(item for item in variant.parameters if item.name == "model")
    assert parameter.required and parameter.schema.type == "string"
    assert variant_parameter.required and variant_parameter.schema.type == "string"
    schema = capability_variant_tool_schema(variant)
    assert schema["required"] == ["model"]
    assert schema["properties"]["model"]["type"] == "string"
    export = capability.surfaces[1].names[0]
    signature = inspect.signature(getattr(spendguard, export))
    assert signature.parameters["model"].default is inspect.Parameter.empty
    reference = Path(__file__).resolve().parents[1] / "docs" / "CAPABILITY_REFERENCE.md"
    section = reference.read_text().split(f"### {capability.id}:", 1)[1].split("\n##", 1)[0]
    assert "Takes no parameters" not in section
    assert "model" in section and "required" in section.lower()
    assert "Snapshot from recorded evidence and read-only checks" in capability.description
    assert "candidate ranking" in capability.description and "admission at call time" in capability.description
    assert capability.description in section
    from spendguard.interface import mcp_server
    assert capability.description in mcp_server._TOOLS[export][0]


if __name__ == "__main__":
    test_exact_route_model_required_contract()
    print("[OK] exact-model route model parameter contract")
