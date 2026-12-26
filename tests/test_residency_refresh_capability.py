"""The residency diagnostic exposes its actual refresh command."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-residency-refresh-capability-")

import contextlib
import io
import json
from pathlib import Path
from unittest.mock import Mock, patch

from _private_module_time import private_module_time

import spendguard
from spendguard import claudecode, config
from spendguard.interface.capability_registry import CAPABILITIES
from spendguard.interface import capability_registry, registered_cli_command_name
from spendguard.interface.capability_cli_dispatch_generation import invoke_registered_cli_command


def exercise_residency_refresh_capability():
    assert Path(spendguard.__file__).resolve().is_relative_to(Path(__file__).resolve().parents[1] / 'src'), spendguard.__file__
    command_name = registered_cli_command_name
    assert command_name('residency_refresh')
    for semantic_id, capabilities in [('missing_capability', ()), ('no_cli', (type('CapabilityFixture', (), {
            'semantic_id': 'no_cli', 'surfaces': ()})(),))]:
        with patch.object(capability_registry, 'CAPABILITIES', capabilities):
            try:
                command_name(semantic_id)
            except ValueError as error:
                assert semantic_id in str(error)
            else:
                raise AssertionError(f'{semantic_id} should have no CLI command')
    matches = [cap for cap in CAPABILITIES if any(
        binding.reference.endswith(':refresh_residency_summary_cache') for binding in cap.core_bindings)]
    assert len(matches) == 1, 'residency refresh must have exactly one registered capability'
    capability = matches[0]
    surfaces = {surface.surface: surface for surface in capability.surfaces}
    for name in ('CLI', 'API', 'MCP'):
        surface = surfaces[name]
        assert surface.present or (surface.absence_classification == 'DELIBERATE' and surface.reason)
    command = command_name('residency_refresh')
    assert command == surfaces['CLI'].names[0]
    assert command in claudecode.residency_summary_lines(refresh_command=command)[0]
    result = {'measured_recurring_usd': None}
    with patch.object(claudecode, 'residency_decomposition', return_value=result), contextlib.redirect_stdout(io.StringIO()):
        found, status = invoke_registered_cli_command(command, ['--conv-id', 'fixture'], [])
    assert found and status == 0
    assert (Path(config.db_path()).parent / claudecode.RESIDENCY_SUMMARY_CACHE_NAME).is_file()
    assert 'unknown' not in claudecode.residency_summary_lines(refresh_command=command)[0]
    cache_path = Path(config.db_path()).parent / claudecode.RESIDENCY_SUMMARY_CACHE_NAME
    cached = json.loads(cache_path.read_text())
    with patch.object(claudecode, "time", private_module_time(
            claudecode, time=Mock(return_value=cached['ts'] + claudecode.RESIDENCY_SUMMARY_FRESHNESS_SECONDS))):
        stale = claudecode.residency_summary_lines(refresh_command=command)[0]
    assert f'age {claudecode.RESIDENCY_SUMMARY_FRESHNESS_SECONDS:g}s' in stale
    assert f'limit {claudecode.RESIDENCY_SUMMARY_FRESHNESS_SECONDS:g}s' in stale
    assert command in stale


if __name__ == '__main__':
    exercise_residency_refresh_capability()
