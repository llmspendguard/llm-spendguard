"""The suite must discover and execute both codex warm regression guards."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-codex-warm-guard-discovery-")
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from scripts.test.chunked_suite import _test_files  # noqa: E402

CODEX_WARM_GUARD_CASES = {
    "test_codex_delegate_mcp_allowlist.py": (
        "test_codex_relative_worker_home_uses_spendguard_home",
        "test_codex_delegate_mcp_override_keeps_transport",
        "test_codex_delegate_discovers_plugin_stdio_and_keeps_http",
        "test_installed_codex_accepts_disabled_server_override",
    ),
    "test_delegate_phase_evidence.py": (
        "test_delegate_phase_evidence_preserves_hook_and_thread_scope",
        "test_delegate_process_phase_sidecar_is_visible_without_thread",
    ),
}
CODEX_WARM_GUARD_TEST_DIRECTORY = Path(__file__).resolve().parent
CODEX_WARM_GUARD_PASS_PREFIX = "PASS: "
CODEX_WARM_GUARD_SKIP_PREFIX = "SKIP: "


def validate_codex_warm_guard_execution(discovered, outputs):
    for filename, cases in CODEX_WARM_GUARD_CASES.items():
        assert filename in discovered, f"collector missed {filename}"
        lines = outputs[filename].splitlines()
        for case in cases:
            assert any(line.startswith(prefix + case) for line in lines
                       for prefix in (CODEX_WARM_GUARD_PASS_PREFIX, CODEX_WARM_GUARD_SKIP_PREFIX)), (
                f"{filename} did not execute {case}")


def run_codex_warm_guard_discovery_cases():
    discovered = {Path(path).name for path in _test_files()}
    outputs = {}
    for filename in CODEX_WARM_GUARD_CASES:
        with tempfile.TemporaryDirectory() as home:
            environment = dict(os.environ, SPENDGUARD_HOME=home)
            result = subprocess.run([sys.executable, str(CODEX_WARM_GUARD_TEST_DIRECTORY / filename)],
                                    env=environment, capture_output=True, text=True, check=True)
        outputs[filename] = result.stdout
    validate_codex_warm_guard_execution(discovered, outputs)
    print("PASS: collector discovers and executes every codex warm guard case")
    for old_discovery, old_outputs in ((set(), outputs), (discovered, dict.fromkeys(outputs, ""))):
        try:
            validate_codex_warm_guard_execution(old_discovery, old_outputs)
        except AssertionError:
            continue
        raise AssertionError("pre-fix false-green symptom was not rejected")
    print("PASS: pre-fix missing discovery and silent execution both fail the guard")


if __name__ == "__main__":
    run_codex_warm_guard_discovery_cases()
