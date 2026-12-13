"""Pin independently regenerated architectural records and shared ceilings."""

import json
from pathlib import Path
import shutil
import sys
import tempfile

from spendguard.analyze.assurance.architectural_fitness import (
    load_architectural_fitness_baseline,
    architectural_complexity_record_path,
    ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY,
    ARCHITECTURAL_JSON_SUFFIX,
    measure_architectural_complexity,
    measure_architectural_duplication,
    regenerate_architectural_complexity_baseline,
    run_architectural_fitness_gate,
)

FITNESS_COMPOSITION_PACKAGE = Path("src/spendguard")
FITNESS_COMPOSITION_BASELINE = "architectural_fitness_baseline.json"
FITNESS_COMPOSITION_BACKUP_SUFFIX = "~"
FITNESS_COMPOSITION_BACKUP_SENTINEL = "prior backup remains untouched"
FITNESS_COMPOSITION_NAMES = ("composition_alpha.py", "composition_beta.py")
FITNESS_COMPOSITION_LINE_COUNT = 20
FITNESS_COMPOSITION_SIMILARITY_LINES = 4
FITNESS_COMPOSITION_SOURCE = "def composition_example(value):\n" + "".join(
    f"    value += {number}\n" for number in range(1, FITNESS_COMPOSITION_LINE_COUNT + 1)
) + "    return value\n"
FITNESS_COMPOSITION_WORSE = "def composition_initial(value):\n    if value:\n        return 1\n    return 0\n"
FITNESS_COMPOSITION_REVIEW = "Reviewed independent fixture addition"
FITNESS_COMPOSITION_REVIEW_PREFIX = "reviewed_composition_"
FITNESS_COMPOSITION_LONG_COMPONENT = "deep_source_component_" * 5
FITNESS_COMPOSITION_LONG_FILENAME = "long_source_name_" * 4 + ".py"
FITNESS_COMPOSITION_PATH_MINIMUM_LENGTH = 130
FITNESS_COMPOSITION_COMPONENT_BYTE_LIMIT = 255


def prepare_fitness_composition_tree(root):
    package = root / FITNESS_COMPOSITION_PACKAGE
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    baseline = {
        "source_root": FITNESS_COMPOSITION_PACKAGE.as_posix(),
        "package": FITNESS_COMPOSITION_PACKAGE.name,
        "complexity": {"measured_python_minors": [], "interpreters": {}},
        "duplication_options": {"min_lines": FITNESS_COMPOSITION_SIMILARITY_LINES, "ignore_comments": True, "ignore_docstrings": True,
                                "ignore_imports": True, "ignore_signatures": True},
        "duplication": {"duplicate_lines": 0, "groups": 0},
    }
    minor = ".".join(map(str, sys.version_info[:2]))
    measured = measure_architectural_complexity(root, baseline)
    baseline["complexity"] = {"measured_python_minors": [minor], "interpreters": {minor: {
        "files": measured,
        "measured_extremes": {"max_cc": max(row["max_cc"] for row in measured.values()),
                              "mi": min(row["mi"] for row in measured.values())},
    }}}
    (package / FITNESS_COMPOSITION_BASELINE).write_text(json.dumps(baseline))
    (package / (FITNESS_COMPOSITION_BASELINE + FITNESS_COMPOSITION_BACKUP_SUFFIX)).write_text(FITNESS_COMPOSITION_BACKUP_SENTINEL)
    return package


