"""Pin management is available through the generated surfaces without installing packages."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-venv-pin-capabilities-")

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import venv

import spendguard
from spendguard import mcp_server
from spendguard.interface.capability_cli_callable_generation import registered_callable_cli_commands
from spendguard.interface.capability_cli_help_generation import build_capability_cli_help_root
from spendguard.interface.capability_registry import CAPABILITIES

PIN_COMMANDS = ("venv-pin-set", "venv-pin-show", "venv-pin-clear")
PIN_VERSION = "1.2.3"
INVALID_PIN_VERSION = "not a version"
PIN_MARKER = ".spendguard-version-pin"


def invoke_scratch_venv_pin_command(command, *arguments):
    """Call the product CLI with the isolated environment inherited from the runner."""
    return subprocess.run(
        [sys.executable, "-m", "spendguard", command, *arguments],
        capture_output=True, text=True, env=os.environ.copy(), check=False,
    )


def test_venv_pin_generated_surfaces_and_argument_help():
    """Each operation is declared once and exposed on all three generated surfaces."""
    generated = registered_callable_cli_commands()
    root = build_capability_cli_help_root()
    parsers = next(action.choices for action in root._actions
                   if isinstance(action, argparse._SubParsersAction))
    for command in PIN_COMMANDS:
        assert command in generated, command
        capability, variant = generated[command]
        assert sum(item.id == capability.id for item in CAPABILITIES) == 1
        assert spendguard.CAPABILITY_API_COVERAGE.get(capability.id), command
        assert mcp_server.CAPABILITY_MCP_COVERAGE.get(capability.id), command
        help_text = parsers[command].format_help()
        expected = {"venv", "version"} if command == PIN_COMMANDS[0] else {"venv"}
        assert expected <= {parameter.name for parameter in variant.parameters}
        for parameter in variant.parameters:
            assert parameter.help.strip(), (command, parameter.name)
            assert "--" + parameter.name.replace("_", "-") in help_text


def test_venv_pin_management_validation_and_no_install():
    """Set, show, clear and invalid requests operate only on the marker in a scratch venv."""
    with tempfile.TemporaryDirectory(prefix="sg-venv-pin-") as temporary:
        root = Path(temporary)
        environment = root / "environment"
        venv.EnvBuilder(with_pip=False).create(environment)
        marker = environment / PIN_MARKER
        inventory = {str(path.relative_to(environment)) for path in environment.rglob("*")}
        invalid_path = root / "not-a-venv"
        invalid_path.mkdir()
        invalid_venv = invoke_scratch_venv_pin_command(PIN_COMMANDS[0], "--venv", str(invalid_path), "--version", PIN_VERSION)
        assert not (invalid_path / PIN_MARKER).exists(), invalid_venv.stdout + invalid_venv.stderr
        assert invalid_venv.returncode != 0 or "error" in (invalid_venv.stdout + invalid_venv.stderr).lower()
        invalid_version = invoke_scratch_venv_pin_command(PIN_COMMANDS[0], "--venv", str(environment), "--version", INVALID_PIN_VERSION)
        assert not marker.exists(), invalid_version.stdout + invalid_version.stderr
        assert invalid_version.returncode != 0 or "error" in (invalid_version.stdout + invalid_version.stderr).lower()
        set_result = invoke_scratch_venv_pin_command(PIN_COMMANDS[0], "--venv", str(environment), "--version", PIN_VERSION)
        assert marker.is_file(), set_result.stdout + set_result.stderr
        assert marker.read_text(encoding="utf-8").strip() == PIN_VERSION
        assert {str(path.relative_to(environment)) for path in environment.rglob("*")} == inventory | {PIN_MARKER}
        show_result = invoke_scratch_venv_pin_command(PIN_COMMANDS[1], "--venv", str(environment))
        assert PIN_VERSION in show_result.stdout, show_result.stdout + show_result.stderr
        clear_result = invoke_scratch_venv_pin_command(PIN_COMMANDS[2], "--venv", str(environment))
        assert not marker.exists(), clear_result.stdout + clear_result.stderr
        again = invoke_scratch_venv_pin_command(PIN_COMMANDS[2], "--venv", str(environment))
        assert "not pinned" in (again.stdout + again.stderr).lower(), again.stdout + again.stderr


if __name__ == "__main__":
    test_venv_pin_generated_surfaces_and_argument_help()
    test_venv_pin_management_validation_and_no_install()
    print("venv pin capability surfaces and management verified")
