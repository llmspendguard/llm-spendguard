"""Generate a verified constrained covering probe of lane-failure observations."""
import argparse
import gzip
import itertools
import json
import sys
import time
import tempfile
from pathlib import Path

TEST_DIRECTORY = Path(__file__).resolve().parents[2] / "tests"
sys.path.insert(0, str(TEST_DIRECTORY))

from lane_failure_categorical_model import (  # noqa: E402
    LANE_FAILURE_DIMENSIONS,
    cache_lane_failure_fixture_model_facts,
    lane_failure_table_header,
    lane_failure_unreachable_reason,
)
from lane_failure_process_observer import observe_lane_failure_product  # noqa: E402

DEFAULT_COVERING_STRENGTH = 4
REVIEW_NAMED_CELLS = {
    "review4_success_then_rejected": {"failure": "rejected", "evidence": "served_then_rejected"},
    "review4_generic_alert": {"failure": "generic", "auth": "yes", "allow_metered_fallback": True, "lane_call_alerts": True},
    "review5_ledger_failure": {"failure": "generic", "auth": "yes", "ledger_fails": True},
    "review5_generic_reason": {"failure": "generic", "auth": "yes", "evidence": "none", "allow_metered_fallback": True},
    "review6_served_substitute": {"no_metered_fallback": True, "choice": "substitute_available", "evidence": "marked"},
    "review6_active_mark_new_success": {"evidence": "active_mark_new_success", "choice": "pinned"},
    "review7_shape_miss_refuse_billed": {"failure": "shape", "schema": "strict", "no_metered_fallback": True},
    "review7_http_transient": {"failure": "http_transient"},
    "review7_transient_error": {"failure": "transient_error"},
    "review7_prior_down_alert": {"lane_call_alerts": True, "prior_announcement": True, "auth": "yes"},
    "review7_prior_auth_alert": {"lane_call_alerts": True, "prior_announcement": True, "auth": "no"},
    "review7_declared_tier": {"tier_declared": True, "evidence": "marked", "choice": "substitute_available"},
    "review7_quota_without_cap": {"quota_evidence": "no_cap"},
    "review7_invalid_recovery": {"invalid_recovery": True},
    "review7_avoid_anthropic_lane": {"avoid_lane": True},
    "review7_proactive_success": {"guarded_entry": True, "proactive_substitute": True, "choice": "substitute_unavailable"},
    "review7_proactive_failure": {"guarded_entry": True, "proactive_substitute": True, "choice": "substitute_unavailable", "substitute_failure": True, "metered_failure": True, "allow_metered_fallback": True},
    "review7_guarded_exhaustion": {"guarded_entry": True, "caller_intent": True, "metered_failure": True, "allow_metered_fallback": True},
}


def lane_covering_required_tuples(dimensions, strength):
    """Return all tuples; the present input model explicitly has no constraints."""
    names = tuple(dimensions)
    if not 1 <= strength <= len(names):
        raise ValueError("strength must be between one and the number of dimensions")
    required = set()
    for indexes in itertools.combinations(range(len(names)), strength):
        for values in itertools.product(*(dimensions[names[index]] for index in indexes)):
            required.add(tuple(zip(indexes, values)))
    return required


def lane_covering_array(dimensions, strength):
    """IPOG horizontal and vertical growth with an exact post-generation audit."""
    names = tuple(dimensions)
    if not 1 <= strength <= len(names):
        raise ValueError("strength must be between one and the number of dimensions")
    if strength == 1:
        size = max(map(len, dimensions.values()))
        return [{name: values[index % len(values)] for name, values in dimensions.items()} for index in range(size)]
    encoded_values = []
    decoded_values = {}
    for position, name in enumerate(names):
        codes = {}
        for value in dimensions[name]:
            if value not in codes:
                code = len(decoded_values)
                codes[value] = code
                decoded_values[code] = (position, value)
        encoded_values.append(tuple(codes[value] for value in dimensions[name]))
    initial_values = list(itertools.product(*(dimensions[name] for name in names[:strength])))
    rows = [list(values) for values in itertools.product(*encoded_values[:strength])]
    for index in range(strength, len(names)):
        combinations = tuple(itertools.combinations(range(index), strength - 1))
        uncovered = {
            values
            for previous in combinations
            for values in itertools.product(*(encoded_values[i] for i in previous), encoded_values[index])
        }
        for row in rows:
            projections = list(itertools.combinations(row, strength - 1))
            value = max(encoded_values[index], key=lambda v: sum(p + (v,) in uncovered for p in projections))
            row.append(value)
            uncovered.difference_update(p + (value,) for p in projections)
        seeds = iter(sorted(uncovered, key=lambda seed: repr(tuple(decoded_values[value] for value in seed))))
        while uncovered:
            seed = next(seeds)
            while seed not in uncovered:
                seed = next(seeds)
            unassigned = object()
            row = [unassigned] * (index + 1)
            for value in seed:
                position, _ = decoded_values[value]
                row[position] = value
            for position in range(index):
                if row[position] is not unassigned:
                    continue
                assigned = [i for i in range(index) if i != position and row[i] is not unassigned]
                projections = [tuple(sorted((*previous, position)))
                               for previous in itertools.combinations(assigned, strength - 2)]
                def score(value, row=row, position=position, index=index, uncovered=uncovered, projections=projections):
                    row[position] = value
                    return sum(tuple(row[i] for i in previous) + (row[index],) in uncovered
                               for previous in projections)
                row[position] = max(encoded_values[position], key=score)
            rows.append(row)
            initial_values.append(tuple(decoded_values[value][1] for value in row[:strength]))
            uncovered.difference_update(
                tuple(row[i] for i in previous) + (row[index],)
                for previous in combinations
            )
    return [dict(zip(names, (*initial, *(decoded_values[value][1] for value in row[strength:])), strict=True))
            for initial, row in zip(initial_values, rows, strict=True)]


