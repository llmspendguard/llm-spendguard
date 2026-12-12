"""The residency diagnostic exposes its actual refresh command."""
import contextlib
import io
import json
from pathlib import Path
from unittest.mock import patch

import spendguard
from spendguard import claudecode, config
from spendguard.interface.capability_registry import CAPABILITIES
from spendguard.interface.capability_cli_dispatch_generation import invoke_registered_cli_command


def exercise_residency_refresh_capability():
    assert Path(spendguard.__file__).resolve().is_relative_to(Path(__file__).resolve().parents[1] / 'src'), spendguard.__file__
    matches = [cap for cap in CAPABILITIES if any(
        binding.reference.endswith(':refresh_residency_summary_cache') for binding in cap.core_bindings)]
    assert len(matches) == 1, 'residency refresh must have exactly one registered capability'
    capability = matches[0]
    surfaces = {surface.surface: surface for surface in capability.surfaces}
    for name in ('CLI', 'API', 'MCP'):
        surface = surfaces[name]
        assert surface.present or (surface.absence_classification == 'DELIBERATE' and surface.reason)
    command = surfaces['CLI'].names[0]
    assert command in claudecode.residency_summary_lines()[0]
    result = {'measured_recurring_usd': None}
    with patch.object(claudecode, 'residency_decomposition', return_value=result), contextlib.redirect_stdout(io.StringIO()):
        found, status = invoke_registered_cli_command(command, ['--conv-id', 'fixture'], [])
    assert found and status == 0
    assert (Path(config.db_path()).parent / claudecode.RESIDENCY_SUMMARY_CACHE_NAME).is_file()
    assert 'unknown' not in claudecode.residency_summary_lines()[0]
    cache_path = Path(config.db_path()).parent / claudecode.RESIDENCY_SUMMARY_CACHE_NAME
    cached = json.loads(cache_path.read_text())
    with patch.object(claudecode.time, 'time', return_value=cached['ts'] + claudecode.RESIDENCY_SUMMARY_FRESHNESS_SECONDS):
        stale = claudecode.residency_summary_lines()[0]
    assert f'age {claudecode.RESIDENCY_SUMMARY_FRESHNESS_SECONDS:g}s' in stale
    assert f'limit {claudecode.RESIDENCY_SUMMARY_FRESHNESS_SECONDS:g}s' in stale
    assert command in stale


if __name__ == '__main__':
    exercise_residency_refresh_capability()
