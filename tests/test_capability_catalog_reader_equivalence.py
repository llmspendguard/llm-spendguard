"""The catalog preserves every registry field and its reader restores test isolation."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-catalog-reader-equivalence-")
import json
from collections import Counter
import os
from pathlib import Path
import sqlite3
import tempfile

CATALOG_READER_TEST_PREFIX = "spendguard-agent-catalog-reader-"
CATALOG_READER_MUTATION_SUFFIX = "_catalog_mutation"


def catalog_registry_differences(connection, declarations):
    """Compare complete source rows, preserving omissions and nested fields."""
    from spendguard.interface.capability_sqlite_reader import catalog_capability

    expected_ids = Counter(declaration["id"] for declaration in declarations)
    actual_ids = Counter(row[0] for row in connection.execute("SELECT id FROM capability"))
    differences = set((expected_ids - actual_ids) | (actual_ids - expected_ids))
    return differences | {
        declaration["id"] for declaration in declarations
        if (record := catalog_capability(connection, declaration["id"])) is None or record.registry_data != declaration
    }


def catalog_registry_field_paths(value, path=()):
    """Enumerate field classes by their complete nested key path."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield path + (key,)
            yield from catalog_registry_field_paths(item, path + (key,))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from catalog_registry_field_paths(item, path + (index,))


def catalog_registry_mutate_field(value):
    """Produce a different value of the same JSON kind when possible."""
    if isinstance(value, bool):
        return not value
    if value is None:
        return CATALOG_READER_MUTATION_SUFFIX
    if isinstance(value, str):
        return value + CATALOG_READER_MUTATION_SUFFIX
    if isinstance(value, (int, float)):
        return value + 1
    if isinstance(value, list):
        return value + [CATALOG_READER_MUTATION_SUFFIX]
    if isinstance(value, dict):
        return {**value, CATALOG_READER_MUTATION_SUFFIX: True}
    raise TypeError(type(value))


def catalog_reader_equivalence_proof():
    from importlib.resources import files
    from spendguard.interface.capability_ast_source_extraction import (
        CAPABILITY_REGISTRY_RESOURCE, CapabilityDuplicateRegistryIdError, capability_source_digest_and_rows,
    )
    duplicate = files("spendguard.interface").joinpath(CAPABILITY_REGISTRY_RESOURCE).read_bytes().splitlines()[0]
    identifier = json.loads(duplicate)["id"]
    try:
        capability_source_digest_and_rows([(CAPABILITY_REGISTRY_RESOURCE, duplicate + b"\n" + duplicate)])
    except CapabilityDuplicateRegistryIdError as error:
        assert identifier in str(error) and "lines 1 and 2" in str(error), error
    else:
        raise AssertionError("duplicate registry id was accepted")
    previous_home = os.environ.get("SPENDGUARD_HOME")
    with tempfile.TemporaryDirectory(prefix=CATALOG_READER_TEST_PREFIX) as test_home:
        os.environ["SPENDGUARD_HOME"] = test_home
        try:
            from spendguard.interface import capability_catalog_connection
            from spendguard.interface.capability_registry import CAPABILITY_REGISTRY_RESOURCE
            from spendguard.interface.capability_sqlite_reader import open_capability_catalog

            source = files("spendguard.interface").joinpath(CAPABILITY_REGISTRY_RESOURCE)
            declarations = [json.loads(line) for line in source.read_text(encoding="utf-8").splitlines()]
            original_resolver = capability_catalog_connection.files
            try:
                capability_catalog_connection.files = lambda package: Path(test_home)
                with open_capability_catalog() as connection:
                    assert not catalog_registry_differences(connection, declarations)
                    assert catalog_registry_differences(connection, declarations + [declarations[0]])
                    seen = set()
                    for row_index, declaration in enumerate(declarations):
                        for path in catalog_registry_field_paths(declaration):
                            field_class = tuple(part for part in path if isinstance(part, str))
                            if field_class in seen:
                                continue
                            seen.add(field_class)
                            copied = json.loads(json.dumps(declarations))
                            parent = copied[row_index]
                            for part in path[:-1]:
                                parent = parent[part]
                            parent[path[-1]] = catalog_registry_mutate_field(parent[path[-1]])
                            temp_registry = Path(test_home) / CAPABILITY_REGISTRY_RESOURCE
                            temp_registry.write_text("".join(json.dumps(row) + "\n" for row in copied), encoding="utf-8")
                            mutated = [json.loads(line) for line in temp_registry.read_text(encoding="utf-8").splitlines()]
                            assert catalog_registry_differences(connection, mutated), field_class
                    try:
                        connection.execute("DELETE FROM capability")
                    except sqlite3.OperationalError as failure:
                        assert failure.sqlite_errorcode == sqlite3.SQLITE_READONLY
                    else:
                        raise AssertionError("The packaged capability catalog accepted a write")
            finally:
                capability_catalog_connection.files = original_resolver
            assert capability_catalog_connection.files is original_resolver
            print(f"capability catalog reader: {len(declarations)} complete registry records match; "
                  f"{len(seen)} field classes detect mutation; writes rejected; resolver restored")
        finally:
            if previous_home is None:
                os.environ.pop("SPENDGUARD_HOME", None)
            else:
                os.environ["SPENDGUARD_HOME"] = previous_home
        assert os.environ.get("SPENDGUARD_HOME") == previous_home


catalog_reader_equivalence_proof()
