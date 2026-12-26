"""A filtered selfcheck uses the product assessment and discloses its limited scope."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-readiness-gate-filter-product-path-")

import argparse
from contextlib import redirect_stdout
from io import StringIO
import inspect
from pathlib import Path
from unittest.mock import patch

from spendguard.analyze.assurance import capability_readiness as readiness
from spendguard.interface.capability_cli_callable_generation import (
    populate_callable_cli_parser, registered_callable_cli_commands,
)
from spendguard.interface.capability_surface_generation import (
    build_capability_api_exports, capability_variant_export_name, capability_variant_tool_schema,
)


def verify_readiness_gate_filter_product_path():
    _, manifest_items = readiness.load_capability_readiness_manifest()
    selected = tuple(item.id for item in manifest_items[:2])
    evaluated = []

    def record_selected_readiness_gate(item, context):
        evaluated.append(item.id)
        return readiness.CapabilityReadinessEvidence("PASS", "fixture", ("fixture",))

    with patch.object(readiness, "collect_readiness_provenance", return_value={}), \
            patch.object(readiness, "readiness_provenance_outcome", return_value=None), \
            patch.object(readiness, "evaluate_readiness_manifest_item", side_effect=record_selected_readiness_gate):
        filtered = readiness.assess_capability_readiness(repo_root=Path.cwd(), gate_filter=selected)
        assert evaluated == list(selected)
        assert filtered["partial"] is True
        assert filtered["gate_filter"] == sorted(selected)
        assert filtered["coverage"]["covered"] == len(selected)
        assert filtered["coverage"]["total"] == len(manifest_items)
        assert filtered["ready"] is False
        assert "Partial gate run" in readiness.render_capability_readiness_report(filtered)
        evaluated.clear()
        with redirect_stdout(StringIO()):
            assert readiness.run_capability_selfcheck(gate_filter=selected) == readiness.READINESS_SUCCESS_EXIT
        assert evaluated == list(selected)
        evaluated.clear()
        unknown = "unknown-readiness-gate-filter-fixture"
        try:
            readiness.assess_capability_readiness(gate_filter=(unknown,))
        except ValueError as error:
            assert unknown in str(error)
        else:
            raise AssertionError("An unknown readiness gate was silently skipped")
        assert not evaluated
        full = readiness.assess_capability_readiness()
        assert evaluated == [item.id for item in manifest_items]
        assert [item["id"] for item in full["items"]] == evaluated
        assert "partial" not in full and "gate_filter" not in full
        assert full["coverage"]["total"] == len(manifest_items)
    capability, variant = registered_callable_cli_commands()["selfcheck"]
    parser = argparse.ArgumentParser()
    populate_callable_cli_parser(parser, capability, variant)
    assert parser.parse_args(["--gate-filter", selected[0], "--gate-filter", selected[1]]).gate_filter == list(selected)
    assert capability_variant_tool_schema(variant)["properties"]["gate_filter"]["type"] == "array"
    api_exports, _ = build_capability_api_exports()
    api_selfcheck = api_exports[capability_variant_export_name(capability, variant)]
    assert "gate_filter" in inspect.signature(api_selfcheck).parameters


if __name__ == "__main__":
    verify_readiness_gate_filter_product_path()
    print("Filtered readiness product path PASS")
