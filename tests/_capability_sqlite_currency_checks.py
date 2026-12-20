"""The packaged catalog matches a repeatable compile and detects source drift."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-sqlite-currency-")
from importlib.resources import files
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import textwrap
import shutil
import subprocess
import sys
from unittest.mock import patch


CATALOG_PACKAGED_CHECKS = "packaged"
CATALOG_SIGNATURE_CHECKS = "signature"
CATALOG_REGISTRY_CHECKS = "registry"


def run_capability_sqlite_currency_checks(check_group):
    """Run with an isolated home and restore the caller environment even on failure."""
    original_environment = {name: os.environ.get(name) for name in ('SPENDGUARD_HOME', 'HOME', 'PYTHONDONTWRITEBYTECODE')}
    try:
        with tempfile.TemporaryDirectory(prefix='spendguard-agent-catalog-test-') as _test_home:
            os.environ['SPENDGUARD_HOME'] = _test_home
            os.environ['HOME'] = _test_home
            os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
            from spendguard.interface import capability_sqlite_compiler as compiler
            from spendguard.interface import capability_registry as registry
            from spendguard.interface import capability_ast_source_extraction as sources
            from spendguard.interface.capability_sqlite_reader import CAPABILITY_CATALOG_RESOURCE, open_capability_catalog

            if check_group == CATALOG_PACKAGED_CHECKS:
                identity_a = ("fixture-interpreter-a", 1, 0)
                identity_b = ("fixture-interpreter-b", 1, 0)
                assert sources.capability_catalog_source_key(interpreter_identity=identity_a) != (
                    sources.capability_catalog_source_key(interpreter_identity=identity_b)
                ), "interpreter identity must contribute to the source key"

                CATALOG_REGENERATION = (
                    f"{os.path.relpath(os.sys.executable)} -m spendguard.interface.capability_sqlite_compiler "
                    f"{files(compiler.__package__).joinpath(CAPABILITY_CATALOG_RESOURCE)}"
                )

                def catalog_canonical_rows(path):
                    """Compare all table contents independently of SQLite page layout."""
                    connection = sqlite3.connect(f"{Path(path).as_uri()}?mode=ro&immutable=1", uri=True)
                    try:
                        tables = connection.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
                        rows = tuple((name, tuple(sorted(connection.execute(f'SELECT * FROM "{name}"').fetchall(), key=repr)))
                                     for (name,) in tables)
                        views = tuple(connection.execute("SELECT name, sql FROM sqlite_master WHERE type='view' ORDER BY name"))
                        return rows, views
                    finally:
                        connection.close()


                def catalog_currency_matches(expected, actual):
                    return catalog_canonical_rows(expected) == catalog_canonical_rows(actual)


                def compile_catalog_test_variant(filename, capabilities=None):
                    path = Path(_test_home) / filename
                    compiler.compile_capability_sqlite(path, capabilities)
                    return path


                class CatalogRegistryTestResource:
                    """Redirect just the registry file while retaining the package's other resources."""
                    def __init__(self, package, registry_path):
                        self.package = package
                        self.registry_path = registry_path

                    def joinpath(self, name):
                        if name == registry.CAPABILITY_REGISTRY_RESOURCE:
                            return self.registry_path
                        return self.package.joinpath(name)


                baseline = compile_catalog_test_variant("fresh.sqlite3")
                second = compile_catalog_test_variant("repeat.sqlite3")
                assert catalog_currency_matches(baseline, second), "Repeated compiles differ logically"
                with sqlite3.connect(baseline) as connection:
                    columns = {row[1] for row in connection.execute("PRAGMA table_info(parameter_declared)")}
                    assert {"declared_type", "declared_default", "required", "help_text"} <= columns
                    assert "declaration_json" not in columns
                    assert not connection.execute(
                        "SELECT 1 FROM parameter_doc WHERE source = 'UNREVIEWED' AND text = "
                        "(SELECT docstring FROM core_binding b WHERE b.capability_id = parameter_doc.capability_id "
                        "AND b.binding_index = parameter_doc.binding_index)"
                    ).fetchone(), "A binding's raw docstring must not be repeated per parameter"
                # Exercise the actual opening rule with both stale and current packaged files.
                from spendguard.interface import capability_catalog_connection as catalog_connection
                from spendguard.interface.capability_ast_source_extraction import capability_catalog_source_key
                packaged = Path(_test_home) / CAPABILITY_CATALOG_RESOURCE
                shutil.copyfile(baseline, packaged)
                class CatalogTestPackage:
                    def joinpath(self, name):
                        return packaged
                with sqlite3.connect(packaged) as connection:
                    connection.execute("UPDATE compile_meta SET value = ? WHERE key = ?", ("wrong", "source_content_hash"))
                with patch.object(catalog_connection, "files", return_value=CatalogTestPackage()):
                    with open_capability_catalog() as opened_catalog:
                        assert Path(opened_catalog.execute("PRAGMA database_list").fetchone()[2]).resolve() != packaged.resolve()
                    cache = catalog_connection.capability_catalog_cache_path(capability_catalog_source_key())
                    assert catalog_currency_matches(cache, baseline)
                    shutil.copyfile(baseline, packaged)
                    from spendguard.store import configuration
                    readonly_home = Path(_test_home) / "readonly"
                    readonly_home.mkdir()
                    readonly_home.chmod(0o500)
                    try:
                        with patch.object(configuration, "active_spendguard_home", return_value=readonly_home), patch.object(
                            catalog_connection, "capability_cached_catalog_resource", side_effect=AssertionError("compiled despite valid packaged catalog")
                        ):
                            with open_capability_catalog() as opened_catalog:
                                assert Path(opened_catalog.execute("PRAGMA database_list").fetchone()[2]).resolve() == packaged.resolve()
                    finally:
                        readonly_home.chmod(0o700)
                assert catalog_currency_matches(packaged, baseline)
                actual_packaged = files(compiler.__package__).joinpath(CAPABILITY_CATALOG_RESOURCE)
                if actual_packaged.is_file():
                    assert catalog_currency_matches(actual_packaged, baseline), f"Packaged catalog is stale; regenerate with: {CATALOG_REGENERATION}"

                with open_capability_catalog() as opened_catalog:
                    shipped = Path(opened_catalog.execute("PRAGMA database_list").fetchone()[2])
                    assert catalog_currency_matches(shipped, baseline), f"Capability catalog is stale; regenerate with: {CATALOG_REGENERATION}"

            else:
                # Compile isolated package copies so fixture inputs are visible to the fresh child.
                fixture_package = Path(_test_home) / "fixture_src" / "spendguard"
                shutil.copytree(Path(compiler.__file__).resolve().parents[1], fixture_package,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                fixture_source = fixture_package / "catalog_currency_fixture.py"
                fixture_reference = "spendguard.catalog_currency_fixture:fixture_callable"
                fixture_template = (
                    "from pathlib import Path\n"
                    "from typing import Any\n"
                    "def fixture_callable(path=Path({path!r}), unknown: \"Any\" = None, value: {annotation} = None{extra}):\n"
                    "    return path, unknown, value\n"
                )
                fixture_registry = fixture_package / "interface" / registry.CAPABILITY_REGISTRY_RESOURCE
                rows = [json.loads(line) for line in fixture_registry.read_text(encoding="utf-8").splitlines()]
                rows[0]["core_bindings"][0]["reference"] = fixture_reference
                fixture_registry.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                fixture_program = textwrap.dedent("""
    import importlib.util
    from pathlib import Path
    import sys
    import types
    package = Path(sys.argv[1])
    for name, directory in (("spendguard", package), ("spendguard.interface", package / "interface")):
        module = types.ModuleType(name)
        module.__path__ = [str(directory)]
        module.__file__ = str(directory / "__init__.py")
        module.__spec__ = importlib.util.spec_from_file_location(name, module.__file__, submodule_search_locations=[str(directory)])
        sys.modules[name] = module
    from spendguard.interface.capability_sqlite_compiler import compile_capability_sqlite
    compile_capability_sqlite(sys.argv[2])
    """)

                def compile_catalog_source_fixture(filename):
                    path = Path(_test_home) / filename
                    subprocess.run([sys.executable, "-I", "-S", "-c", fixture_program,
                                    str(fixture_package), str(path)], check=True)
                    return path

                fixture_source.write_text(fixture_template.format(path="first", annotation="str", extra=""), encoding="utf-8")
                fixture_baseline = compile_catalog_source_fixture("fixture-baseline.sqlite3")
                if check_group == CATALOG_SIGNATURE_CHECKS:
                    signature_module = fixture_package / "interface" / "capability_signature_rows.py"
                    signature_original = signature_module.read_text(encoding="utf-8")
                    with sqlite3.connect(fixture_baseline) as connection:
                        row = connection.execute(
                            "SELECT annotation_text FROM capability_untyped_parameters WHERE name = ?", ("unknown",)
                        ).fetchone()
                        assert row is not None, 'quoted "Any" must be counted as untyped'
                    for label, path_value, annotation, extra, parameter, column, expected in (
                        ("path", "second", "str", "", "path", "default_json", json.dumps("Path('second')")),
                        ("annotation", "first", "int", "", "value", "annotation_text", "int"),
                        ("parameter", "first", "str", ", added: int = 7", "added", "annotation_text", "int"),
                    ):
                        fixture_registry.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                        fixture_source.write_text(fixture_template.format(path=path_value, annotation=annotation, extra=extra), encoding="utf-8")
                        changed = compile_catalog_source_fixture(f"fixture-{label}.sqlite3")
                        query = f"SELECT {column} FROM parameter_from_signature WHERE capability_id = ? AND binding_index = 0 AND name = ?"
                        with sqlite3.connect(changed) as connection, sqlite3.connect(fixture_baseline) as unchanged:
                            assert connection.execute(query, (rows[0]["id"], parameter)).fetchone() == (expected,), label
                            assert unchanged.execute(query, (rows[0]["id"], parameter)).fetchone() != (expected,), label
                        # Stub only this element of extraction back to the baseline, while
                        # compiling the mutated input and its genuinely changed hash.
                        stub = textwrap.dedent(f'''
        _currency_original_parameters = capability_signature_parameters
        def currency_stub_parameters(function):
            current = _currency_original_parameters(function)
            if function.name != "fixture_callable":
                return current
            tree = ast.parse({fixture_template.format(path="first", annotation="str", extra="")!r})
            baseline = tree.body[-1]
            baseline.capability_source_tree = tree
            previous = {{row[0]: row for row in _currency_original_parameters(baseline)}}
            return [previous.get(row[0], row) if row[0] == {parameter!r} else row
                    for row in current if row[0] != {parameter!r} or row[0] in previous]
        capability_signature_parameters = currency_stub_parameters
        ''')
                        try:
                            signature_module.write_text(signature_original + stub, encoding="utf-8")
                            stubbed = compile_catalog_source_fixture(f"fixture-{label}-stub.sqlite3")
                            with sqlite3.connect(stubbed) as connection:
                                try:
                                    assert connection.execute(query, (rows[0]["id"], parameter)).fetchone() == (expected,), label
                                except AssertionError:
                                    print(f"mutation guard {label}: extraction stub rejected")
                                else:
                                    raise AssertionError(f"{label} assertion accepted stubbed extraction")
                        finally:
                            signature_module.write_text(signature_original, encoding="utf-8")
                elif check_group == CATALOG_REGISTRY_CHECKS:
                    MUTATED_CAPABILITY_SUFFIX = "_currency_test"
                    from dataclasses import replace
                    from spendguard.interface import capability_binding_resolution as resolution

                    original_source_root = resolution.CAPABILITY_SOURCE_ROOT
                    fixture_binding = replace(registry.load_capability_registry()[0].core_bindings[0], reference=fixture_reference)
                    try:
                        resolution.CAPABILITY_SOURCE_ROOT = fixture_package.parent
                        ambiguous_sources = (
                            ("def fixture_callable(a): pass\nif flag:\n    fixture_callable = factory()\n", fixture_reference),
                            ("def fixture_callable(a): pass\nimport other as fixture_callable\n", fixture_reference),
                            ("def fixture_callable(a): pass\n", "spendguard.catalog_currency_fixture.fixture_callable()"),
                        )
                        for source, reference in ambiguous_sources:
                            fixture_source.write_text(source, encoding="utf-8")
                            binding = replace(fixture_binding, reference=reference)
                            _, _, result, reason = resolution.capability_binding_record(binding)
                            assert result is None and reason and reason.startswith("UNREVIEWED:"), (reference, reason)
                    finally:
                        resolution.CAPABILITY_SOURCE_ROOT = original_source_root
                    extra = dict(rows[0])
                    extra["id"] += MUTATED_CAPABILITY_SUFFIX
                    fixture_source.write_text(fixture_template.format(path="first", annotation="str", extra=""), encoding="utf-8")
                    fixture_registry.write_text("".join(json.dumps(row) + "\n" for row in [*rows, extra]), encoding="utf-8")
                    changed = compile_catalog_source_fixture("extra.sqlite3")
                    with sqlite3.connect(changed) as connection, sqlite3.connect(fixture_baseline) as unchanged:
                        query = "SELECT id FROM capability WHERE id = ?"
                        assert connection.execute(query, (extra["id"],)).fetchone() == (extra["id"],)
                        assert unchanged.execute(query, (extra["id"],)).fetchone() is None
                    regeneration_module = fixture_package / "interface" / "capability_catalog_regeneration.py"
                    regeneration_original = regeneration_module.read_text(encoding="utf-8")
                    registry_stub = textwrap.dedent(f'''
        _currency_original_writer = capability_write_catalog_capabilities
        def currency_stub_registry_writer(connection, capabilities, registry_rows, digest):
            return _currency_original_writer(connection, [item for item in capabilities if item.id != {extra["id"]!r}], registry_rows, digest)
        capability_write_catalog_capabilities = currency_stub_registry_writer
        ''')
                    try:
                        regeneration_module.write_text(regeneration_original + registry_stub, encoding="utf-8")
                        stubbed = compile_catalog_source_fixture("extra-stub.sqlite3")
                        with sqlite3.connect(stubbed) as connection:
                            try:
                                assert connection.execute(query, (extra["id"],)).fetchone() == (extra["id"],)
                            except AssertionError:
                                print("mutation guard registry: extraction stub rejected")
                            else:
                                raise AssertionError("registry assertion accepted stubbed extraction")
                    finally:
                        regeneration_module.write_text(regeneration_original, encoding="utf-8")

                else:
                    raise ValueError(f"Unknown catalog currency check group: {check_group}")
            print(f"capability SQLite currency checks passed: {check_group}")
    finally:
        for name, value in original_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        assert {name: os.environ.get(name) for name in original_environment} == original_environment

