"""Pin lane-failure decisions across the declared categorical dimensions.

The fixture header lists the varied request, lane, failure, recovery, quota and
history inputs, as well as held-constant conditions. Strength T=4 was chosen
because four simultaneous conditions were the largest combination identified
in the reviewed findings. The 2,386 probe cells cover all 1,793,265 declared
four-way tuples; the suite retains observed outcome-and-branch classes in 1,292
rows, plus 18 numeric cases. This is not the full product: interactions above
four dimensions can be missed or masked.

The fixture fixes the environment, home, configuration and transports; queue
deadline and retry backoff are declared dimensions. Before step 2 changes a
function, every arc of that function must be taken by a cell or decided. This
is a local rule, not a gate for this pin.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-failure-categorical-table-", enabled=__name__ == "__main__")
import difflib
import itertools
import json
import random
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from lane_failure_branch_trace import observe_lane_failure_traced, report_lane_suite_function_arcs
from lane_failure_categorical_model import (
    LANE_FAILURE_DIMENSIONS, cache_lane_failure_fixture_model_facts, lane_failure_configured_defaults,
)
from lane_failure_reference_text import LANE_REFERENCE_FILE, read_lane_failure_reference, write_lane_failure_reference
from lane_failure_numeric_matrix import observe_lane_failure_numeric_matrix
from test_lane_failure_decision_grid import LANE_GRID_MODEL, observe_lane_failure_cell

# Call linkage and fallback changes require regenerated traces and surfaced ledger failures.
LANE_SUITE_FIXTURE = Path(__file__).parent / "fixtures" / LANE_REFERENCE_FILE
LANE_FULL_COVERAGE_FUNCTION = "lane_failure_shape"
LANE_KNOWN_GAP_FUNCTION = "_lane_for"


LANE_AUDIT_MAX_COMBINATION_SCANS = 1


def verify_lane_covering_audit_rejects_missing_interaction():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "probe"))
    try:
        from lane_failure_covering_probe import lane_covering_required_tuples, verify_lane_covering_array

        strength = 2
        dimensions = dict(itertools.islice(LANE_FAILURE_DIMENSIONS.items(), strength + 1))
        names = tuple(dimensions)
        cells = [dict(zip(names, values, strict=True)) for values in itertools.product(*dimensions.values())]
        required = lane_covering_required_tuples(dimensions, strength)
        with patch.object(itertools, "combinations", wraps=itertools.combinations) as combinations:
            assert verify_lane_covering_array(dimensions, strength, cells) == (len(required), len(required))
        assert combinations.call_count <= LANE_AUDIT_MAX_COMBINATION_SCANS, "Audit repeats dimension scans per row"
        interaction = next(iter(required))
        incomplete = [cell for cell in cells if not all(cell[names[index]] == value for index, value in interaction)]
        try:
            verify_lane_covering_array(dimensions, strength, incomplete)
        except AssertionError as error:
            assert "required tuples" in str(error)
        else:
            raise AssertionError("Coverage audit accepted a missing interaction")
    finally:
        sys.path.pop(0)


def verify_lane_failure_facts_cache_isolation():
    from spendguard.store.reference_data import models

    calls = []

    def model_facts_for_isolation(model):
        calls.append(model)
        return {"fixture": {"nested": []}}

    with patch.object(models, "facts", model_facts_for_isolation):
        with cache_lane_failure_fixture_model_facts():
            first = models.facts(LANE_GRID_MODEL)
            first["fixture"]["nested"].append("changed")
            assert models.facts(LANE_GRID_MODEL) == {"fixture": {"nested": []}}
            assert calls == [LANE_GRID_MODEL]
        try:
            with cache_lane_failure_fixture_model_facts():
                try:
                    models.add_fact(LANE_GRID_MODEL, "fixture", "value")
                except AssertionError:
                    pass
        except AssertionError as error:
            assert "attempted to modify cached model facts" in str(error)
        else:
            raise AssertionError("A swallowed facts mutation was not reported")


def verify_lane_suite_function_arc_report():
    report = report_lane_suite_function_arcs([LANE_FULL_COVERAGE_FUNCTION, LANE_KNOWN_GAP_FUNCTION])
    full = report[LANE_FULL_COVERAGE_FUNCTION]
    gap = report[LANE_KNOWN_GAP_FUNCTION]
    assert full["taken"] and not full["untaken"]
    assert gap["taken"] and gap["untaken"]
    recorded = read_lane_failure_reference(LANE_SUITE_FIXTURE)
    recorded_arcs = {tuple(arc) for row in recorded["rows"] for arc in row["branches"]}
    for item in (full, gap):
        assert set(item["taken"]) <= recorded_arcs
        assert not set(item["untaken"]) & recorded_arcs


def verify_lane_reference_roundtrip_and_diff():
    recorded = read_lane_failure_reference(LANE_SUITE_FIXTURE)
    with tempfile.TemporaryDirectory(prefix="spendguard-lane-reference-") as directory:
        generated = Path(directory) / LANE_REFERENCE_FILE
        write_lane_failure_reference(generated, recorded)
        assert generated.read_bytes() == LANE_SUITE_FIXTURE.read_bytes(), "Reference is not deterministic"
        assert read_lane_failure_reference(generated) == recorded, "Reference roundtrip lost data"
        recorded["rows"][0]["observed"]["type"] = "deliberate reference mutation"
        write_lane_failure_reference(generated, recorded)
        before = LANE_SUITE_FIXTURE.read_text(encoding="utf-8").splitlines()
        after = generated.read_text(encoding="utf-8").splitlines()
        changed = [line for line in difflib.ndiff(before, after) if line.startswith(("+ ", "- "))]
        assert len(changed) <= LANE_REFERENCE_MAX_CHANGED_LINES, "One value rewrote unrelated rows"


LANE_REFERENCE_MAX_CHANGED_LINES = 4


def verify_lane_failure_suite_table(seed=None):
    data = read_lane_failure_reference(LANE_SUITE_FIXTURE)
    with cache_lane_failure_fixture_model_facts():
        defaults = lane_failure_configured_defaults()
        assert data["header"]["defaults"] == defaults, "Configured lane recovery defaults changed"
        observe_lane_failure_traced({key: values[0] for key, values in LANE_FAILURE_DIMENSIONS.items()})
        classes = set()
        rows = list(enumerate(data["rows"]))
        if seed is not None:
            random.Random(seed).shuffle(rows)
        for index, row in rows:
            observed = observe_lane_failure_traced(row["cell"])
            expected = {key: row[key] for key in ("observed", "branches", "executed_functions")}
            assert observed == expected, f"Lane suite row {index} {row.get('labels', [])}: expected {expected}, got {observed}"
            classes.add(json.dumps([row["observed"], row["branches"]], sort_keys=True))
        assert len(classes) == data["class_count"], "Suite does not retain all recorded classes"
        numeric = observe_lane_failure_numeric_matrix(observe_lane_failure_cell, defaults)
        assert numeric == data["numeric"], f"Lane numeric cases changed: {numeric}"


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=int, default=None)
    args = parser.parse_args()
    verify_lane_covering_audit_rejects_missing_interaction()
    verify_lane_reference_roundtrip_and_diff()
    verify_lane_failure_facts_cache_isolation()
    verify_lane_suite_function_arc_report()
    verify_lane_failure_suite_table(args.seed)
    print("PASS: lane-failure decision paths, outcomes, and numeric table")
