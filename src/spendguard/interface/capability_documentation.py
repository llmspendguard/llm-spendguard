"""Render the capability reference from the same declarations used by surfaces."""
from collections import Counter


def __getattr__(name):
    if name in ("capability_reference_anchor", "capability_reference_cell",
                "render_capability_core_contract_lines", "render_capability_parameter_contract"):
        from . import capability_reference_contract_rendering
        return getattr(capability_reference_contract_rendering, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def render_capability_reference(capabilities, *, routing_guidance=()):
    """Generate capability discovery and unique core contracts without operational imports."""
    from .capability_reference_contract_rendering import (
        capability_reference_anchor, capability_reference_cell,
        render_capability_core_contract_lines, render_capability_parameter_contract,
    )
    lines = ["# Capability reference", "", "Generated from the capability registry. Edit the registry, then regenerate this reference.", ""]
    if routing_guidance:
        lines.extend(["## Cost and routing controls", ""])
        for paragraph in routing_guidance:
            lines.extend([paragraph, ""])
    lines.extend(["## Capability index", "", "Each absence below carries the registry's reviewed reason.", "",
                  "| ID | Capability | CLI | API | MCP | Core contracts |",
                  "| --- | --- | --- | --- | --- | --- |"])
    counts = Counter()
    core_variants = {}
    for capability in capabilities:
        exposure_cells = {}
        for exposure in capability.surfaces:
            counts["PRESENT" if exposure.present else "ABSENT"] += 1
            if exposure.present:
                exposure_cells[exposure.surface] = "; ".join(exposure.names)
            else:
                exposure_cells[exposure.surface] = f"ABSENT ({exposure.absence_classification}): {exposure.reason}"
                counts[exposure.absence_classification] += 1
        contracts = []
        for variant in capability.variants:
            core_variants.setdefault(variant.reference, variant)
            contracts.append(f"[{variant.reference}](#{capability_reference_anchor(variant.reference)})")
        cells = (capability.id, capability.description, exposure_cells.get("CLI", "UNREVIEWED"),
                 exposure_cells.get("API", "UNREVIEWED"), exposure_cells.get("MCP", "UNREVIEWED"), "; ".join(contracts))
        lines.append("| " + " | ".join(capability_reference_cell(cell) for cell in cells) + " |")
    lines.extend(["", "Counts: " + "; ".join(f"{key} {value}" for key, value in sorted(counts.items())), "",
                  "## Capability parameter contracts", ""])
    for capability in capabilities:
        lines.extend([f"### {capability.id}: {capability.description}", "", capability.contract_notes, ""])
        lines.extend(render_capability_parameter_contract(capability.parameters))
    lines.extend([
                  "## Programmatic core contracts", ""])
    for reference, variant in sorted(core_variants.items()):
        lines.extend(render_capability_core_contract_lines(reference, variant))
    return "\n".join(lines)
