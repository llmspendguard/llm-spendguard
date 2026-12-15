"""Checkout-only architecture facts must not be shipped or silently misplaced."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-architectural-fact-checkout-location-")

import glob
import json
import os
import shutil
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
FACT_DIRECTORIES = fitness.ARCHITECTURAL_FACT_DIRECTORIES
FIXTURE_INTERFACE_DIRECTORY = "interface"
FIXTURE_REVIEW_KEY = "reviewed_fixture"
FIXTURE_SHIM_SUFFIX = ".fixture"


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


def test_architectural_writer_stages_next_to_destination():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = root / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
        package.mkdir(parents=True)
        facts = root / FACT_ROOT
        record = fitness.architectural_complexity_record_path(facts, FIXTURE_MINOR, FIXTURE_SOURCE)
        review = facts / FACT_DIRECTORIES[1] / (FIXTURE_REVIEW_KEY + fitness.ARCHITECTURAL_JSON_SUFFIX)
        operations = []
        replace, link = os.replace, os.link
        def observe_replace(source, destination):
            operations.append((Path(source), Path(destination)))
            return replace(source, destination)
        def observe_link(source, destination):
            operations.append((Path(source), Path(destination)))
            return link(source, destination)
        with patch.object(fitness.os, "replace", side_effect=observe_replace), patch.object(fitness.os, "link", side_effect=observe_link):
            fitness.write_architectural_complexity_fact(package, record, FIXTURE_METRICS)
            fitness.write_architectural_complexity_review(package, review, "fixture")
        assert operations and all(source.parent == destination.parent for source, destination in operations), operations
        assert not list(package.rglob(fitness.ARCHITECTURAL_FACT_STAGING_PREFIX + "*"))
        assert not list(facts.rglob(fitness.ARCHITECTURAL_FACT_STAGING_PREFIX + "*"))


def test_architectural_empty_old_directory_is_rejected():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        old = root / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT / FACT_DIRECTORIES[0]
        old.mkdir(parents=True)
        try:
            fitness.load_architectural_fitness_baseline(root)
        except ValueError as error:
            assert str(old) in str(error) and "must not exist" in str(error) and str(root / FACT_ROOT) in str(error)
        else:
            raise AssertionError("old in-package directory was accepted")


def test_architectural_assignment_loader_rejects_old_directory():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = root / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
        package.mkdir(parents=True)
        (package / fitness.ARCHITECTURAL_CONTEXT_REGISTRY_RESOURCE).write_text(json.dumps({"contexts": []}))
        old = package / fitness.ARCHITECTURAL_CONTEXT_ASSIGNMENT_DIRECTORY
        old.mkdir()
        try:
            fitness.load_architectural_context_registry(root)
        except ValueError as error:
            assert str(old) in str(error) and str(root / FACT_ROOT) in str(error)
        else:
            raise AssertionError("old in-package assignment directory was accepted")


def test_architectural_real_compiler_inputs_change_source_key():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        package = root / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT
        shutil.copytree(REPOSITORY / fitness.ARCHITECTURAL_PACKAGE_RELATIVE_ROOT, package)
        source = package / FIXTURE_INTERFACE_DIRECTORY / Path(extraction.__file__).name
        def copied_sources():
            return [(name, (package / (FIXTURE_INTERFACE_DIRECTORY if owner.endswith("." + FIXTURE_INTERFACE_DIRECTORY) else "") / name).read_bytes())
                    for owner, name in extraction.CAPABILITY_SQLITE_RESOURCE_SOURCES]
        with patch.object(extraction, "__file__", str(source)):
            original = extraction.capability_catalog_source_key(sources=copied_sources())
            registry_path = package / fitness.ARCHITECTURAL_CONTEXT_REGISTRY_RESOURCE
            registry = json.loads(registry_path.read_text())
            registry[fitness.ARCHITECTURAL_LEGACY_SHIM_REGISTRY_KEY][0][fitness.ARCHITECTURAL_CURRENT_SHIM_MODULE_KEY] += FIXTURE_SHIM_SUFFIX
            registry_path.write_text(json.dumps(registry))
            changed = extraction.capability_catalog_source_key(sources=copied_sources())
            assert original != changed
            record = root / FACT_ROOT / FACT_DIRECTORIES[0] / FIXTURE_MINOR / (FIXTURE_SOURCE + fitness.ARCHITECTURAL_JSON_SUFFIX)
            record.parent.mkdir(parents=True)
            record.write_text(json.dumps(FIXTURE_METRICS))
            assert extraction.capability_catalog_source_key(sources=copied_sources()) == changed
            assignment = root / FACT_ROOT / fitness.ARCHITECTURAL_CONTEXT_ASSIGNMENT_DIRECTORY / (FIXTURE_SOURCE + fitness.ARCHITECTURAL_JSON_SUFFIX)
            assignment.parent.mkdir(parents=True)
            assignment.write_text("{}")
            assert extraction.capability_catalog_source_key(sources=copied_sources()) == changed


if __name__ == "__main__":
    test_architectural_writer_stages_next_to_destination()
    test_architectural_empty_old_directory_is_rejected()
    test_architectural_assignment_loader_rejects_old_directory()
    test_architectural_real_compiler_inputs_change_source_key()
    test_architectural_facts_are_checkout_only()
    test_architectural_fact_loader_requires_checkout_location()
    test_architectural_facts_do_not_change_capability_source_key()
    print("checkout-only architecture facts: PASS")
