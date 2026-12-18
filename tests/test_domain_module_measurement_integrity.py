"""Prove module assignments and independent complexity records compose safely.

Owner decision, 2026-12-12: removing a source file, its assignment, and its
measurement together is deliberate and passes; partial deletion must fail.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-domain-module-measurement-integrity-")

import ast
import json
from pathlib import Path
import shutil
import sys
import tempfile

from spendguard.analyze.assurance.architectural_fitness import (
    architectural_context_assignment_path,
    load_architectural_context_registry,
    load_architectural_fitness_baseline,
    measure_architectural_complexity,
    run_architectural_fitness_gate,
    select_architectural_interpreter_baseline,
)

MODULE_PROOF_ROOT = Path(__file__).resolve().parents[1]
MODULE_PROOF_PACKAGE = Path("src/spendguard")
MODULE_PROOF_SKELETON = MODULE_PROOF_ROOT / "tests/test_domain_context_skeleton.py"
MODULE_PROOF_REGISTRY = "domain_context_registry.json"
MODULE_PROOF_BASELINE = "architectural_fitness_baseline.json"
MODULE_PROOF_ADDITIONS = ("fixture_module_composition_alpha", "fixture_module_composition_beta")
MODULE_PROOF_SOURCE = "VALUE = None\n"
MODULE_PROOF_COLLISION = "fixture_module_collision"
MODULE_PROOF_CORRECTIONS = {
    "configuration": ("CORRECTED_CONFIGURATION_MODULE", "ISOLATED_SQLITE_AUDIT_MODULE", "LEDGER_THREAD_POOL_REAPER_MODULE", "DECLARED_METERED_CONFIGURATION_MODULE"),
    "token_operations": ("CORRECTED_TOKEN_OPERATIONS_MODULE", "STORM_REALTIME_WAIT_MODULE"),
    "spend_capture": ("URLLIB_CAPTURE_CLEANUP_MODULE", "REALTIME_APPEND_MODULE"),
    "measurement": ("USAGE_BANK_MEASUREMENT_MODULE",),
    "reconciliation": ("REALTIME_FLOOR_MODULE",),
    "money_ledger": ("DEADLETTER_OUTCOMES_MODULE",),
    "admission": ("COST_KIND_REPAIR_MODULE", "SAMPLE_JUDGING_MODULE", "BILLED_CEILING_SCOPE_MODULE", "BILLED_CEILING_DOOR_MODULE"),
    "reference_data": ("REQUEST_BILLED_BOUND_MODULE",),
}
MODULE_PROOF_RECONCILIATION = "analyze.reconciliation.trust_source_split"


def module_proof_correction_module(context_id):
    if context_id == "reconciliation":
        return MODULE_PROOF_RECONCILIATION
    return context_id


def module_proof_partition_guard(root, ignore_counts=False):
    """Run the actual partition assertion on the scratch registry and tree."""
    tree = ast.parse(MODULE_PROOF_SKELETON.read_text())
    tree.body = [node for node in tree.body if not isinstance(node, ast.Expr)]
    namespace = {"__file__": str(MODULE_PROOF_SKELETON)}
    exec(compile(tree, str(MODULE_PROOF_SKELETON), "exec"), namespace)
    package = root / MODULE_PROOF_PACKAGE
    namespace["PACKAGE_ROOT"] = package
    namespace["REPOSITORY_ROOT"] = root
    namespace["REGISTRY_PATH"] = package / MODULE_PROOF_REGISTRY
    namespace["SANCTIONED_INFRASTRUCTURE_GAPS"] = set()
    for context_id, constants in MODULE_PROOF_CORRECTIONS.items():
        for constant in constants:
            namespace[constant] = module_proof_correction_module(context_id)
    if ignore_counts:
        registry = load_architectural_context_registry(root)
        namespace["EXPECTED_TAXONOMY_CORPUS_COUNT"] = sum(len(row["backing_modules"]) for row in registry["contexts"])
        namespace["EXPECTED_LIVE_CORPUS_COUNT"] = sum(1 for path in package.rglob("*.py") if path == package / "__init__.py" or path.name != "__init__.py")
    namespace["test_registry_partitions_every_top_level_module_and_pins_corrections"]()


def module_proof_prepare(root):
    """Build and measure a small package and each independent addition."""
    package = root / MODULE_PROOF_PACKAGE
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    baseline_path = package / MODULE_PROOF_BASELINE
    baseline_path.write_text(json.dumps({
        "source_root": MODULE_PROOF_PACKAGE.as_posix(),
        "package": MODULE_PROOF_PACKAGE.name,
        "complexity": {"measured_python_minors": [], "interpreters": {}},
    }))
    contexts = []
    for context_id in MODULE_PROOF_CORRECTIONS:
        module = module_proof_correction_module(context_id)
        source = package.joinpath(*module.split(".")).with_suffix(".py")
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(MODULE_PROOF_SOURCE)
        contexts.append({"id": context_id, "published_names": []})
        module_proof_write_assignment(package, module, context_id)
    module_proof_write_assignment(package, "__init__", contexts[0]["id"])
    (package / MODULE_PROOF_REGISTRY).write_text(json.dumps({"contexts": contexts, "unassigned_modules": []}))
    baseline = load_architectural_fitness_baseline(root)
    measured_files = measure_architectural_complexity(root, baseline)
    minor = ".".join(map(str, sys.version_info[:2]))
    baseline["complexity"]["measured_python_minors"] = [minor]
    baseline["complexity"]["interpreters"] = {minor: {
        "files": measured_files,
        "measured_extremes": {
            "max_cc": max(metrics["max_cc"] for metrics in measured_files.values()),
            "mi": min(metrics["mi"] for metrics in measured_files.values()),
        },
    }}
    baseline_path.write_text(json.dumps(baseline))
    with tempfile.TemporaryDirectory() as measurement_directory:
        measurement_root = Path(measurement_directory)
        measurement_package = measurement_root / MODULE_PROOF_PACKAGE
        measurement_package.mkdir(parents=True)
        (measurement_package / "__init__.py").write_text("")
        settings = baseline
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
        module_proof_write_assignment(package, name, registry["contexts"][0]["id"])
        records[(MODULE_PROOF_PACKAGE / f"{name}.py").as_posix()] = measured[(MODULE_PROOF_PACKAGE / f"{name}.py").as_posix()]
    registry_path.write_text(json.dumps(registry))
    baseline_path.write_text(json.dumps(settings))


def module_proof_assignment_path(package, module):
    source = (MODULE_PROOF_PACKAGE / (module.replace(".", "/") + ".py")).as_posix()
    return architectural_context_assignment_path(package, source)


def module_proof_write_assignment(package, module, context):
    path = module_proof_assignment_path(package, module)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"context_id": context}))


def test_removed_module_and_assignment_leave_failing_measurement():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package, measured = module_proof_prepare(root)
        name = MODULE_PROOF_ADDITIONS[0]
        module_proof_add(package, measured, (name,))
        (package / f"{name}.py").unlink()
        registry_path = package / MODULE_PROOF_REGISTRY
        registry = json.loads(registry_path.read_text())
        module_proof_assignment_path(package, name).unlink()
        registry_path.write_text(json.dumps(registry))
        module_proof_partition_guard(root, ignore_counts=True)
        result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
        assert result.status == "FAIL" and name in str(result.evidence), result


def test_complete_module_deletion_passes_partition_and_fitness():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package, measured = module_proof_prepare(root)
        name = MODULE_PROOF_ADDITIONS[0]
        module_proof_add(package, measured, (name,))
        (package / f"{name}.py").unlink()
        registry_path = package / MODULE_PROOF_REGISTRY
        registry = json.loads(registry_path.read_text())
        module_proof_assignment_path(package, name).unlink()
        registry_path.write_text(json.dumps(registry))
        baseline_path = package / MODULE_PROOF_BASELINE
        baseline = json.loads(baseline_path.read_text())
        del select_architectural_interpreter_baseline(baseline)["files"][(MODULE_PROOF_PACKAGE / f"{name}.py").as_posix()]
        baseline_path.write_text(json.dumps(baseline))
        module_proof_partition_guard(root, ignore_counts=True)
        result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
        assert result.status == "PASS", result


def test_undeclared_minor_is_unreviewed_by_fitness_gate():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package, _ = module_proof_prepare(root)
        module_proof_partition_guard(root)
        baseline_path = package / MODULE_PROOF_BASELINE
        baseline = json.loads(baseline_path.read_text())
        baseline["complexity"]["measured_python_minors"] = []
        baseline_path.write_text(json.dumps(baseline))
        result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
        assert result.status == "UNREVIEWED", result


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
        except (AssertionError, ValueError) as error:
            if isinstance(error, ValueError):
                assert MODULE_PROOF_ADDITIONS[0] in str(error), error
            result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
            assert result.status == "FAIL", result
            return
        raise AssertionError("unassigned live module accepted")


def test_assignment_without_module_fails_partition():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package, _ = module_proof_prepare(root)
        registry_path = package / MODULE_PROOF_REGISTRY
        registry = json.loads(registry_path.read_text())
        module_proof_write_assignment(package, MODULE_PROOF_ADDITIONS[0], registry["contexts"][0]["id"])
        registry_path.write_text(json.dumps(registry))
        try:
            module_proof_partition_guard(root, ignore_counts=True)
        except (AssertionError, ValueError) as error:
            if isinstance(error, ValueError):
                assert MODULE_PROOF_ADDITIONS[0] in str(error), error
            result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
            assert result.status == "PASS", result
            return
        raise AssertionError("assignment without module accepted")


def test_colliding_module_paths_are_not_silently_dropped():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package, _ = module_proof_prepare(root)
        module_proof_partition_guard(root)
        settings = load_architectural_fitness_baseline(root)
        flat = package / f"{MODULE_PROOF_COLLISION}.py"
        nested = package / MODULE_PROOF_COLLISION / "__init__.py"
        flat.write_text(MODULE_PROOF_SOURCE)
        nested.parent.mkdir()
        nested.write_text(MODULE_PROOF_SOURCE)
        try:
            measured = measure_architectural_complexity(root, settings)
        except ValueError as error:
            assert str(flat) in str(error) and str(nested) in str(error), error
            settings["complexity"]["measured_python_minors"] = [".".join(map(str, sys.version_info[:2]))]
            (package / MODULE_PROOF_BASELINE).write_text(json.dumps(settings))
            result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
            assert result.status == "FAIL" and str(flat) in result.detail and str(nested) in result.detail, result
        else:
            assert flat.relative_to(root).as_posix() in measured
            assert nested.relative_to(root).as_posix() in measured


def test_fixture_preparation_declares_running_minor_independently():
    global load_architectural_fitness_baseline
    original = load_architectural_fitness_baseline
    def baseline_without_running_minor(root):
        baseline = original(root)
        minor = ".".join(map(str, sys.version_info[:2]))
        baseline["complexity"]["measured_python_minors"] = []
        baseline["complexity"]["interpreters"].pop(minor, None)
        return baseline
    try:
        load_architectural_fitness_baseline = baseline_without_running_minor
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package, _ = module_proof_prepare(root)
            baseline = json.loads((package / MODULE_PROOF_BASELINE).read_text())
            assert select_architectural_interpreter_baseline(baseline)["files"]
            module_proof_partition_guard(root)
            result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
            assert result.status == "PASS", result
    finally:
        load_architectural_fitness_baseline = original


if __name__ == "__main__":
    test_removed_module_and_assignment_leave_failing_measurement()
    test_complete_module_deletion_passes_partition_and_fitness()
    test_undeclared_minor_is_unreviewed_by_fitness_gate()
    test_independent_measured_additions_compose_without_count_edits()
    test_unassigned_live_module_fails_partition()
    test_assignment_without_module_fails_partition()
    test_colliding_module_paths_are_not_silently_dropped()
    test_fixture_preparation_declares_running_minor_independently()
    print("module measurement integrity: PASS")
