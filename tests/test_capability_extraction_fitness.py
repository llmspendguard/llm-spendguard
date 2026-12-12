"""Keep new capability extraction modules within the architectural fitness floor."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-extraction-fitness-")
from pathlib import Path

from radon.complexity import add_inner_blocks, cc_visit
from radon.metrics import mi_visit

CAPABILITY_EXTRACTION_COMPLEXITY_CEILING = 15
CAPABILITY_EXTRACTION_MAINTAINABILITY_FLOOR = 26.57
CAPABILITY_EXTRACTION_MODULES = (
    "capability_ast_source_extraction",
    "capability_source_location",
    "capability_static_declarations",
    "capability_static_source_lookup",
    "capability_ast_signature_extraction",
)


def test_capability_extraction_modules_meet_new_module_fitness_floor():
    """Measured baselines cannot waive the new extraction modules' fitness floor."""
    repository = Path(__file__).resolve().parents[1]
    interface = repository / "src" / "spendguard" / "interface"
    for module in CAPABILITY_EXTRACTION_MODULES:
        source = (interface / f"{module}.py").read_text()
        blocks = add_inner_blocks(cc_visit(source))
        maximum = max((block.complexity for block in blocks), default=0)
        maintainability = mi_visit(source, multi=True)
        assert maximum <= CAPABILITY_EXTRACTION_COMPLEXITY_CEILING, (module, maximum)
        assert maintainability >= CAPABILITY_EXTRACTION_MAINTAINABILITY_FLOOR, (module, maintainability)


if __name__ == "__main__":
    test_capability_extraction_modules_meet_new_module_fitness_floor()
    print("capability extraction: NEW MODULE FITNESS FLOOR MET")