def verify_lane_covering_array(dimensions, strength, cells):
    required = lane_covering_required_tuples(dimensions, strength)
    names = tuple(dimensions)
    rows_by_value = [{} for _ in names]
    for row_index, cell in enumerate(cells):
        if lane_failure_unreachable_reason(cell):
            raise ValueError(f"Covering generator produced an unreachable cell: {cell}")
        for index, name in enumerate(names):
            value_rows = rows_by_value[index]
            value = cell[name]
            value_rows[value] = value_rows.get(value, 0) | (1 << row_index)
    missing = set()
    for interaction in required:
        index, value = interaction[0]
        matching_rows = rows_by_value[index].get(value, 0)
        for index, value in interaction[1:]:
            matching_rows &= rows_by_value[index].get(value, 0)
        if not matching_rows:
            missing.add(interaction)
    if missing:
        raise AssertionError(f"Covering array misses {len(missing)} required tuples; first: {next(iter(missing))}")
    return len(required), len(required)


def named_lane_review_cells(dimensions):
    defaults = {name: values[0] for name, values in dimensions.items()}
    return {name: {**defaults, **partial} for name, partial in REVIEW_NAMED_CELLS.items()}


def generate_lane_covering_probe(output, strength, workers):
    started = time.monotonic()
    cells = lane_covering_array(LANE_FAILURE_DIMENSIONS, strength)
    named = named_lane_review_cells(LANE_FAILURE_DIMENSIONS)
    for cell in named.values():
        if cell not in cells:
            cells.append(cell)
    required, covered = verify_lane_covering_array(LANE_FAILURE_DIMENSIONS, strength, cells)
    assert any(cell["base_fallback"] is None for cell in cells)
    header = lane_failure_table_header()
    if header["unreachable"]:
        raise ValueError("Covering construction requires explicit constraint support before generating this probe")
    header.update({"strength": strength, "cells": len(cells), "required_tuples": required,
                   "covered_tuples": covered, "full_product": False,
                   "coverage_limit": "Interactions above the stated strength are not covered.",
                   "review_named_cells": named})
    with cache_lane_failure_fixture_model_facts(), gzip.open(output, "wt", encoding="utf-8") as stream:
        stream.write(json.dumps({"header": header}, sort_keys=True) + "\n")
        for cell, observed in observe_lane_failure_product(cells, header["defaults"], workers):
            stream.write(json.dumps({"cell": cell, **observed}, sort_keys=True) + "\n")
    from build_lane_failure_suite import LANE_SUITE_PATH, build_lane_failure_suite
    from lane_failure_reference_text import read_lane_failure_reference

    with tempfile.TemporaryDirectory(prefix="spendguard-lane-reproduction-") as directory:
        generated = Path(directory) / LANE_SUITE_PATH.name
        build_lane_failure_suite(output, generated)
        assert read_lane_failure_reference(generated) == read_lane_failure_reference(LANE_SUITE_PATH), (
            "Suite does not reproduce from probe observations"
        )
    print("PASS: suite reproduction and tuple coverage audit")
    print(f"cells={len(cells)} tuples={covered}/{required} seconds={time.monotonic() - started:.2f} bytes={output.stat().st_size}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--strength", type=int, default=DEFAULT_COVERING_STRENGTH)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    generate_lane_covering_probe(args.output, args.strength, args.workers)
