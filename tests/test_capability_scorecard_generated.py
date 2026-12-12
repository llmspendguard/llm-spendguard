"""Keep the committed scorecard synchronized with the compiled catalog."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-scorecard-generated-")
import os
from pathlib import Path
import sqlite3
import tempfile


def verify_scorecard_export_inventory(connection, binding_reader=None):
    """Compare classified bindings to the actual generated and registered exports."""
    from spendguard.interface import mcp_server
    from spendguard.interface.capability_cli_callable_generation import registered_callable_cli_commands
    from spendguard.interface.capability_core_classification import capability_classification_bindings, capability_surface_references
    from spendguard.interface.capability_registry import CAPABILITIES, CLI_COMMAND_BINDINGS, MCP_CONTRACTS
    from spendguard.interface.capability_surface_generation import build_capability_api_exports, build_generated_capability_tools
    from functools import partial

    expected = set()
    exports, coverage = build_capability_api_exports()
    for capability_id, names in coverage.items():
        expected.update((capability_id, 'API', name, exports[name].variant.reference, 'generated') for name in names)
    generated, coverage = build_generated_capability_tools(mcp_server.register_mcp_tool, mcp_server.MCPRegistrationInventory())
    generated_ids = {name: capability_id for capability_id, names in coverage.items() for name in names}
    contracts = {contract.name: contract for contract in MCP_CONTRACTS}
    canonical_dispatch, _ = mcp_server.build_registry_mcp_tool_dispatch()
    runtime_mcp = set()
    for name, entry in mcp_server._TOOLS.items():
        handler = entry[2]
        if name in generated_ids:
            capability_id = generated_ids[name]
            canonical = generated[name][2]
            assert isinstance(handler, partial) and handler.func is canonical.func
            assert handler.args == canonical.args and handler.keywords == canonical.keywords
            assert handler is mcp_server.CAPABILITY_MCP_DISPATCH[(capability_id, name)]
            runtime_mcp.add((capability_id, 'MCP', name, canonical.args[0].reference, 'generated'))
        elif name in contracts:
            contract = contracts[name]
            canonical = canonical_dispatch[name][2]
            assert handler.__code__ is canonical.__code__ and handler.__defaults__ == canonical.__defaults__
            runtime_mcp.update((capability_id, 'MCP', name, contract.reference, 'legacy')
                               for capability_id in contract.capability_ids or (None,))
        else:
            runtime_mcp.add((None, 'MCP', name, None, 'unregistered'))
    for capability_id, names in coverage.items():
        expected.update((capability_id, 'MCP', name, generated[name][2].args[0].reference, 'generated') for name in names)
    for contract in MCP_CONTRACTS:
        assert contract.name in mcp_server._TOOLS
        expected.update((capability_id, 'MCP', contract.name, contract.reference, 'legacy')
                        for capability_id in contract.capability_ids or (None,))
    commands = registered_callable_cli_commands()
    for capability in CAPABILITIES:
        surface = next(item for item in capability.surfaces if item.surface == 'CLI')
        for name in surface.names if surface.present else ():
            if name in CLI_COMMAND_BINDINGS:
                reference = CLI_COMMAND_BINDINGS[name].handler_ref
            elif name in commands and commands[name][0].id == capability.id:
                reference = commands[name][1].reference
            else:
                continue
            expected.add((capability.id, 'CLI', name, reference, 'projection'))
    actual_rows = connection.execute('SELECT capability_id, surface, export_name, reference, origin FROM capability_export_binding').fetchall()
    assert len(actual_rows) == len(set(actual_rows))
    classified_mcp = {row for row in actual_rows if row[1] == 'MCP'}
    assert classified_mcp == runtime_mcp, (classified_mcp - runtime_mcp, runtime_mcp - classified_mcp)
    assert set(actual_rows) == expected, (expected - set(actual_rows), set(actual_rows) - expected)
    from collections import Counter
    binding_reader = binding_reader or capability_classification_bindings
    for capability in CAPABILITIES:
        expected_references = Counter(row[3] for row in expected if row[0] == capability.id)
        bindings = binding_reader(capability, connection, connection)
        classified = Counter(binding.reference for binding in bindings if binding is not None)
        classified.subtract(binding.reference for binding in capability.core_bindings)
        assert +classified == expected_references, capability.id
        for surface in capability.surfaces:
            references = Counter(capability_surface_references(capability, surface, connection))
            exported = Counter(row[3] for row in expected if row[0] == capability.id and row[1] == surface.surface)
            assert references == exported, (capability.id, surface.surface)


def check_generated_capability_scorecard():
    """Compare the complete rendering and require classification of every capability."""
    from spendguard.interface.capability_cli_projection_models import capability_write_export_inventory

    with sqlite3.connect(':memory:') as inventory:
        inventory.execute('CREATE TABLE capability_export_binding '
                          '(capability_id TEXT, surface TEXT, export_name TEXT, reference TEXT, origin TEXT)')
        legacy = {'name': 'fixture_unmapped_tool', 'reference': 'fixture:unmapped', 'capability_ids': []}
        capability_write_export_inventory(inventory, (), {}, [legacy])
        assert inventory.execute('SELECT capability_id, export_name FROM capability_export_binding').fetchall() == [
            (None, legacy['name'])]
    with tempfile.TemporaryDirectory(prefix='spendguard-agent-scorecard-test-') as directory:
        os.environ['SPENDGUARD_HOME'] = directory
        from spendguard.interface.capability_sqlite_reader import open_capability_catalog
        from spendguard.interface.capability_scorecard_rendering import render_capability_scorecard

        with open_capability_catalog() as connection:
            verify_scorecard_export_inventory(connection)
            from unittest.mock import patch
            from spendguard.interface import mcp_server
            extra_name = 'fixture_extra_registered_tool'
            extra_inventory = {**mcp_server._TOOLS, extra_name: ('fixture', {}, lambda arguments: arguments)}
            # The previous one-way contract membership check accepts this inventory.
            from spendguard.interface.capability_registry import MCP_CONTRACTS
            assert all(contract.name in extra_inventory for contract in MCP_CONTRACTS)
            with patch.object(mcp_server, '_TOOLS', extra_inventory):
                try:
                    verify_scorecard_export_inventory(connection)
                except AssertionError as error:
                    assert extra_name in str(error)
                else:
                    raise AssertionError('Export inventory guard accepted an extra registered tool')
            generated_name = next(iter(mcp_server.MCP_GENERATED_IDENTITIES))[1]
            changed_inventory = dict(mcp_server._TOOLS)
            description, schema, _ = changed_inventory[generated_name]
            changed_inventory[generated_name] = (description, schema, lambda arguments: arguments)
            with patch.object(mcp_server, '_TOOLS', changed_inventory):
                try:
                    verify_scorecard_export_inventory(connection)
                except AssertionError:
                    pass
                else:
                    raise AssertionError('Export inventory guard accepted a different registered handler')
            try:
                verify_scorecard_export_inventory(connection, lambda capability, *_: capability.core_bindings)
            except AssertionError:
                pass
            else:
                raise AssertionError('Export inventory guard accepted omitted classified bindings')
            with sqlite3.connect(':memory:') as altered:
                connection.backup(altered)
                altered.execute('DELETE FROM capability_export_binding WHERE rowid = '
                                '(SELECT min(rowid) FROM capability_export_binding)')
                try:
                    verify_scorecard_export_inventory(altered)
                except AssertionError:
                    pass
                else:
                    raise AssertionError('Export inventory guard accepted a missing binding')
            total = connection.execute('SELECT count(*) FROM capability').fetchone()[0]
            classified = connection.execute('SELECT count(*) FROM capability_core_classification').fetchone()[0]
            assert classified == total, (classified, total)
            assert not connection.execute(
                "SELECT capability_id FROM capability_core_classification WHERE class = 'UNREVIEWED_PARTIAL' "
                "AND (core_reference IS NOT NULL OR candidate_core IS NULL OR unresolved_count < 1)"
            ).fetchall()
            assert not connection.execute(
                "SELECT capability_id FROM capability_surface_binding WHERE binding_kind = 'unreviewed' AND reason = ''"
            ).fetchall()
            assert connection.execute(
                "SELECT value FROM capability_scorecard WHERE section = 'Unresolved cells' AND label = ?",
                ('UNREVIEWED: raw-argv CLI handler',),
            ).fetchone()[0] > 0
            scorecard = connection.execute(
                "SELECT class, core_reference FROM capability_core_classification "
                "WHERE capability_id = (SELECT id FROM capability WHERE semantic_id = ?)",
                ('capability_scorecard',),
            ).fetchone()
            assert scorecard == ('SINGLE', 'spendguard.interface.capability_scorecard_rendering:render_capability_scorecard')
            kinds = connection.execute(
                "SELECT binding_kind FROM capability_surface_binding WHERE capability_id = "
                "(SELECT id FROM capability WHERE semantic_id = ?)", ('capability_scorecard',)
            ).fetchall()
            assert kinds == [('core',)] * 3, kinds
        expected = Path(__file__).resolve().parents[1] / 'docs' / 'CAPABILITY_SCORECARD.txt'
        assert expected.read_text(encoding='utf-8') == render_capability_scorecard()
    print('generated capability scorecard: passed')


if __name__ == '__main__':
    check_generated_capability_scorecard()
