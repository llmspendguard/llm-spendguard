"""Prove independent context facts compose and malformed facts fail closed."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-context-assignment-independent-composition-")

import json
from pathlib import Path
import shutil
import tempfile

from spendguard.analyze.assurance import architectural_fitness as fitness

ASSIGNMENT_FIXTURE_CONTEXT = "fixture_context"
ASSIGNMENT_FIXTURE_REGISTRY = "domain_context_registry.json"
ASSIGNMENT_FIXTURE_DIRECTORY = "domain_context_assignments"
ASSIGNMENT_FIXTURE_KEY = "context_id"
ASSIGNMENT_FIXTURE_SUFFIX = ".json"
ASSIGNMENT_FIXTURE_SOURCE = "VALUE = None\n"
ASSIGNMENT_FIXTURE_DEPTH = 12
ASSIGNMENT_GATE_MODULES = ("__init__", "foundation", "application")
ASSIGNMENT_GATE_INVARIANTS = ("cycles", "layers", "boundaries")


def context_composition_fixture(root):
    package = root / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
    package.mkdir(parents=True)
    (package / ASSIGNMENT_FIXTURE_REGISTRY).write_text(json.dumps({
        "contexts": [{"id": ASSIGNMENT_FIXTURE_CONTEXT, "surface_module": "spendguard.fixture"}],
        "unassigned_modules": [],
    }))
    return package


def context_composition_add(root, module, context=ASSIGNMENT_FIXTURE_CONTEXT):
    source = fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / (module.replace(".", "/") + ".py")
    path = root / source
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ASSIGNMENT_FIXTURE_SOURCE)
    assignment = root / fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT / ASSIGNMENT_FIXTURE_DIRECTORY / (source.as_posix() + ASSIGNMENT_FIXTURE_SUFFIX)
    assignment.parent.mkdir(parents=True, exist_ok=True)
    assignment.write_text(json.dumps({ASSIGNMENT_FIXTURE_KEY: context}))
    return path, assignment


def context_composition_reject(root, *names):
    try:
        fitness.load_architectural_context_registry(root)
    except ValueError as error:
        assert all(str(name) in str(error) for name in names), error
    else:
        raise AssertionError(f"Accepted invalid assignment: {names}")


def context_composition_tree_snapshot(root):
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def context_composition_gate_fixture(root):
    package = context_composition_fixture(root)
    for module in ASSIGNMENT_GATE_MODULES:
        context_composition_add(root, module)
    settings = {
        "source_root": str(fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT), "package": "spendguard",
        "recorded_cyclic_edges": [], "recorded_dynamic_spendguard_imports": [],
        "max_largest_scc_size": 0, "max_cyclic_edge_count": 0, "max_legacy_shim_count": 0,
        "recorded_cross_context_nonsurface_imports": [],
        "layer_contract": {"independent_foundations": ["spendguard.foundation"], "reason": "fixture"},
    }
    (package / fitness.ARCHITECTURAL_BASELINE_RESOURCE).write_text(json.dumps(settings))


def test_context_assignment_branches_compose():
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory) / "base"
        context_composition_gate_fixture(base)
        left, right, union = (Path(directory) / name for name in ("left", "right", "union"))
        for root in (left, right, union):
            shutil.copytree(base, root)
        before = context_composition_tree_snapshot(base)
        context_composition_add(left, "branch_p")
        context_composition_add(right, "branch_q")
        left_after = context_composition_tree_snapshot(left)
        right_after = context_composition_tree_snapshot(right)
        left_files = {path for path in before.keys() | left_after.keys() if before.get(path) != left_after.get(path)}
        right_files = {path for path in before.keys() | right_after.keys() if before.get(path) != right_after.get(path)}
        assert left_files.isdisjoint(right_files)
        for origin, paths in ((left, left_files), (right, right_files)):
            for relative in paths:
                target = union / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(origin / relative, target)
        for root in (left, right, union):
            for invariant in ASSIGNMENT_GATE_INVARIANTS:
                result = fitness.run_architectural_fitness_gate(context={"repo_root": root}, invariant=invariant)
                assert result.status == "PASS", (root, invariant, result)
        registry = fitness.load_architectural_context_registry(union)
        assert set(registry["contexts"][0]["backing_modules"]) == set(ASSIGNMENT_GATE_MODULES) | {"branch_p", "branch_q"}
        assert fitness.measure_architectural_boundary_violations({"spendguard.branch_p": {"spendguard.branch_q"}}, registry) == ([], [])


def test_context_assignment_missing_reports_source_and_fact():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        context_composition_fixture(root)
        source, assignment = context_composition_add(root, "missing")
        assignment.unlink()
        context_composition_reject(root, source, assignment, json.dumps({fitness.ARCHITECTURAL_CONTEXT_ASSIGNMENT_KEY: ASSIGNMENT_FIXTURE_CONTEXT}), str([ASSIGNMENT_FIXTURE_CONTEXT]))


def test_context_assignment_orphan_reports_module():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        context_composition_fixture(root)
        source, _ = context_composition_add(root, "orphan")
        source.unlink()
        context_composition_reject(root, "orphan")


def test_context_assignment_unknown_context_reports_both():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        context_composition_fixture(root)
        context_composition_add(root, "unknown", "missing_context")
        context_composition_reject(root, "unknown", "missing_context")


def test_context_assignment_inline_duplicate_is_rejected():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = context_composition_fixture(root)
        _, assignment = context_composition_add(root, "duplicate")
        path = package / ASSIGNMENT_FIXTURE_REGISTRY
        registry = json.loads(path.read_text())
        registry["contexts"][0]["backing_modules"] = ["duplicate"]
        path.write_text(json.dumps(registry))
        context_composition_reject(root, "duplicate", assignment, "Inline")


def test_context_assignment_inline_without_file_is_rejected():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = context_composition_fixture(root)
        _, assignment = context_composition_add(root, "inline_only")
        assignment.unlink()
        path = package / ASSIGNMENT_FIXTURE_REGISTRY
        registry = json.loads(path.read_text())
        registry["contexts"][0]["backing_modules"] = ["inline_only"]
        path.write_text(json.dumps(registry))
        context_composition_reject(root, "inline_only", assignment)


def test_context_assignment_nested_initializer_is_rejected():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        context_composition_fixture(root)
        _, assignment = context_composition_add(root, "nested.__init__")
        context_composition_reject(root, "nested.__init__", assignment)


def test_context_assignment_invalid_files_are_rejected():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        context_composition_fixture(root)
        _, path = context_composition_add(root, "invalid")
        for bad in (path.with_suffix(".txt"), path):
            path.unlink(missing_ok=True)
            bad.write_text("not json")
            context_composition_reject(root, bad)
            bad.unlink()


def test_context_assignment_invalid_facts_fail_real_boundaries_gate():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = root / "inline"
        context_composition_gate_fixture(package)
        registry_path = package / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / ASSIGNMENT_FIXTURE_REGISTRY
        registry = json.loads(registry_path.read_text())
        registry["contexts"][0]["backing_modules"] = ["foundation"]
        registry_path.write_text(json.dumps(registry))
        evidence = fitness.run_architectural_fitness_gate(context={"repo_root": package}, invariant="boundaries")
        assert evidence.status == "FAIL" and "foundation" in evidence.detail, evidence
        outside = root / "outside"
        context_composition_gate_fixture(outside)
        _, assignment = context_composition_add(outside, "nested.__init__")
        evidence = fitness.run_architectural_fitness_gate(context={"repo_root": outside}, invariant="boundaries")
        assert evidence.status == "FAIL" and str(assignment) in evidence.detail, evidence


def test_context_assignment_deep_path_round_trips():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        context_composition_fixture(root)
        module = ".".join(("long_fixture_segment",) * ASSIGNMENT_FIXTURE_DEPTH + ("deep_module",))
        context_composition_add(root, module)
        assert fitness.load_architectural_context_registry(root)["contexts"][0]["backing_modules"] == [module]


if __name__ == "__main__":
    test_context_assignment_branches_compose()
    test_context_assignment_missing_reports_source_and_fact()
    test_context_assignment_orphan_reports_module()
    test_context_assignment_unknown_context_reports_both()
    test_context_assignment_inline_duplicate_is_rejected()
    test_context_assignment_inline_without_file_is_rejected()
    test_context_assignment_nested_initializer_is_rejected()
    test_context_assignment_invalid_files_are_rejected()
    test_context_assignment_invalid_facts_fail_real_boundaries_gate()
    test_context_assignment_deep_path_round_trips()
    print("context assignment composition: PASS")
