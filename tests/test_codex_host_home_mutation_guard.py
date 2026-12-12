"""A temporary spendguard home cannot mutate the real Codex home."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-host-home-mutation-guard-")
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard import config
from spendguard.generate.execution import codex_exec


def test_codex_host_home_mutation_refusal():
    with tempfile.TemporaryDirectory() as isolated:
        host = Path(isolated) / "codex"
        with patch.object(codex_exec, "CODEX_DEFAULT_HOME", str(host)), \
             patch.object(config, "HOME", Path(isolated) / "alternate"), \
             patch.object(config, "DEFAULT_SPENDGUARD_HOME", Path(isolated) / "canonical"):
            try:
                codex_exec.require_codex_host_home_mutation_alignment(host / "shell_snapshots")
            except codex_exec.CodexHostHomeMutationRefused:
                pass
            else:
                raise AssertionError("host Codex mutation was not refused")
            codex_exec.require_codex_host_home_mutation_alignment(Path(isolated) / "other")


if __name__ == "__main__":
    test_codex_host_home_mutation_refusal()
    print("Codex host home mutation guard: PASS")
