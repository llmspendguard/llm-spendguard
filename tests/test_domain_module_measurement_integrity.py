"""Prove module assignments and independent complexity records compose safely."""

import ast
import json
from pathlib import Path
import shutil
import tempfile

from spendguard.architectural_fitness import (
    load_architectural_fitness_baseline,
    measure_architectural_complexity,
    run_architectural_fitness_gate,
    select_architectural_interpreter_baseline,
    collect_architectural_source_units,
)
from test_architectural_fitness_guards import write_architectural_flat_module_fixture

MODULE_PROOF_ROOT = Path(__file__).resolve().parents[1]
MODULE_PROOF_PACKAGE = Path("src/spendguard")
MODULE_PROOF_SKELETON = MODULE_PROOF_ROOT / "tests/test_domain_context_skeleton.py"
MODULE_PROOF_REGISTRY = "domain_context_registry.json"
MODULE_PROOF_BASELINE = "architectural_fitness_baseline.json"
MODULE_PROOF_ADDITIONS = ("fixture_module_composition_alpha", "fixture_module_composition_beta")
MODULE_PROOF_SOURCE = "VALUE = None\n"


def module_proof_partition_guard(root, ignore_counts=False):
    """Run the actual partition assertion on the scratch registry and tree."""
    tree = ast.parse(MODULE_PROOF_SKELETON.read_text())
    tree.body = [node for node in tree.body if not isinstance(node, ast.Expr)]
    namespace = {"__file__": str(MODULE_PROOF_SKELETON)}
    exec(compile(tree, str(MODULE_PROOF_SKELETON), "exec"), namespace)
    package = root / MODULE_PROOF_PACKAGE
    namespace["PACKAGE_ROOT"] = package
    namespace["REGISTRY_PATH"] = package / MODULE_PROOF_REGISTRY
    if ignore_counts:
        registry = json.loads(namespace["REGISTRY_PATH"].read_text())
        namespace["EXPECTED_TAXONOMY_CORPUS_COUNT"] = sum(len(row["backing_modules"]) for row in registry["contexts"])
        namespace["EXPECTED_LIVE_CORPUS_COUNT"] = sum(1 for path in package.rglob("*.py") if path == package / "__init__.py" or path.name != "__init__.py")
    namespace["test_registry_partitions_every_top_level_module_and_pins_corrections"]()


def module_proof_prepare(root):
    """Copy the actual package and separately measure each independent addition."""
    package = root / MODULE_PROOF_PACKAGE
    shutil.copytree(MODULE_PROOF_ROOT / MODULE_PROOF_PACKAGE, package, ignore=shutil.ignore_patterns("__pycache__"))
    baseline_path = package / MODULE_PROOF_BASELINE
    baseline = load_architectural_fitness_baseline(root)
    live = {path.relative_to(root).as_posix() for path, _ in collect_architectural_source_units(root, baseline).values()}
    records = select_architectural_interpreter_baseline(baseline)["files"]
    for stale in set(records) - live:
        del records[stale]
    baseline_path.write_text(json.dumps(baseline))
    with tempfile.TemporaryDirectory() as measurement_directory:
        measurement_root = Path(measurement_directory)
        settings, measurement_package = write_architectural_flat_module_fixture(measurement_root, ())
        measured = {}
        for name in MODULE_PROOF_ADDITIONS:
            source = measurement_package / f"{name}.py"
            source.write_text(MODULE_PROOF_SOURCE)
            measured.update(measure_architectural_complexity(measurement_root, settings))
            source.unlink()
        measured.pop((MODULE_PROOF_PACKAGE / "__init__.py").as_posix())
    return package, measured


def module_proof_add(package, measured, names):
    registry_path = package / MODULE_PROOF_REGISTRY
    baseline_path = package / MODULE_PROOF_BASELINE
    registry = json.loads(registry_path.read_text())
    settings = json.loads(baseline_path.read_text())
    records = select_architectural_interpreter_baseline(settings)["files"]
    for name in names:
        (package / f"{name}.py").write_text(MODULE_PROOF_SOURCE)
        registry["contexts"][0]["backing_modules"].append(name)
        records[(MODULE_PROOF_PACKAGE / f"{name}.py").as_posix()] = measured[(MODULE_PROOF_PACKAGE / f"{name}.py").as_posix()]
    registry_path.write_text(json.dumps(registry))
    baseline_path.write_text(json.dumps(settings))


def test_removed_module_and_assignment_leave_failing_measurement():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package, measured = module_proof_prepare(root)
        name = MODULE_PROOF_ADDITIONS[0]
        module_proof_add(package, measured, (name,))
        (package / f"{name}.py").unlink()
        registry_path = package / MODULE_PROOF_REGISTRY
        registry = json.loads(registry_path.read_text())
        registry["contexts"][0]["backing_modules"].remove(name)
        registry_path.write_text(json.dumps(registry))
        module_proof_partition_guard(root, ignore_counts=True)
        result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
        assert result.status == "FAIL" and name in str(result.evidence), result


def test_independent_measured_additions_compose_without_count_edits():
    with tempfile.TemporaryDirectory() as directory:
        fixture_root = Path(directory)
        package, measured = module_proof_prepare(fixture_root / "original")
        for index, names in enumerate((*((name,) for name in MODULE_PROOF_ADDITIONS), MODULE_PROOF_ADDITIONS)):
            root = fixture_root / str(index)
            shutil.copytree(fixture_root / "original", root)
            module_proof_add(root / MODULE_PROOF_PACKAGE, measured, names)
            module_proof_partition_guard(root)
            result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
            assert result.status == "PASS", result


def test_unassigned_live_module_fails_partition():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package, _ = module_proof_prepare(root)
        (package / f"{MODULE_PROOF_ADDITIONS[0]}.py").write_text(MODULE_PROOF_SOURCE)
        try:
            module_proof_partition_guard(root, ignore_counts=True)
        except AssertionError:
            return
        raise AssertionError("unassigned live module accepted")


def test_assignment_without_module_fails_partition():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package, _ = module_proof_prepare(root)
        registry_path = package / MODULE_PROOF_REGISTRY
        registry = json.loads(registry_path.read_text())
        registry["contexts"][0]["backing_modules"].append(MODULE_PROOF_ADDITIONS[0])
        registry_path.write_text(json.dumps(registry))
        try:
            module_proof_partition_guard(root, ignore_counts=True)
        except AssertionError:
            return
        raise AssertionError("assignment without module accepted")


if __name__ == "__main__":
    test_removed_module_and_assignment_leave_failing_measurement()
    test_independent_measured_additions_compose_without_count_edits()
    test_unassigned_live_module_fails_partition()
    test_assignment_without_module_fails_partition()
    print("module measurement integrity: PASS")
