"""The comprehend callable and its generated MCP contract expose the same controls."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-comprehend-capability-contract-")

from inspect import signature

import spendguard
from spendguard import mcp_server
from spendguard.comprehend import comprehend_corpus
from spendguard.capability_registry import CAPABILITIES
from spendguard.capability_surface_generation import capability_variant_tool_schema


def verify_comprehend_capability_contract():
    capability = next(item for item in CAPABILITIES if item.semantic_id == "comprehend")
    variant = next(item for item in capability.variants if item.reference.endswith(":comprehend_corpus"))
    declared = {parameter.name for parameter in variant.parameters}
    expected = set(signature(comprehend_corpus).parameters)
    gate_controls = {"gate", "gate_sig", "quality_bar", "eval_model", "gate_estimate"}
    assert gate_controls <= expected
    assert declared == expected, (declared - expected, expected - declared)
    properties = capability_variant_tool_schema(variant)["properties"]
    assert set(properties) == expected
    api_name, = spendguard.CAPABILITY_API_COVERAGE[capability.id]
    assert set(signature(getattr(spendguard, api_name)).parameters) == expected
    mcp_name, = mcp_server.CAPABILITY_MCP_COVERAGE[capability.id]
    assert mcp_server._TOOLS[mcp_name][1]["properties"] == properties
    for name, kind in {"gate": "boolean", "gate_sig": "string", "quality_bar": "string",
                       "eval_model": "string", "gate_estimate": "boolean"}.items():
        assert properties[name]["type"] == kind, (name, properties[name])


if __name__ == "__main__":
    verify_comprehend_capability_contract()
    print("Comprehend callable and MCP contract agree")
