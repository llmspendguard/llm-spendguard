"""Execute surface generators without the declaration inputs they must stop reading."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-catalog-only-isolation-")
import argparse
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import types

DECLARATION_INPUTS = frozenset({
    'capability_registry_data.jsonl', 'capability_mcp_contracts.json',
    'capability_cli_projection_data.json', 'capability_cli_manual_schema_data.json',
    'capability_cli_grammar_data.json', 'capability_cli_dispatch_bindings.json',
    'capability_static_declarations.py', 'capability_static_source_lookup.py', 'capability_registry.py',
})
SURFACE_CASES = ('api', 'api_existing_documentation', 'root_import', 'mcp', 'cli_callable', 'cli_dispatch', 'cli_grouped_help',
                 'cli_parser_projections', 'cli_parser', 'cli_command_help', 'reference', 'scorecard')
EXPECTED_DECLARATION_FAILURES = frozenset(case for case in SURFACE_CASES if case not in {'scorecard', 'cli_dispatch'})


def execute_isolated_capability_generator(case, package_path):
    """Run one surface in a fresh interpreter without the root's eager bootstrap."""
    sys.path.insert(0, str(package_path.parent))
    if case == 'root_import':
        import spendguard
        return spendguard
    package = types.ModuleType('spendguard')
    package.__path__ = [str(package_path)]
    package.__package__ = 'spendguard'
    package.__spec__ = importlib.util.spec_from_file_location(
        'spendguard', package_path / '__init__.py', submodule_search_locations=[str(package_path)]
    )
    sys.modules['spendguard'] = package
    from contextlib import contextmanager
    from spendguard.interface import capability_catalog_connection

    @contextmanager
    def isolated_catalog_connection():
        with closing(sqlite3.connect(f'{(package_path / "interface" / "capability_catalog.sqlite3").as_uri()}?mode=ro', uri=True)) as connection:
            yield connection

    capability_catalog_connection.open_capability_catalog = isolated_catalog_connection
    if case == 'scorecard':
        from spendguard.interface.capability_scorecard_rendering import render_capability_scorecard
        return render_capability_scorecard()
    if case == 'reference':
        from spendguard.interface.capability_documentation import render_capability_reference
        from spendguard.interface.capability_registry import CAPABILITIES, CAPABILITY_ROUTING_GUIDANCE
        return render_capability_reference(CAPABILITIES, routing_guidance=CAPABILITY_ROUTING_GUIDANCE)
    if case == 'api_existing_documentation':
        from spendguard.interface.capability_surface_generation import document_existing_capability_exports
        return document_existing_capability_exports({})
    if case == 'api':
        from spendguard.interface.capability_surface_generation import build_capability_api_exports
        return build_capability_api_exports()
    if case == 'mcp':
        from spendguard.interface.capability_surface_generation import build_generated_capability_tools

        class IsolatedGeneratedBindings(dict):
            def generated_mcp_binding(self, capability_id, name):
                return capability_id, name

        def collect_isolated_mcp_registration(container, name, contract, *, capability_id):
            container[name] = contract, capability_id

        container = IsolatedGeneratedBindings()
        return build_generated_capability_tools(collect_isolated_mcp_registration, container)
    if case == 'cli_callable':
        from spendguard.interface.capability_cli_callable_generation import registered_callable_cli_commands
        return registered_callable_cli_commands()
    if case == 'cli_dispatch':
        from spendguard.interface.capability_catalog_connection import load_capability_cli_dispatch_bindings
        return load_capability_cli_dispatch_bindings()
    if case == 'cli_parser_projections':
        from spendguard.interface.capability_registry import (
            CLI_ARGUMENT_PROJECTIONS, CLI_COMMAND_GRAMMARS, CLI_MANUAL_OPTION_PROJECTIONS,
        )
        return CLI_ARGUMENT_PROJECTIONS, CLI_COMMAND_GRAMMARS, CLI_MANUAL_OPTION_PROJECTIONS
    from spendguard.interface.capability_cli_help_generation import (
        build_capability_cli_help_root, render_capability_cli_grouped_help,
    )
    if case == 'cli_grouped_help':
        return render_capability_cli_grouped_help()
    parser = build_capability_cli_help_root()
    if case == 'cli_parser':
        return parser.format_help()
    choices = next(action.choices for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    return {name: child.format_help() for name, child in choices.items()}


def verify_catalog_only_capability_generators():
    """Strict expected failures reveal each switch and reject unrelated failures."""
    source = Path(__file__).resolve().parents[1] / 'src' / 'spendguard'
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-catalog-isolation-') as directory:
        package_path = Path(directory) / 'spendguard'
        shutil.copytree(source, package_path, ignore=lambda _directory, names: {
            name for name in names if name in DECLARATION_INPUTS or name in {
                '__pycache__', 'capability_catalog.sqlite3', 'capability_catalog_editable.sqlite3',
            }
        })
        database = package_path / 'interface' / 'capability_catalog.sqlite3'
        source_catalog = Path(directory) / 'compiled.sqlite3'
        compiler = source / 'interface' / 'capability_sqlite_compiler.py'
        subprocess.run([sys.executable, '-I', '-S', str(compiler), str(source), str(source_catalog)], check=True)
        with closing(sqlite3.connect(f'{source_catalog.as_uri()}?mode=ro', uri=True)) as source_connection, closing(sqlite3.connect(database)) as target_connection:
            original_dispatch = json.loads((source / 'capability_cli_dispatch_bindings.json').read_text())
            compiled_dispatch = source_connection.execute(
                'SELECT command, declaration_json FROM capability_cli_dispatch_declaration ORDER BY rowid'
            )
            assert list(original_dispatch.items()) == [(name, json.loads(record)) for name, record in compiled_dispatch]
            source_connection.backup(target_connection)
        environment = os.environ.copy()
        environment['CAPABILITY_ISOLATION_IMPORT_PATHS'] = json.dumps(sys.path)
        for case in SURFACE_CASES:
            result = subprocess.run(
                [sys.executable, '-S', str(Path(__file__).resolve()), '--case', case, str(package_path)],
                env=environment, capture_output=True, text=True, check=False,
            )
            if case in EXPECTED_DECLARATION_FAILURES:
                assert result.returncode != 0, f'{case}: unexpected pass; remove expected failure'
                last_line = result.stderr.splitlines()[-1]
                missing_file = last_line.startswith('FileNotFoundError:') and any(
                    name in last_line for name in DECLARATION_INPUTS
                )
                missing_module = last_line == "ModuleNotFoundError: No module named 'spendguard.interface.capability_registry'"
                assert missing_file or missing_module, (case, result.stderr)
                print(f'{case}: XFAIL ({result.stderr.splitlines()[-1]})')
            else:
                assert result.returncode == 0, (case, result.stderr)
                print(f'{case}: PASS')


def verify_mutated_cli_dispatch_catalog_roundtrip():
    """The compiler must retain every field and order from changed dispatch input."""
    source = Path(__file__).resolve().parents[1] / 'src' / 'spendguard'
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-dispatch-roundtrip-') as directory:
        package = Path(directory) / 'spendguard'
        shutil.copytree(source, package, ignore=shutil.ignore_patterns('__pycache__', '*.sqlite3'))
        declarations = package / 'capability_cli_dispatch_bindings.json'
        records = json.loads(declarations.read_text(encoding='utf-8'))
        first_record = next(iter(records.values()))
        first_record['source_evidence'] += ' [compiler round-trip mutation]'
        declarations.write_text(json.dumps(records), encoding='utf-8')
        output = Path(directory) / 'compiled.sqlite3'
        compiler = package / 'interface' / 'capability_sqlite_compiler.py'
        subprocess.run([sys.executable, '-I', '-S', str(compiler), str(package), str(output)], check=True)
        with closing(sqlite3.connect(output)) as connection:
            rows = connection.execute('SELECT command, declaration_json FROM capability_cli_dispatch_declaration ORDER BY rowid')
            assert [(name, json.loads(record)) for name, record in rows] == list(records.items())
    print('mutated CLI dispatch compiler round-trip: PASS')


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--case':
        sys.path.extend(json.loads(os.environ['CAPABILITY_ISOLATION_IMPORT_PATHS']))
        execute_isolated_capability_generator(sys.argv[2], Path(sys.argv[3]))
    else:
        verify_mutated_cli_dispatch_catalog_roundtrip()
        verify_catalog_only_capability_generators()
