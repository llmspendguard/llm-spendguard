"""Verify architectural fitness record storage and fingerprints."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-fitness-record-storage-is-lossless-")

import copy
import json
from pathlib import Path
import tempfile

from spendguard.analyze.assurance import architectural_fitness as fitness
from spendguard.analyze.assurance.capability_readiness_gates import capability_verification_fingerprint

FITNESS_REPOSITORY = Path(__file__).resolve().parents[1]
FITNESS_MANIFEST = FITNESS_REPOSITORY / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / "capability_readiness_manifest.json"
FITNESS_FACT_PATTERN = (fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT / "architectural_complexity_*/**/*.json").as_posix()
FITNESS_REVIEW_KEY = "reviewed_fingerprint_fixture"
FITNESS_ASSIGNMENT_PATTERN = "architecture/domain_context_assignments/**/*.json"
FITNESS_ASSIGNMENT_CONTEXT = "fixture_context"
FITNESS_ASSIGNMENT_SOURCE = (fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / "fixture_module.py").as_posix()


def test_fitness_record_storage_round_trip():
    minor = "fixture-minor"
    records = {
        "src/spendguard/alpha/first.py": {"max_cc": 2, "mi": 80},
        "src/spendguard/alpha/second.py": {"max_cc": 5, "mi": 70},
        "src/spendguard/beta/third.py": {"max_cc": 3, "mi": 90},
    }
    baseline = {
        "max_largest_scc_size": 12,
        "recorded_legacy_flat_modules": ["first", "second"],
        "complexity": {
            "measured_python_minors": [minor],
            "reviewed_existing": "Existing review note",
            "interpreters": {minor: {"files": records, "measured_extremes": {"max_cc": 5, "mi": 70}}},
        },
    }
    with tempfile.TemporaryDirectory() as directory:
        package = Path(directory) / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
        package.mkdir(parents=True)
        shared = copy.deepcopy(baseline)
        interpreter = shared["complexity"]["interpreters"][minor]
        interpreter.pop("files")
        interpreter.pop("measured_extremes")
        shared_path = package / fitness.ARCHITECTURAL_BASELINE_RESOURCE
        shared_path.write_text(json.dumps(shared))
        for source, metrics in records.items():
            path = fitness.architectural_complexity_record_path(Path(directory) / fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT, minor, source)
            fitness.write_architectural_complexity_fact(package, path, metrics)
        assert "files" not in json.loads(shared_path.read_text())["complexity"]["interpreters"][minor]
        assert fitness.load_architectural_fitness_baseline(directory) == baseline


def test_fitness_migration_rejects_invalid_records():
    with tempfile.TemporaryDirectory() as directory:
        package = Path(directory) / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
        package.mkdir(parents=True)
        minor = "fixture-minor"
        source = "src/spendguard/example.py"
        baseline = {"complexity": {"interpreters": {minor: {"files": {}}}}}
        (package / fitness.ARCHITECTURAL_BASELINE_RESOURCE).write_text(json.dumps(baseline))
        path = fitness.architectural_complexity_record_path(Path(directory) / fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT, minor, source)
        path.parent.mkdir(parents=True)
        for name, contents, duplicate in (
            (path, "not json", False),
            (path.with_name("invalid.json"), "{}", False),
            (path.with_name("invalid.txt"), "{}", False),
            (path, json.dumps({"max_cc": 1, "mi": 100}), True),
        ):
            name.write_text(contents)
            baseline["complexity"]["interpreters"][minor]["files"] = {source: {}} if duplicate else {}
            (package / fitness.ARCHITECTURAL_BASELINE_RESOURCE).write_text(json.dumps(baseline))
            try:
                fitness.load_architectural_fitness_baseline(directory)
            except ValueError as error:
                assert str(name) in str(error)
            else:
                raise AssertionError(f"Invalid record was accepted: {name}")
            name.unlink()


def test_fitness_fingerprint_covers_records_and_new_reviews():
    manifest = json.loads(FITNESS_MANIFEST.read_text())
    assert any(FITNESS_FACT_PATTERN in item.get("arguments", {}).get("patterns", []) for item in manifest["items"])
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        facts = root / fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT
        record = fitness.architectural_complexity_record_path(facts, "fixture-minor", "src/spendguard/example.py")
        record.parent.mkdir(parents=True)
        record.write_text("{}")
        original = capability_verification_fingerprint(root, [FITNESS_FACT_PATTERN])
        review = facts / fitness.ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY / (FITNESS_REVIEW_KEY + fitness.ARCHITECTURAL_JSON_SUFFIX)
        review.parent.mkdir()
        review.write_text(json.dumps("reviewed"))
        with_review = capability_verification_fingerprint(root, [FITNESS_FACT_PATTERN])
        assert original != with_review
        record.write_text('{"max_cc": 1}')
        changed = capability_verification_fingerprint(root, [FITNESS_FACT_PATTERN])
        assert with_review != changed
        record.unlink()
        assert changed != capability_verification_fingerprint(root, [FITNESS_FACT_PATTERN])


def test_context_assignment_storage_round_trip():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = root / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
        package.mkdir(parents=True)
        source = FITNESS_ASSIGNMENT_SOURCE
        (root / source).write_text("")
        expected = {"contexts": [{"id": FITNESS_ASSIGNMENT_CONTEXT, "backing_modules": ["fixture_module"]}],
                    "unassigned_modules": [], fitness.ARCHITECTURAL_BOUNDARY_SHIM_KEY: []}
        stored = {"contexts": [{"id": FITNESS_ASSIGNMENT_CONTEXT}], "unassigned_modules": []}
        (package / fitness.ARCHITECTURAL_CONTEXT_REGISTRY_RESOURCE).write_text(json.dumps(stored))
        fact = fitness.architectural_context_assignment_path(package, source)
        fact.parent.mkdir(parents=True)
        fact.write_text(json.dumps({fitness.ARCHITECTURAL_CONTEXT_ASSIGNMENT_KEY: FITNESS_ASSIGNMENT_CONTEXT}))
        assert fitness.load_architectural_context_registry(root) == expected
        manifest = json.loads(FITNESS_MANIFEST.read_text())
        assert any(FITNESS_ASSIGNMENT_PATTERN in item.get("arguments", {}).get("patterns", []) for item in manifest["items"])
        before = capability_verification_fingerprint(root, [FITNESS_ASSIGNMENT_PATTERN])
        fact.write_text(json.dumps({fitness.ARCHITECTURAL_CONTEXT_ASSIGNMENT_KEY: "changed"}))
        assert before != capability_verification_fingerprint(root, [FITNESS_ASSIGNMENT_PATTERN])


def test_architectural_data_does_not_change_capability_source_key():
    from spendguard.interface import capability_ast_source_extraction as extraction
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = root / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
        package.mkdir(parents=True)
        before = extraction.capability_catalog_source_key(sources=[], package_root=package)
        fact = fitness.architectural_context_assignment_path(package, FITNESS_ASSIGNMENT_SOURCE)
        fact.parent.mkdir(parents=True)
        fact.write_text("{}")
        added = extraction.capability_catalog_source_key(sources=[], package_root=package)
        fact.write_text('{"context_id": "changed"}')
        changed = extraction.capability_catalog_source_key(sources=[], package_root=package)
        fact.unlink()
        removed = extraction.capability_catalog_source_key(sources=[], package_root=package)
        assert before == added == changed
        record = root / fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT / fitness.ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY / "fixture.json"
        record.parent.mkdir(parents=True)
        record.write_text("{}")
        assert extraction.capability_catalog_source_key(sources=[], package_root=package) == before
        source = package / "fixture.py"
        source.write_text("VALUE = 1\n")
        assert extraction.capability_catalog_source_key(sources=[], package_root=package) != before
        source.unlink()
        for resource in (extraction.CAPABILITY_DOMAIN_REGISTRY_RESOURCE, "fixture_shim.py", "fixture.sql", "fixture.jsonl"):
            input_path = package / resource
            input_path.write_text("before")
            first = extraction.capability_catalog_source_key(sources=[], package_root=package)
            input_path.write_text("after")
            assert extraction.capability_catalog_source_key(sources=[], package_root=package) != first
            input_path.unlink()
        assert removed == before


if __name__ == "__main__":
    test_fitness_migration_rejects_invalid_records()
    test_fitness_fingerprint_covers_records_and_new_reviews()
    test_fitness_record_storage_round_trip()
    test_context_assignment_storage_round_trip()
    test_architectural_data_does_not_change_capability_source_key()
    print("fitness record storage round trip: PASS")
