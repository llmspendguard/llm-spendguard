"""Pin independently regenerated architectural records and shared ceilings."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-fitness-independent-record-composition-")

import json
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
from unittest.mock import Mock, patch

from spendguard.analyze.assurance import architectural_fitness as fitness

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
FITNESS_COMPOSITION_IMPROVED_NAME = "composition_improved.py"
FITNESS_COMPOSITION_UNSELECTED_NAME = "composition_unselected.py"
FITNESS_COMPOSITION_LINE_COUNT = 20
FITNESS_COMPOSITION_SIMILARITY_LINES = 4
FITNESS_COMPOSITION_SOURCE = "def composition_example(value):\n" + "".join(
    f"    value += {number}\n" for number in range(1, FITNESS_COMPOSITION_LINE_COUNT + 1)
) + "    return value\n"
FITNESS_COMPOSITION_WORSE = "def composition_initial(value):\n    if value:\n        return 1\n    return 0\n"
FITNESS_COMPOSITION_BETTER = "def composition_initial(value):\n    return value\n"
FITNESS_COMPOSITION_REVIEW = "Reviewed independent fixture addition"
FITNESS_COMPOSITION_REVIEW_PREFIX = "reviewed_composition_"
FITNESS_COMPOSITION_LONG_COMPONENT = "deep_source_component_" * 5
FITNESS_COMPOSITION_LONG_FILENAME = "long_source_name_" * 4 + ".py"
FITNESS_COMPOSITION_PATH_MINIMUM_LENGTH = 130
FITNESS_COMPOSITION_COMPONENT_BYTE_LIMIT = 255
FITNESS_COMPOSITION_BAD_NUMBERS = (float("nan"), float("inf"), True)
FITNESS_COMPOSITION_VALID_METRICS = {"max_cc": 1, "mi": 100}
FITNESS_COMPOSITION_REPOSITORY = Path(__file__).resolve().parents[1]
FITNESS_COMPOSITION_MANIFEST = "capability_readiness_manifest.json"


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
        facts = root / fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT
        record = architectural_complexity_record_path(facts, minor, relative)
        assert record == facts / ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY / minor / (relative + ARCHITECTURAL_JSON_SUFFIX)
        assert record.is_file()
        assert relative in load_architectural_fitness_baseline(root)["complexity"]["interpreters"][minor]["files"]


def test_fitness_composition_invalid_numeric_records():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = prepare_fitness_composition_tree(root)
        minor = ".".join(map(str, sys.version_info[:2]))
        source = (package / "__init__.py").relative_to(root).as_posix()
        baseline_path = package / FITNESS_COMPOSITION_BASELINE
        baseline = json.loads(baseline_path.read_text())
        baseline["complexity"]["interpreters"][minor]["files"].clear()
        baseline_path.write_text(json.dumps(baseline))
        record = architectural_complexity_record_path(root / fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT, minor, source)
        record.parent.mkdir(parents=True)
        for bad_number in FITNESS_COMPOSITION_BAD_NUMBERS:
            for metric in ("max_cc", "mi"):
                values = FITNESS_COMPOSITION_VALID_METRICS.copy()
                values[metric] = bad_number
                record.write_text(json.dumps(values))
                result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
                assert result.status == "FAIL" and str(record) in result.detail, result
        record.write_text(json.dumps(["max_cc", "mi"]))
        result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
        assert result.status == "FAIL" and str(record) in result.detail, result


def test_fitness_composition_missing_declared_records():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = prepare_fitness_composition_tree(root)
        baseline_path = package / FITNESS_COMPOSITION_BASELINE
        baseline = json.loads(baseline_path.read_text())
        minor = ".".join(map(str, sys.version_info[:2]))
        baseline["complexity"]["interpreters"][minor]["files"].clear()
        baseline["complexity"]["interpreters"][minor].pop("measured_extremes")
        baseline_path.write_text(json.dumps(baseline))
        for create_directory in (False, True):
            if create_directory:
                (root / fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT / ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY).mkdir(parents=True)
            result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
            assert result.status == "FAIL" and ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY in result.detail, result
        baseline["complexity"] = {"measured_python_minors": [], "interpreters": {}}
        baseline_path.write_text(json.dumps(baseline))
        assert run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity").status == "UNREVIEWED"


def test_fitness_composition_interrupted_review_recovers():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = prepare_fitness_composition_tree(root)
        for name in FITNESS_COMPOSITION_NAMES:
            (package / name).write_text(FITNESS_COMPOSITION_SOURCE)
        original = fitness.write_architectural_complexity_fact
        writes = []

        def interrupt_fitness_record_write(package, path, value):
            if FITNESS_COMPOSITION_NAMES[1] + ARCHITECTURAL_JSON_SUFFIX == path.name:
                raise OSError("interrupted fixture write")
            original(package, path, value)
            writes.append(path)

        with patch.object(fitness, "write_architectural_complexity_fact", side_effect=interrupt_fitness_record_write):
            try:
                regenerate_architectural_complexity_baseline(root, justification=FITNESS_COMPOSITION_REVIEW,
                                                           justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + "interrupted")
            except OSError:
                pass
            else:
                raise AssertionError("writer did not interrupt")
        assert any(path.name == FITNESS_COMPOSITION_NAMES[0] + ARCHITECTURAL_JSON_SUFFIX for path in writes)
        result = run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity")
        assert (result.status == "FAIL" and "incomplete" in result.detail.lower()
                and FITNESS_COMPOSITION_REVIEW_PREFIX + "interrupted" in result.detail
                and FITNESS_COMPOSITION_NAMES[1] in result.detail), result
        regenerate_architectural_complexity_baseline(root, justification=FITNESS_COMPOSITION_REVIEW,
                                                   justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + "interrupted")
        assert run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity").status == "PASS"


def test_fitness_abandoned_staging_rejected_then_cleaned():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = prepare_fitness_composition_tree(root)
        (package / FITNESS_COMPOSITION_NAMES[0]).write_text(FITNESS_COMPOSITION_SOURCE)
        key = FITNESS_COMPOSITION_REVIEW_PREFIX + "staging"
        regenerate_architectural_complexity_baseline(root, justification=FITNESS_COMPOSITION_REVIEW, justification_key=key)
        facts = root / fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT
        for fact_directory in (facts / fitness.ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY,
                               next((facts / fitness.ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY).rglob("*.py.json")).parent):
            leftover = fact_directory / (fitness.ARCHITECTURAL_FACT_STAGING_PREFIX + "interrupted")
            leftover.write_text("incomplete")
            try:
                load_architectural_fitness_baseline(root)
            except ValueError as error:
                assert str(leftover) in str(error)
            else:
                raise AssertionError("staging file was accepted as a fact")
            regenerate_architectural_complexity_baseline(root, justification=FITNESS_COMPOSITION_REVIEW, justification_key=key)
            assert not leftover.exists()
        load_architectural_fitness_baseline(root)


def test_fitness_composition_review_key_collision_on_noop():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = prepare_fitness_composition_tree(root)
        (package / FITNESS_COMPOSITION_NAMES[0]).write_text(FITNESS_COMPOSITION_SOURCE)
        key = FITNESS_COMPOSITION_REVIEW_PREFIX + "collision"
        regenerate_architectural_complexity_baseline(root, justification=FITNESS_COMPOSITION_REVIEW, justification_key=key)
        before = snapshot_fitness_composition_tree(root)
        regenerate_architectural_complexity_baseline(root, justification=FITNESS_COMPOSITION_REVIEW, justification_key=key)
        assert snapshot_fitness_composition_tree(root) == before
        try:
            regenerate_architectural_complexity_baseline(root, justification=FITNESS_COMPOSITION_REVIEW + " changed", justification_key=key)
        except ValueError as error:
            assert key in str(error)
        else:
            raise AssertionError("different review was accepted")
        (package / FITNESS_COMPOSITION_NAMES[1]).write_text(FITNESS_COMPOSITION_SOURCE)
        try:
            regenerate_architectural_complexity_baseline(root, justification=FITNESS_COMPOSITION_REVIEW, justification_key=key)
        except ValueError as error:
            assert key in str(error)
        else:
            raise AssertionError("different record set was accepted for an existing review")


def test_fitness_composition_readiness_describes_record_storage():
    manifest = json.loads((FITNESS_COMPOSITION_REPOSITORY / FITNESS_COMPOSITION_PACKAGE / FITNESS_COMPOSITION_MANIFEST).read_text())
    item = next(row for row in manifest["items"] if row["id"] == "architecture-complexity-ratchet")
    assert ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY in item["reason"]


def test_fitness_composition_later_review_supersedes_earlier():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = prepare_fitness_composition_tree(root)
        source = package / FITNESS_COMPOSITION_NAMES[0]
        source.write_text(FITNESS_COMPOSITION_SOURCE)
        regenerate_architectural_complexity_baseline(root, justification=FITNESS_COMPOSITION_REVIEW,
                                                   justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + "first")
        source.write_text(FITNESS_COMPOSITION_WORSE)
        regenerate_architectural_complexity_baseline(root, justification=FITNESS_COMPOSITION_REVIEW,
                                                   justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + "second")
        assert run_architectural_fitness_gate(context={"repo_root": root}, invariant="complexity").status == "PASS"


def test_fitness_composition_regenerator_dispatches_reconciliation_modes():
    generator = runpy.run_path(str(FITNESS_COMPOSITION_REPOSITORY / "scripts/test/regenerate_architectural_complexity_baseline.py"))
    entry = generator["main"]
    argv = ["regenerator", "--justification", FITNESS_COMPOSITION_REVIEW, "--justification-key",
            FITNESS_COMPOSITION_REVIEW_PREFIX + "dispatch", "--reconcile-source", str(FITNESS_COMPOSITION_REPOSITORY),
            "--reconcile-files", str(FITNESS_COMPOSITION_REPOSITORY / FITNESS_COMPOSITION_PACKAGE / FITNESS_COMPOSITION_MANIFEST)]
    regenerate = Mock(return_value={"updated_files": []})
    bridge = Mock()
    with patch.dict(entry.__globals__, {"regenerate_architectural_complexity_baseline": regenerate,
                                      "reconcile_architectural_review_fork": bridge}):
        with patch.object(sys, "argv", argv):
            assert entry() == 0
            assert regenerate.call_args.kwargs["reconcile_source"] == FITNESS_COMPOSITION_REPOSITORY
        with patch.object(sys, "argv", argv[:-2] + ["--reconcile-review", FITNESS_COMPOSITION_REVIEW_PREFIX + "fork"]):
            assert entry() == 0
            assert bridge.call_args.args[2] == str(FITNESS_COMPOSITION_REPOSITORY)
            assert regenerate.call_count == 1


def test_fitness_composition_reconciles_source_and_deleted_records():
    with tempfile.TemporaryDirectory() as directory:
        parent = Path(directory)
        source_tree = parent / "source"
        package = prepare_fitness_composition_tree(source_tree)
        removed = package / FITNESS_COMPOSITION_NAMES[0]
        removed.write_text(FITNESS_COMPOSITION_SOURCE)
        improved = package / FITNESS_COMPOSITION_IMPROVED_NAME
        improved.write_text(FITNESS_COMPOSITION_WORSE)
        unselected = package / FITNESS_COMPOSITION_UNSELECTED_NAME
        unselected.write_text(FITNESS_COMPOSITION_WORSE)
        regenerate_architectural_complexity_baseline(
            source_tree, justification=FITNESS_COMPOSITION_REVIEW,
            justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + "source",
        )
        branch = parent / "branch"
        shutil.copytree(source_tree, branch)
        (branch / FITNESS_COMPOSITION_PACKAGE / removed.name).unlink()
        (branch / FITNESS_COMPOSITION_PACKAGE / improved.name).write_text(FITNESS_COMPOSITION_BETTER)
        (branch / FITNESS_COMPOSITION_PACKAGE / unselected.name).write_text(FITNESS_COMPOSITION_BETTER)
        added = branch / FITNESS_COMPOSITION_PACKAGE / FITNESS_COMPOSITION_NAMES[1]
        added.write_text(FITNESS_COMPOSITION_SOURCE)
        regenerate_architectural_complexity_baseline(
            branch, justification=FITNESS_COMPOSITION_REVIEW,
            justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + "intermediate",
        )
        minor = ".".join(map(str, sys.version_info[:2]))
        removed_source = removed.relative_to(source_tree).as_posix()
        facts = branch / fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT
        added_source = added.relative_to(branch).as_posix()
        improved_source = improved.relative_to(source_tree).as_posix()
        result = regenerate_architectural_complexity_baseline(
            branch, justification=FITNESS_COMPOSITION_REVIEW,
            justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + "reconciled",
            reconcile_source=source_tree,
            reconcile_files=[removed_source, added_source, improved_source],
        )
        assert set(result["updated_files"]) == {removed_source, added_source, improved_source}
        assert not architectural_complexity_record_path(facts, minor, removed_source).exists()
        review_dir = facts / fitness.ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY
        assert not (review_dir / (FITNESS_COMPOSITION_REVIEW_PREFIX + "intermediate.json")).exists()
        review = json.loads((review_dir / (FITNESS_COMPOSITION_REVIEW_PREFIX + "reconciled.json")).read_text())
        assert review["records"][removed_source]["new"] is None
        assert review["records"][improved_source]["new"] != review["records"][improved_source]["old"]
        assert not fitness.architectural_complexity_metrics_regress(
            review["records"][improved_source]["new"], review["records"][improved_source]["old"]
        )
        assert unselected.relative_to(source_tree).as_posix() not in review["records"]
        assert run_architectural_fitness_gate(context={"repo_root": branch}, invariant="complexity").status == "PASS"
def test_fitness_complexity_ratchet_ignores_platform_rounding():
    recorded = {"max_cc": 14, "mi": 36.17665434145438}
    same_source_other_platform = {"max_cc": 14, "mi": 36.17665434145437}
    assert not fitness.architectural_complexity_metrics_regress(same_source_other_platform, recorded)
    assert fitness.architectural_complexity_metrics_regress({"max_cc": 14, "mi": recorded["mi"] - 0.01}, recorded)
    assert fitness.architectural_complexity_metrics_regress({"max_cc": 15, "mi": recorded["mi"]}, recorded)
    assert fitness.architectural_complexity_metrics_regress(same_source_other_platform, None)


def test_fitness_composition_reconciles_divergent_reviews():
    with tempfile.TemporaryDirectory() as directory:
        parent = Path(directory)
        original = parent / "original"
        prepare_fitness_composition_tree(original)
        source_path = FITNESS_COMPOSITION_PACKAGE / FITNESS_COMPOSITION_NAMES[0]
        (original / source_path).write_text("")
        regenerate_architectural_complexity_baseline(
            original, justification=FITNESS_COMPOSITION_REVIEW,
            justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + "base")
        branches = []
        for index, content in enumerate((FITNESS_COMPOSITION_SOURCE, FITNESS_COMPOSITION_WORSE)):
            branch = parent / str(index)
            shutil.copytree(original, branch)
            (branch / source_path).write_text(content)
            regenerate_architectural_complexity_baseline(
                branch, justification=FITNESS_COMPOSITION_REVIEW,
                justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + str(index))
            branches.append(branch)
        merged = branches[1]
        reviews = fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT / fitness.ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY
        key = FITNESS_COMPOSITION_REVIEW_PREFIX + "0"
        shutil.copy2(branches[0] / reviews / (key + ARCHITECTURAL_JSON_SUFFIX), merged / reviews)
        try:
            load_architectural_fitness_baseline(merged)
        except ValueError as error:
            assert "Incomplete" in str(error)
        else:
            raise AssertionError("divergent review was accepted")
        generator = runpy.run_path(str(FITNESS_COMPOSITION_REPOSITORY / "scripts/test/regenerate_architectural_complexity_baseline.py"))
        source = source_path.as_posix()
        try:
            generator["reconcile_architectural_review_fork"](merged, FITNESS_COMPOSITION_REVIEW_PREFIX + "base", source,
                                                              FITNESS_COMPOSITION_REVIEW, FITNESS_COMPOSITION_REVIEW_PREFIX + "invalid")
        except ValueError as error:
            assert "divergent" in str(error)
        else:
            raise AssertionError("unrelated reviews were reconciled")
        generator["reconcile_architectural_review_fork"](merged, key, source, FITNESS_COMPOSITION_REVIEW,
                                                          FITNESS_COMPOSITION_REVIEW_PREFIX + "merge")
        load_architectural_fitness_baseline(merged)
        assert run_architectural_fitness_gate(context={"repo_root": merged}, invariant="complexity").status == "PASS"


def test_fitness_composition_concurrent_reviews_join_without_losing_history():
    with tempfile.TemporaryDirectory() as directory:
        parent = Path(directory)
        original = parent / "original"
        prepare_fitness_composition_tree(original)
        source_name = FITNESS_COMPOSITION_NAMES[0]
        (original / FITNESS_COMPOSITION_PACKAGE / source_name).write_text(FITNESS_COMPOSITION_SOURCE)
        regenerate_architectural_complexity_baseline(
            original, justification=FITNESS_COMPOSITION_REVIEW,
            justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + "base",
        )
        branches = []
        for name, content in zip(FITNESS_COMPOSITION_NAMES, (FITNESS_COMPOSITION_WORSE, FITNESS_COMPOSITION_WORSE + FITNESS_COMPOSITION_SOURCE)):
            branch = parent / name
            shutil.copytree(original, branch)
            (branch / FITNESS_COMPOSITION_PACKAGE / source_name).write_text(content)
            regenerate_architectural_complexity_baseline(
                branch, justification=FITNESS_COMPOSITION_REVIEW,
                justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + Path(name).stem,
            )
            branches.append(branch)
        merged = branches[0]
        review_dir = fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT / fitness.ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY
        other_review = branches[1] / review_dir / (FITNESS_COMPOSITION_REVIEW_PREFIX + Path(FITNESS_COMPOSITION_NAMES[1]).stem + ".json")
        shutil.copy2(other_review, merged / review_dir / other_review.name)
        original_reviews = {path.name: path.read_bytes() for path in (merged / review_dir).glob("*.json")}
        (merged / FITNESS_COMPOSITION_PACKAGE / source_name).write_text(
            FITNESS_COMPOSITION_WORSE + "\n" + FITNESS_COMPOSITION_SOURCE
        )
        with patch.object(fitness, "write_architectural_complexity_fact", side_effect=OSError("interrupted merge")):
            try:
                regenerate_architectural_complexity_baseline(
                    merged, justification=FITNESS_COMPOSITION_REVIEW,
                    justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + "merge",
                )
            except OSError:
                pass
            else:
                raise AssertionError("merge did not interrupt")
        regenerate_architectural_complexity_baseline(
            merged, justification=FITNESS_COMPOSITION_REVIEW,
            justification_key=FITNESS_COMPOSITION_REVIEW_PREFIX + "merge",
        )
        assert all((merged / review_dir / name).read_bytes() == value for name, value in original_reviews.items())
        assert run_architectural_fitness_gate(context={"repo_root": merged}, invariant="complexity").status == "PASS"


if __name__ == "__main__":
    test_fitness_composition_regenerator_dispatches_reconciliation_modes()
    test_fitness_composition_reconciles_source_and_deleted_records()
    test_fitness_composition_concurrent_reviews_join_without_losing_history()
    test_fitness_composition_reconciles_divergent_reviews()
    test_fitness_complexity_ratchet_ignores_platform_rounding()
    test_fitness_composition_invalid_numeric_records()
    test_fitness_composition_missing_declared_records()
    test_fitness_abandoned_staging_rejected_then_cleaned()
    test_fitness_composition_interrupted_review_recovers()
    test_fitness_composition_review_key_collision_on_noop()
    test_fitness_composition_readiness_describes_record_storage()
    test_fitness_composition_later_review_supersedes_earlier()
    test_fitness_composition_shared_ceiling_and_ratchet()
    print("ratchet, stale record, loaded shape and shared ceiling: PASS")
    test_fitness_composition_independent_writer_merge()
    print("independent writer merge: PASS")
    test_fitness_composition_deep_source_round_trip()
    print("deep source record round trip: PASS")