def snapshot_fitness_composition_tree(root):
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_fitness_composition_shared_ceiling_and_ratchet():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = prepare_fitness_composition_tree(root)
        baseline = load_architectural_fitness_baseline(root)
        minor = ".".join(map(str, sys.version_info[:2]))
        records = baseline["complexity"]["interpreters"][minor]["files"]
        initial = (package / "__init__.py").relative_to(root).as_posix()
        assert initial in records
        assert baseline["complexity"]["interpreters"][minor]["measured_extremes"] == {
            "max_cc": max(row["max_cc"] for row in records.values()),
            "mi": min(row["mi"] for row in records.values()),
        }
        (package / "__init__.py").write_text(FITNESS_COMPOSITION_WORSE)
        result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
        assert result.status == "FAIL" and initial in str(result.evidence), result
        (package / "__init__.py").unlink()
        (package / FITNESS_COMPOSITION_NAMES[0]).write_text(FITNESS_COMPOSITION_SOURCE)
        result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
        assert result.status == "FAIL" and initial in str(result.evidence), result
        for name in FITNESS_COMPOSITION_NAMES:
            path = package / name
            path.write_text(FITNESS_COMPOSITION_SOURCE)
            other = package / next(item for item in FITNESS_COMPOSITION_NAMES if item != name)
            if other.exists():
                other.unlink()
            assert run_architectural_fitness_gate(context={"repo_root": root}, invariant="duplication").status == "PASS"
        (package / FITNESS_COMPOSITION_NAMES[0]).write_text(FITNESS_COMPOSITION_SOURCE)
        combined = measure_architectural_duplication(root, baseline)
        assert combined["duplicate_lines"] > baseline["duplication"]["duplicate_lines"]
        assert run_architectural_fitness_gate(context={"repo_root": root}, invariant="duplication").status == "FAIL"


def test_fitness_composition_independent_writer_merge():
    with tempfile.TemporaryDirectory() as directory:
        parent = Path(directory)
        original = parent / "original"
        prepare_fitness_composition_tree(original)
        initial = snapshot_fitness_composition_tree(original)
        changes = []
        branches = []
        for name in FITNESS_COMPOSITION_NAMES:
            branch = parent / name
            shutil.copytree(original, branch)
            source = branch / FITNESS_COMPOSITION_PACKAGE / name
            source.write_text(FITNESS_COMPOSITION_SOURCE)
            before = snapshot_fitness_composition_tree(branch)
            regenerate_architectural_complexity_baseline(
                branch, justification=FITNESS_COMPOSITION_REVIEW,
                justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + source.stem,
            )
            after = snapshot_fitness_composition_tree(branch)
            changes.append({path for path in after if after[path] != before.get(path)})
            branches.append(branch)
        assert changes[0].isdisjoint(changes[1]), changes
        assert all(FITNESS_COMPOSITION_PACKAGE / FITNESS_COMPOSITION_BASELINE not in change for change in changes), changes
        merged = parent / "merged"
        shutil.copytree(original, merged)
        for name, branch, changed in zip(FITNESS_COMPOSITION_NAMES, branches, changes):
            shutil.copy2(branch / FITNESS_COMPOSITION_PACKAGE / name, merged / FITNESS_COMPOSITION_PACKAGE / name)
            for relative in changed:
                target = merged / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(branch / relative, target)
        assert snapshot_fitness_composition_tree(original) == initial
        assert run_architectural_fitness_gate(context={"repo_root": merged}, invariant="complexity").status == "PASS"


def test_fitness_composition_deep_source_round_trip():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = prepare_fitness_composition_tree(root)
        source = package / FITNESS_COMPOSITION_LONG_COMPONENT / FITNESS_COMPOSITION_LONG_FILENAME
        source.parent.mkdir()
        source.write_text(FITNESS_COMPOSITION_SOURCE)
        relative = source.relative_to(root).as_posix()
        assert len(relative) > FITNESS_COMPOSITION_PATH_MINIMUM_LENGTH
        assert all(len(part.encode()) < FITNESS_COMPOSITION_COMPONENT_BYTE_LIMIT for part in source.parts)
        regenerate_architectural_complexity_baseline(
            root, justification=FITNESS_COMPOSITION_REVIEW,
            justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + "deep",
        )
        minor = ".".join(map(str, sys.version_info[:2]))
        record = architectural_complexity_record_path(package, minor, relative)
        assert record == package / ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY / minor / (relative + ARCHITECTURAL_JSON_SUFFIX)
        assert record.is_file()
        assert relative in load_architectural_fitness_baseline(root)["complexity"]["interpreters"][minor]["files"]


if __name__ == "__main__":
    test_fitness_composition_shared_ceiling_and_ratchet()
    print("ratchet, stale record, loaded shape and shared ceiling: PASS")
    test_fitness_composition_independent_writer_merge()
    print("independent writer merge: PASS")
    test_fitness_composition_deep_source_round_trip()
    print("deep source record round trip: PASS")
