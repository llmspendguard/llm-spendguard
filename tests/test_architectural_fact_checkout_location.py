"""Checkout-only architecture facts must not be shipped or silently misplaced."""

import glob
import json
from pathlib import Path
import tempfile
import tomllib
from unittest.mock import patch

from setuptools import find_namespace_packages
from spendguard.analyze.assurance import architectural_fitness as fitness
from spendguard.interface import capability_ast_source_extraction as extraction

FACT_ROOT = fitness.ARCHITECTURAL_FACT_RELATIVE_ROOT
REPOSITORY = Path(__file__).resolve().parents[1]
FIXTURE_MINOR = "fixture-minor"
FIXTURE_SOURCE = "src/spendguard/example.py"
FIXTURE_METRICS = {"max_cc": 1, "mi": 100}
FACT_DIRECTORIES = (fitness.ARCHITECTURAL_COMPLEXITY_RECORD_DIRECTORY, fitness.ARCHITECTURAL_COMPLEXITY_REVIEW_DIRECTORY)


def test_architectural_facts_are_checkout_only():
    package = REPOSITORY / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
    settings = tomllib.loads((REPOSITORY / "pyproject.toml").read_text())["tool"]["setuptools"]
    selected = {Path(path) for pattern in settings["package-data"]["spendguard"]
                for path in glob.glob(str(package / pattern), recursive=True) if Path(path).is_file()}
    discovery = dict(settings["packages"]["find"], where=str(package.parent))
    discovered = find_namespace_packages(**discovery)
    selected.update(path for name in discovered for path in (package.parent / Path(*name.split("."))).rglob("*") if path.is_file())
    misplaced = {path for name in FACT_DIRECTORIES for path in (package / name).rglob("*") if path.is_file()}
    assert not selected.intersection(misplaced), "wheel selection contains architecture facts"
    assert not misplaced, f"package contains architecture facts: {misplaced}"


def test_architectural_fact_loader_requires_checkout_location():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = root / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
        package.mkdir(parents=True)
        baseline = {"complexity": {"measured_python_minors": [FIXTURE_MINOR], "interpreters": {FIXTURE_MINOR: {}}}}
        (package / fitness.ARCHITECTURAL_BASELINE_RESOURCE).write_text(json.dumps(baseline))
        relative = Path(FACT_DIRECTORIES[0]) / FIXTURE_MINOR / (FIXTURE_SOURCE + fitness.ARCHITECTURAL_JSON_SUFFIX)
        record = root / FACT_ROOT / relative
        record.parent.mkdir(parents=True)
        record.write_text(json.dumps(FIXTURE_METRICS))
        assert fitness.load_architectural_fitness_baseline(root)["complexity"]["interpreters"][FIXTURE_MINOR]["files"][FIXTURE_SOURCE] == FIXTURE_METRICS
        old = package / relative
        old.parent.mkdir(parents=True)
        old.write_text(record.read_text())
        try:
            fitness.load_architectural_fitness_baseline(root)
        except ValueError as error:
            assert str(old) in str(error) and str(root / FACT_ROOT) in str(error)
        else:
            raise AssertionError("old in-package record was accepted")


def test_architectural_facts_do_not_change_capability_source_key():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = root / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
        source = package / "interface" / "fixture.py"
        source.parent.mkdir(parents=True)
        source.write_text("value = 1\n")
        with patch.object(extraction, "__file__", str(source)):
            original = extraction.capability_catalog_source_key(sources=[])
            source.write_text("value = 2\n")
            changed = extraction.capability_catalog_source_key(sources=[])
            assert original != changed
            record = root / FACT_ROOT / FACT_DIRECTORIES[0] / FIXTURE_MINOR / (FIXTURE_SOURCE + fitness.ARCHITECTURAL_JSON_SUFFIX)
            record.parent.mkdir(parents=True)
            record.write_text(json.dumps(FIXTURE_METRICS))
            assert extraction.capability_catalog_source_key(sources=[]) == changed


if __name__ == "__main__":
    test_architectural_facts_are_checkout_only()
    test_architectural_fact_loader_requires_checkout_location()
    test_architectural_facts_do_not_change_capability_source_key()
    print("checkout-only architecture facts: PASS")
