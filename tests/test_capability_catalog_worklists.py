"""Exercise catalog worklist views with explicit matching and unreviewed cases."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-catalog-worklists-")
import os
import sqlite3
import tempfile


def run_capability_catalog_worklist_checks():
    """Run with an isolated home and restore the caller environment even on failure."""
    original_environment = {name: os.environ.get(name) for name in ('SPENDGUARD_HOME',)}
    try:
        with tempfile.TemporaryDirectory(prefix='spendguard-agent-worklists-') as worklist_test_home:
            os.environ['SPENDGUARD_HOME'] = worklist_test_home
            from spendguard.interface.capability_sqlite_compiler import (
                CAPABILITY_CLI_MANUAL_RESOURCE,
                CAPABILITY_SQLITE_SCHEMA,
                CAPABILITY_SQLITE_WORKLIST_VIEWS,
            )

            from spendguard.interface.capability_binding_resolution import capability_reference_is_plain

            assert capability_reference_is_plain("pkg.module:callable")
            assert capability_reference_is_plain("pkg.module.callable")
            assert not capability_reference_is_plain("pkg.module.callable(*, check=False)")
            connection = sqlite3.connect(":memory:")
            connection.executescript(CAPABILITY_SQLITE_SCHEMA)
            # The previous schema alone cannot provide the worklist, demonstrating the old failure.
            try:
                connection.execute("SELECT * FROM capability_declaration_review")
            except sqlite3.OperationalError:
                pass
            else:
                raise AssertionError("old schema unexpectedly exposes declaration review")
            connection.executescript(CAPABILITY_SQLITE_WORKLIST_VIEWS.format(manual_source=CAPABILITY_CLI_MANUAL_RESOURCE))
            connection.executemany("INSERT INTO capability (id, registry_json) VALUES (?, ?)", [("typed", "{}"), ("raw", "{}"), ("scalar_args", "{}"), ("list_args", "{}"), ("sequence_args", "{}"), ("wrong_list", "{}"), ("multiple", "{}"), ("variadic_args", "{}")])
            connection.executemany("INSERT INTO core_binding VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
                ("typed", 0, "pkg:typed", "pkg", "typed", "public_core", 1, None, None, None, 1),
                ("raw", 0, "pkg:raw", "pkg", "raw", "public_core", 1, None, None, None, 1),
                ("raw", 1, "pkg.raw()", "pkg", "raw", "existing_handler", 1, None, None, None, 0),
                ("scalar_args", 0, "pkg:scalar", "pkg", "scalar", "public_core", 1, None, None, None, 1),
                ("list_args", 0, "pkg:list", "pkg", "list", "public_core", 1, None, None, None, 1),
                ("sequence_args", 0, "pkg:sequence", "pkg", "sequence", "public_core", 1, None, None, None, 1),
                ("wrong_list", 0, "pkg:wrong_list", "pkg", "wrong_list", "public_core", 1, None, None, None, 1),
                ("multiple", 0, "pkg:multiple", "pkg", "multiple", "public_core", 1, None, None, None, 1),
                ("variadic_args", 0, "pkg:variadic", "pkg", "variadic", "public_core", 1, None, None, None, 1),
            ])
            connection.executemany("INSERT INTO parameter_from_signature VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
                ("typed", 0, "dry_run", 0, "KEYWORD_ONLY", "bool", "boolean", "false", 1, 0),
                ("raw", 0, "argv", 0, "POSITIONAL_OR_KEYWORD", None, None, None, 0, 1),
                ("raw", 1, "args", 0, "POSITIONAL_ONLY", None, None, None, 0, 1),
                ("scalar_args", 0, "args", 0, "POSITIONAL_OR_KEYWORD", "int", "integer", None, 0, 1),
                ("list_args", 0, "args", 0, "POSITIONAL_OR_KEYWORD", "list[str]", "array", None, 0, 1),
                ("sequence_args", 0, "argv", 0, "POSITIONAL_OR_KEYWORD", "typing.Sequence[str]", None, None, 0, 1),
                ("wrong_list", 0, "args", 0, "POSITIONAL_OR_KEYWORD", "list[int]", "array", None, 0, 1),
                ("multiple", 0, "args", 0, "POSITIONAL_OR_KEYWORD", None, None, None, 0, 1),
                ("multiple", 0, "other", 1, "POSITIONAL_OR_KEYWORD", "str", "string", None, 0, 1),
                ("variadic_args", 0, "args", 0, "VAR_POSITIONAL", None, None, None, 0, 1),
            ])
            connection.executemany("INSERT INTO parameter_declared VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [
                ("typed", None, "--dry-run", CAPABILITY_CLI_MANUAL_RESOURCE, None, None, None, None, None),
                ("raw", None, "--dry-run", CAPABILITY_CLI_MANUAL_RESOURCE, None, None, None, None, None),
                ("typed", "pkg:typed", "missing", "fixture", None, None, None, None, None),
                ("scalar_args", "pkg:scalar", "args", "fixture", None, None, None, None, None),
            ])
            assert connection.execute("SELECT status FROM capability_declaration_review ORDER BY declaration_id").fetchall() == [
                ("matched",), ("UNREVIEWED",), ("not in signature",), ("UNREVIEWED",)]
            assert connection.execute("SELECT reason FROM capability_declaration_review WHERE capability_id = 'raw'").fetchone()[0] == "handler takes a raw argument list"
            assert connection.execute("SELECT count(*) FROM capability_raw_argument_bindings WHERE capability_id = 'variadic_args'").fetchone()[0] == 0
            assert connection.execute("SELECT count(*) FROM capability_raw_argument_bindings").fetchone()[0] == 4
            assert connection.execute("SELECT count(*) FROM capability_unreviewed_argument_bindings").fetchone()[0] == 3
            assert connection.execute("SELECT count(*) FROM capability_nonplain_bindings").fetchone()[0] == 1
            assert connection.execute("SELECT count(*) FROM capability_untyped_parameters").fetchone()[0] == 4
            assert connection.execute("SELECT count(*) FROM capability_parameters_without_docstring").fetchone()[0] == 10
            assert connection.execute("SELECT count(*) FROM capability_surface_binding_divergence").fetchone()[0] == 8
            print("capability worklists: normalized matches, raw handlers, syntax and unreviewed coverage pass")
    finally:
        for name, value in original_environment.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        assert {name: os.environ.get(name) for name in original_environment} == original_environment


if __name__ == "__main__":
    run_capability_catalog_worklist_checks()
