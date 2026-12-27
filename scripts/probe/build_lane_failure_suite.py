"""Select probe outcomes or re-observe recorded cells after a tracer change."""
import argparse
import gzip
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from lane_failure_branch_trace import catalog_lane_suite_function_arcs, observe_lane_failure_traced  # noqa: E402
from lane_failure_categorical_model import cache_lane_failure_fixture_model_facts  # noqa: E402
from lane_failure_reference_text import LANE_REFERENCE_FILE, read_lane_failure_reference, write_lane_failure_reference  # noqa: E402
from lane_failure_numeric_matrix import observe_lane_failure_numeric_matrix  # noqa: E402
from test_lane_failure_decision_grid import observe_lane_failure_cell  # noqa: E402

LANE_SUITE_PATH = ROOT / "tests" / "fixtures" / LANE_REFERENCE_FILE


def build_lane_failure_suite(probe_path, suite_path=LANE_SUITE_PATH):
    classes = {}
    named = []
    with gzip.open(probe_path, "rt", encoding="utf-8") as source:
        header = json.loads(next(source))["header"]
        labels = {}
        for name, cell in header["review_named_cells"].items():
            labels.setdefault(json.dumps(cell, sort_keys=True), []).append(name)
        for line in source:
            record = json.loads(line)
            if "cell" not in record:
                continue
            cell_key = json.dumps(record["cell"], sort_keys=True)
            if cell_key in labels:
                record["labels"] = labels[cell_key]
            key = json.dumps([record["observed"], record["branches"]], sort_keys=True)
            classes.setdefault(key, record)
            if record.get("labels"):
                named.append(record)
    rows = list(classes.values())
    included = {json.dumps(row["cell"], sort_keys=True) for row in rows}
    for record in named:
        key = json.dumps(record["cell"], sort_keys=True)
        if key not in included:
            rows.append(record)
            included.add(key)
    with cache_lane_failure_fixture_model_facts():
        numeric = observe_lane_failure_numeric_matrix(observe_lane_failure_cell, header["defaults"])
    header["suite_scope"] = read_lane_failure_reference(LANE_SUITE_PATH)["header"]["suite_scope"]
    data = {"header": header, "class_count": len(classes), "rows": rows, "numeric": numeric,
            "function_arcs": catalog_lane_suite_function_arcs()}
    write_lane_failure_reference(suite_path, data)
    print(f"classes={len(classes)} rows={len(rows)} bytes={suite_path.stat().st_size}")


def refresh_lane_failure_suite(source_path=LANE_SUITE_PATH, suite_path=LANE_SUITE_PATH):
    """Re-observe every selected cell with the current source and tracer."""
    data = read_lane_failure_reference(source_path)
    with cache_lane_failure_fixture_model_facts():
        observe_lane_failure_traced({name: values[0] for name, values in data["header"]["dimensions"].items()})
        for row in data["rows"]:
            row.update(observe_lane_failure_traced(row["cell"]))
        data["numeric"] = observe_lane_failure_numeric_matrix(observe_lane_failure_cell, data["header"]["defaults"])
    data["class_count"] = len({json.dumps([row["observed"], row["branches"]], sort_keys=True)
                               for row in data["rows"]})
    data["function_arcs"] = catalog_lane_suite_function_arcs()
    write_lane_failure_reference(suite_path, data)
    print(f"classes={data['class_count']} rows={len(data['rows'])} bytes={suite_path.stat().st_size}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("probe", type=Path, nargs="?")
    selection.add_argument("--refresh", action="store_true", help="re-observe recorded cells")
    parser.add_argument("--output", type=Path, default=LANE_SUITE_PATH)
    args = parser.parse_args()
    if args.refresh:
        refresh_lane_failure_suite(suite_path=args.output)
    else:
        build_lane_failure_suite(args.probe, args.output)
