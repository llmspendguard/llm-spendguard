"""Verify architectural fitness record storage and fingerprints."""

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


if __name__ == "__main__":
    test_fitness_migration_rejects_invalid_records()
    test_fitness_fingerprint_covers_records_and_new_reviews()
    test_fitness_record_storage_round_trip()
    print("fitness record storage round trip: PASS")
