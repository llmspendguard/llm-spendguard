"""A runner import in a child must not take ownership of a shared coverage hook."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-runner-coverage-hook-ownership-")
import os
from pathlib import Path
import subprocess
import sys
import tempfile

COVERAGE_OWNERSHIP_HOOK = "_spendguard_cov_subprocess.pth"
COVERAGE_OWNERSHIP_CONTENT = b"existing owner\n"
COVERAGE_OWNERSHIP_ENABLE = "1"
COVERAGE_OWNERSHIP_CHILD = """
import importlib.util
import sysconfig
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(sys.argv[1]).parent))
with patch.object(sysconfig, 'get_paths', return_value={'purelib': sys.argv[2]}):
    spec = importlib.util.spec_from_file_location('coverage_ownership_runner', sys.argv[1])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
"""

with tempfile.TemporaryDirectory() as directory:
    hook = Path(directory) / COVERAGE_OWNERSHIP_HOOK
    hook.write_bytes(COVERAGE_OWNERSHIP_CONTENT)
    environment = dict(os.environ, SPENDGUARD_COVERAGE=COVERAGE_OWNERSHIP_ENABLE)
    environment.pop("SPENDGUARD_COVERAGE_HOOK", None)
    subprocess.run([sys.executable, "-c", COVERAGE_OWNERSHIP_CHILD,
                    str(Path(__file__).with_name("test_runner.py")), directory],
                   check=True, env=environment)
    assert hook.exists() and hook.read_bytes() == COVERAGE_OWNERSHIP_CONTENT, (
        "importing the runner rewrote or removed another process's coverage hook")
print("PASS runner import preserves another process's coverage hook")
