"""Prove the migrated fitness facts preserve the pre-migration gate."""

import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from spendguard.analyze.assurance import architectural_fitness as fitness
from spendguard.analyze.assurance.capability_readiness_gates import capability_verification_fingerprint

FITNESS_REFERENCE = Path(__file__).parent / "fixtures" / "architectural_fitness_baseline_fac086b5.json"
FITNESS_REPOSITORY = Path(__file__).resolve().parents[1]
FITNESS_MANIFEST = FITNESS_REPOSITORY / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / "capability_readiness_manifest.json"
FITNESS_FACT_PATTERN = "src/spendguard/architectural_complexity_*/**/*.json"
FITNESS_REVIEW_KEY = "reviewed_fingerprint_fixture"


def test_fitness_migration_matches_frozen_baseline_and_gate():
    before = json.loads(FITNESS_REFERENCE.read_text())
    after = fitness.load_architectural_fitness_baseline(FITNESS_REPOSITORY)
    assert after == before
    with patch.object(fitness, "load_architectural_fitness_baseline", return_value=before):
        original = fitness.run_architectural_fitness_gate(context={"repo_root": FITNESS_REPOSITORY}, invariant="complexity")
    migrated = fitness.run_architectural_fitness_gate(context={"repo_root": FITNESS_REPOSITORY}, invariant="complexity")
    assert (migrated.status, migrated.evidence) == (original.status, original.evidence)


def test_fitness_migration_rejects_invalid_records():
    with tempfile.TemporaryDirectory() as directory:
        package = Path(directory) / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
        package.mkdir(parents=True)
        minor = "fixture-minor"
        source = "src/spendguard/example.py"
        baseline = {"complexity": {"interpreters": {minor: {"files": {}}}}}
        (package / fitness.ARCHITECTURAL_BASELINE_RESOURCE).write_text(json.dumps(baseline))
        path = fitness.architectural_complexity_record_path(package, minor, source)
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
        package = root / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
        record = fitness.architectural_complexity_record_path(package, "fixture-minor", "src/spendguard/example.py")
        record.parent.mkdir(parents=True)
        record.write_text("{}")
        original = capability_verification_fingerprint(root, [FITNESS_FACT_PATTERN])
        review = package / fitness.ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY / (FITNESS_REVIEW_KEY + fitness.ARCHITECTURAL_JSON_SUFFIX)
        review.parent.mkdir()
        review.write_text(json.dumps("reviewed"))
        with_review = capability_verification_fingerprint(root, [FITNESS_FACT_PATTERN])
        assert original != with_review
        record.write_text('{"max_cc": 1}')
        assert with_review != capability_verification_fingerprint(root, [FITNESS_FACT_PATTERN])


if __name__ == "__main__":
    test_fitness_migration_rejects_invalid_records()
    test_fitness_fingerprint_covers_records_and_new_reviews()
    test_fitness_migration_matches_frozen_baseline_and_gate()
    print("frozen baseline and gate evidence: PASS")
