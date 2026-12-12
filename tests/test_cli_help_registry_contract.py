"""Regression checks for registry-derived CLI help."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-cli-help-registry-contract-")
from spendguard.interface.capability_cli_help_generation import render_capability_cli_help
from spendguard.interface.capability_registry import CLI_ARGUMENT_PROJECTIONS, MCP_CONTRACTS


def test_dispatch_id_is_optional_in_help_and_registry():
    projection = CLI_ARGUMENT_PROJECTIONS['dispatch/cli._dispatch/parser/--id']
    assert not projection.literal_attributes.get('required', False)
    assert '[--id ' in render_capability_cli_help('dispatch')
    assert 'aggregate' in render_capability_cli_help('dispatch')


def test_ledger_help_contains_schema_and_operation_requirements():
    schema = next(item.schema for item in MCP_CONTRACTS if item.name == 'spendguard_ledger_read')
    text = render_capability_cli_help('ledger-read')
    for name, declaration in schema['properties'].items():
        assert (name if name == 'operation' else '--' + name.replace('_', '-')) in text
        for choice in declaration.get('enum', ()):
            assert choice in text
    for operation, names in schema['x-operation-requirements'].items():
        assert operation in text
        for name in names:
            assert '--' + name.replace('_', '-') in text


if __name__ == '__main__':
    test_dispatch_id_is_optional_in_help_and_registry()
    test_ledger_help_contains_schema_and_operation_requirements()
    print('CLI registry help contract: passed')
