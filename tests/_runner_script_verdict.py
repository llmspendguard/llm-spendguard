"""Shared CI and local verdict for standalone test scripts."""


def runner_script_failed(returncode, stdout):
    """Apply the CI script protocol to the exit status and stdout only."""
    return returncode != 0 or "[FAIL]" in stdout or "FAIL:" in stdout
