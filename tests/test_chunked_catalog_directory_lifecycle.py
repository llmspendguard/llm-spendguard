"""The suite shares one disposable capability catalogue across isolated children."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-chunked-catalog-directory-lifecycle-")
import importlib.util
import os
from pathlib import Path
from unittest.mock import patch

from spendguard.store.configuration.capability_catalog_settings import CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY

CATALOG_RUNNER_ROOT = Path(__file__).resolve().parents[1]
CATALOG_RUNNER_PATH = CATALOG_RUNNER_ROOT / "scripts" / "test" / "chunked_suite.py"
CATALOG_RUNNER_SCALE = 1


def verify_chunked_catalog_directory_lifecycle():
    specification = importlib.util.spec_from_file_location("catalog_directory_lifecycle_runner", CATALOG_RUNNER_PATH)
    runner = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(runner)
    previous = os.environ.get(CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY)
    seen = []

    def inspect_chunked_catalog_children(_path, _scale):
        directory = os.environ[CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY]
        assert Path(directory).is_dir()
        with (runner.tempfile.TemporaryDirectory(dir=runner.GATE_SHORT_TMPDIR_BASE) as home,
              patch.dict(os.environ, {runner.CHUNKED_SELECTION_FILE_ENV: "outer-selection"})):
            first = runner._child_env(home, home, CATALOG_RUNNER_SCALE)
            second = runner._child_env(home, home, CATALOG_RUNNER_SCALE)
        assert runner.CHUNKED_SELECTION_FILE_ENV not in first
        assert runner.CHUNKED_SELECTION_FILE_ENV not in second
        assert first[CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY] == directory
        assert second[CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY] == directory
        seen.append(Path(directory))
        return 0, "", ""

    with (patch.dict(os.environ, {}, clear=False),
          patch.object(runner, "_test_files", return_value=[str(CATALOG_RUNNER_PATH)]),
          patch.object(runner, "defined_case_reachability_failures", return_value={}),
          patch.object(runner, "measure_isolated_runner_budget_scale", return_value=(0, CATALOG_RUNNER_SCALE)),
          patch.object(runner, "_run_one", side_effect=inspect_chunked_catalog_children),
          patch.object(runner.subprocess, "run") as lint):
        os.environ.pop(CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY, None)
        lint.return_value.returncode = 0
        assert runner.main(["--chunk", "1/1"]) == 0
        assert runner.main(["--chunk", "1/1"]) == 0
        assert CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY not in os.environ
    assert len(set(seen)) == len(seen)
    assert all(not directory.exists() for directory in seen)
    assert os.environ.get(CAPABILITY_CATALOG_DIRECTORY_ENVIRONMENT_KEY) == previous


verify_chunked_catalog_directory_lifecycle()
print("Chunked catalogue directory lifecycle passed")
