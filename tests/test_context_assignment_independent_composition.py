"""Prove independent context facts compose and malformed facts fail closed."""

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
    assignment = root / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / ASSIGNMENT_FIXTURE_DIRECTORY / (source.as_posix() + ASSIGNMENT_FIXTURE_SUFFIX)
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


def test_context_assignment_branches_compose():
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory) / "base"
        context_composition_fixture(base)
        left, right, union = (Path(directory) / name for name in ("left", "right", "union"))
        for root in (left, right, union):
            shutil.copytree(base, root)
        left_files = {path.relative_to(left) for path in context_composition_add(left, "branch_p")}
        right_files = {path.relative_to(right) for path in context_composition_add(right, "branch_q")}
        assert left_files.isdisjoint(right_files)
        for origin, paths in ((left, left_files), (right, right_files)):
            for relative in paths:
                target = union / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(origin / relative, target)
        registry = fitness.load_architectural_context_registry(union)
        assert set(registry["contexts"][0]["backing_modules"]) == {"branch_p", "branch_q"}
        assert fitness.measure_architectural_boundary_violations({"spendguard.branch_p": {"spendguard.branch_q"}}, registry) == ([], [])


def test_context_assignment_missing_reports_source_and_fact():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        context_composition_fixture(root)
        source, assignment = context_composition_add(root, "missing")
        assignment.unlink()
        context_composition_reject(root, source, assignment)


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
        context_composition_add(root, "duplicate")
        path = package / ASSIGNMENT_FIXTURE_REGISTRY
        registry = json.loads(path.read_text())
        registry["contexts"][0]["backing_modules"] = ["duplicate"]
        path.write_text(json.dumps(registry))
        context_composition_reject(root, "duplicate")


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
    test_context_assignment_invalid_files_are_rejected()
    test_context_assignment_deep_path_round_trips()
    print("context assignment composition: PASS")
