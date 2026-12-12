"""The generated surfaces invoke the same registry-declared scorecard core."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-scorecard-surfaces-")
import contextlib
import io
import json
from unittest.mock import patch

from spendguard.interface import capability_scorecard_rendering, mcp_server
from spendguard.interface.capability_cli_callable_generation import invoke_callable_cli_command
from spendguard.interface.capability_registry import CAPABILITIES
from spendguard.interface.capability_surface_generation import (
    build_generated_capability_tools, capability_variant_export_name, make_capability_api_wrapper,
)

SCORECARD_SEMANTIC_ID = 'capability_scorecard'
SCORECARD_COMMAND = 'surface-scorecard'
SCORECARD_SENTINEL = 'catalog scorecard sentinel'


def verify_scorecard_surface_routing():
    capability = next(item for item in CAPABILITIES if item.semantic_id == SCORECARD_SEMANTIC_ID)
    variant, = capability.variants
    assert all(surface.present for surface in capability.surfaces)
    assert variant.parameters == ()
    assert variant.reference == capability.core_bindings[0].reference
    tools, _ = build_generated_capability_tools(mcp_server.register_mcp_tool, mcp_server.MCPRegistrationInventory())
    name = capability_variant_export_name(capability, variant)
    with patch.object(capability_scorecard_rendering, 'render_capability_scorecard', return_value=SCORECARD_SENTINEL) as core:
        assert make_capability_api_wrapper(capability, variant)() == SCORECARD_SENTINEL
        assert tools[name][2]({}) == SCORECARD_SENTINEL
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            found, status = invoke_callable_cli_command(SCORECARD_COMMAND, [])
        assert found and status == 0
        assert json.loads(output.getvalue()) == SCORECARD_SENTINEL
        assert core.call_count == len(capability.surfaces)


if __name__ == '__main__':
    verify_scorecard_surface_routing()
    print('Scorecard CLI, API and MCP invoke the shared core: PASS')
