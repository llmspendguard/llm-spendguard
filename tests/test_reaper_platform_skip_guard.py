"""Offline proof that permission denial is not itself evidence of a sandbox."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reaper-platform-skip-guard-")
import errno
import os
from unittest.mock import patch

from test_reaper_real_platform_stdio_trio import stdio_sandbox_denial


def test_stdio_permission_skip_requires_codex_sandbox():
    denial = PermissionError(errno.EPERM, os.strerror(errno.EPERM))
    with patch.dict(os.environ, {"CODEX_SANDBOX": "seatbelt"}):
        assert stdio_sandbox_denial(denial)
    with patch.dict(os.environ, {}, clear=True):
        assert not stdio_sandbox_denial(denial)


if __name__ == "__main__":
    test_stdio_permission_skip_requires_codex_sandbox()
    print("OK permission skip requires Codex sandbox")
