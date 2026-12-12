"""Actual CLI command help must expose registry controls or an explicit no-flags contract."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-cli-help-guard-")
import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from io import StringIO

from spendguard import cli
from spendguard._version import __version__ as CLI_VERSION_CONTRACT_VALUE
from spendguard.capability_cli_help_generation import build_capability_cli_help_root
from spendguard.capability_registry import CLI_ARGUMENT_PROJECTIONS, CLI_COMMAND_BINDINGS, CLI_COMMAND_GRAMMARS, MCP_CONTRACTS

CAPABILITY_LEGACY_CLI_CONTRACT_PATH = Path(__file__).parent / 'fixtures' / 'capability_legacy_cli_contract.json'
CAPABILITY_LEGACY_CLI_HANDLER_MODULE = (
    f"{cli.__package__.partition('.')[0]}.{cli.__name__.rsplit('.', 1)[-1]}"
)


def assert_capability_legacy_cli_contract_is_preserved():
    """Freeze the pre-registry command spellings, transports and grouped discovery contract."""
    contract = json.loads(CAPABILITY_LEGACY_CLI_CONTRACT_PATH.read_text())
    for name, expected in contract['legacy_dispatch_bindings'].items():
        assert name in CLI_COMMAND_BINDINGS, f'Legacy dispatch missing: {name}'
        actual = asdict(CLI_COMMAND_BINDINGS[name])
        actual.pop('source_evidence')
        actual = {key: value for key, value in actual.items() if value is not None}
        assert actual == expected, (name, actual, expected)
    registered = set(cli._all_commands())
    assert not any(name.startswith('capability-') for name in registered), registered
    for control in contract['help_controls']:
        output = StringIO()
        with redirect_stdout(output):
            assert cli._dispatch([control]) == 0, control
        rendered = output.getvalue()
        assert 'Full reference:' in rendered, control
        for entry in contract['grouped_help_entries']:
            assert entry['group'] + ':' in rendered, (control, entry)
            assert entry['name'] in registered, entry
            assert entry['description'] in rendered, (control, entry)
    root = build_capability_cli_help_root()
    advertised = next(action.choices for action in root._actions if isinstance(action, argparse._SubParsersAction))
    assert set(advertised) == registered, (set(advertised) - registered, registered - set(advertised))


def assert_capability_cli_help_is_complete(dispatch=cli._dispatch):
    """Exercise the installed dispatch path for every actual canonical command."""
    root = build_capability_cli_help_root()
    choices = next(action.choices for action in root._actions if isinstance(action, argparse._SubParsersAction))
    failures = []
    for name in CLI_COMMAND_GRAMMARS:
        assert name in choices, f"CLI parser missing: {name}"
    for name in choices:
        contract = CLI_COMMAND_GRAMMARS.get(name, {})
        output = StringIO()
        with redirect_stdout(output):
            try:
                dispatch([name, '--help'])
            except SystemExit as error:
                assert error.code in (None, 0), (name, error.code)
        help_text = output.getvalue()
        for projection in CLI_ARGUMENT_PROJECTIONS.values():
            if name in projection.commands and projection.dynamic_attributes.get('help') != 'argparse.SUPPRESS':
                for spelling in projection.names:
                    if spelling.startswith('-') and spelling not in help_text:
                        failures.append(f'{name}: missing {spelling}')
                for choice in projection.literal_attributes.get('choices', ()):
                    if str(choice) not in help_text:
                        failures.append(f'{name}: missing choice {choice}')
        if name == 'ledger-read':
            schema = next(item.schema for item in MCP_CONTRACTS if item.name == 'spendguard_ledger_read')
            for parameter, declaration in schema['properties'].items():
                spelling = parameter if parameter == 'operation' else '--' + parameter.replace('_', '-')
                if spelling not in help_text:
                    failures.append(f'{name}: missing {spelling}')
                for choice in declaration.get('enum', ()):
                    if str(choice) not in help_text:
                        failures.append(f'{name}: missing choice {choice}')
        if contract.get('takes_no_flags'):
            if 'Takes no flags.' not in help_text:
                failures.append(f'{name}: missing explicit no-flags declaration')
            continue
        parsers = [choices[name]]
        flags = set()
        while parsers:
            parser = parsers.pop()
            for action in parser._actions:
                if isinstance(action, argparse._SubParsersAction):
                    parsers.extend(action.choices.values())
                elif not isinstance(action, argparse._HelpAction) and action.help != argparse.SUPPRESS:
                    flags.update(action.option_strings)
                    for spelling in action.option_strings:
                        if spelling not in help_text:
                            failures.append(f'{name}: missing {spelling}')
                    for choice in action.choices or ():
                        if str(choice) not in help_text:
                            failures.append(f'{name}: missing choice {choice}')
        if not flags and 'Takes no flags.' in help_text:
            continue
        if not flags or not any(flag in help_text for flag in flags):
            failures.append(f'{name}: help exposes no real declared flag')
    assert not failures, '\n'.join(failures)


def assert_registered_cli_version_aliases_preserve_output():
    """Exercise every SSOT spelling bound to the version implementation."""
    version_aliases = {
        name for name, binding in CLI_COMMAND_BINDINGS.items()
        if binding.handler_ref == CAPABILITY_LEGACY_CLI_HANDLER_MODULE + ':' + cli.cli_core_version.__name__
    }
    assert version_aliases, 'The version handler must have registered spellings'
    assert any(name.startswith('--') for name in version_aliases), version_aliases
    for spelling in version_aliases:
        output = StringIO()
        with redirect_stdout(output):
            assert cli._dispatch([spelling]) == 0, spelling
        assert CLI_VERSION_CONTRACT_VALUE in output.getvalue().split(), (spelling, output.getvalue())


def assert_registered_cli_reviewed_offline_invocations():
    """Run reviewed offline handlers; help alone never reaches their implementations."""
    reviewed_invocations = {'models': (), 'version': ()}
    assert reviewed_invocations.keys() <= CLI_COMMAND_GRAMMARS.keys()
    with tempfile.TemporaryDirectory() as home:
        environment = os.environ.copy()
        environment['SPENDGUARD_HOME'] = home
        environment.pop('CODEX_SANDBOX', None)
        for command, arguments in reviewed_invocations.items():
            result = subprocess.run(
                [sys.executable, '-c',
                 'from spendguard.interface.cli import main; raise SystemExit(main())',
                 command, *arguments],
                env=environment, capture_output=True, text=True, check=False,
            )
            assert result.returncode == 0, (command, result.returncode, result.stdout, result.stderr)
    unreviewed = sorted(CLI_COMMAND_GRAMMARS.keys() - reviewed_invocations.keys())
    print('UNREVIEWED (help exercised; safe offline handler invocation not established): ' + ', '.join(unreviewed))


if __name__ == '__main__':
    assert_capability_legacy_cli_contract_is_preserved()
    assert_capability_cli_help_is_complete()
    assert_registered_cli_version_aliases_preserve_output()
    assert_registered_cli_reviewed_offline_invocations()
    print('CLI help guard: every actual command exposes flags or its no-flags declaration')
