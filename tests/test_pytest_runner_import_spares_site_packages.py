"""Importing the pytest runner must spare shared site-packages; only the hook's creator removes it."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-pytest-runner-import-spares-site-packages-")
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tempfile

RUNNER_COV_PTH_REPO = Path(__file__).resolve().parents[1]
RUNNER_COV_PTH_TESTS = RUNNER_COV_PTH_REPO / "tests"
RUNNER_COV_PTH_FILENAME = "_spendguard_cov_subprocess.pth"
RUNNER_COV_PTH_COVERAGE_ENV = "SPENDGUARD_COVERAGE"
RUNNER_COV_PTH_ISOLATED_ENV = "SPENDGUARD_TEST_ISOLATED"
RUNNER_COV_PTH_HOOK_ENV = "SPENDGUARD_COVERAGE_HOOK"
RUNNER_COV_PTH_ENABLED = "1"
RUNNER_COV_PTH_SENTINEL = b"pre-existing coverage hook sentinel\n"
RUNNER_COV_PTH_CHILD_CODE = """
import json
from pathlib import Path
import sys
import sysconfig

sys.path.insert(0, sys.argv[1])
if json.loads(sys.argv[3]):
    original_get_paths = sysconfig.get_paths

    def get_paths_with_temporary_purelib(*args, **kwargs):
        paths = original_get_paths(*args, **kwargs).copy()
        paths["purelib"] = sys.argv[2]
        return paths

    sysconfig.get_paths = get_paths_with_temporary_purelib

import test_runner

coverage_path = test_runner._enable_startup_coverage() if json.loads(sys.argv[4]) else test_runner._COV_PTH
print(json.dumps({
    "cov_pth": coverage_path,
    "exists_after_import": coverage_path is not None and Path(coverage_path).exists(),
}))
"""


def runner_cov_pth_child_environment(isolated):
    environment = os.environ.copy()
    environment[RUNNER_COV_PTH_COVERAGE_ENV] = RUNNER_COV_PTH_ENABLED
    # Under coverage the outer controller exports its own hook; the import under test must start without one.
    environment.pop(RUNNER_COV_PTH_HOOK_ENV, None)
    if isolated:
        environment[RUNNER_COV_PTH_ISOLATED_ENV] = RUNNER_COV_PTH_ENABLED
    else:
        environment.pop(RUNNER_COV_PTH_ISOLATED_ENV, None)
    return environment


def runner_cov_pth_run_child(purelib, isolated, patch_purelib, install_hook=False):
    result = subprocess.run(
        [sys.executable, "-c", RUNNER_COV_PTH_CHILD_CODE, str(RUNNER_COV_PTH_TESTS),
         str(purelib), json.dumps(patch_purelib), json.dumps(install_hook)],
        cwd=RUNNER_COV_PTH_REPO, env=runner_cov_pth_child_environment(isolated),
        capture_output=True, text=True,
    )
    assert result.returncode == 0, (
        f"runner import child exited {result.returncode}; purelib={purelib}; "
        f"isolated={isolated}; patch_purelib={patch_purelib}; stderr={result.stderr}"
    )
    return json.loads(result.stdout.splitlines()[-1])


def verify_isolated_runner_import_spares_temporary_purelib():
    with tempfile.TemporaryDirectory() as directory:
        purelib = Path(directory)
        report = runner_cov_pth_run_child(purelib, isolated=True, patch_purelib=True)
        assert report["cov_pth"] is None, report
        assert report["exists_after_import"] is False, report
        assert list(purelib.iterdir()) == [], f"isolated import changed {purelib}"


def verify_controller_runner_import_installs_nothing():
    with tempfile.TemporaryDirectory() as directory:
        purelib = Path(directory)
        report = runner_cov_pth_run_child(purelib, isolated=False, patch_purelib=True)
        assert report["exists_after_import"] is False, report
        assert list(purelib.iterdir()) == [], f"controller import changed {purelib}"


def verify_startup_coverage_hook_creator_removes_owned_hook():
    with tempfile.TemporaryDirectory() as directory:
        purelib = Path(directory)
        hook = purelib / RUNNER_COV_PTH_FILENAME
        report = runner_cov_pth_run_child(purelib, isolated=False, patch_purelib=True, install_hook=True)
        assert report["cov_pth"] == str(hook), (report, hook)
        assert report["exists_after_import"] is True, (report, hook)
        assert not hook.exists(), f"controller-owned hook survived child exit: {hook}"


def verify_startup_coverage_hook_preserves_existing_hook():
    with tempfile.TemporaryDirectory() as directory:
        purelib = Path(directory)
        hook = purelib / RUNNER_COV_PTH_FILENAME
        hook.write_bytes(RUNNER_COV_PTH_SENTINEL)
        report = runner_cov_pth_run_child(purelib, isolated=False, patch_purelib=True, install_hook=True)
        assert report["cov_pth"] == str(hook), (report, hook)
        assert report["exists_after_import"] is True, (report, hook)
        assert hook.read_bytes() == RUNNER_COV_PTH_SENTINEL, f"existing hook changed: {hook}"


def verify_isolated_runner_import_spares_real_purelib():
    purelib = Path(sysconfig.get_paths()["purelib"])
    before = sorted(entry.name for entry in purelib.iterdir())
    report = runner_cov_pth_run_child(purelib, isolated=True, patch_purelib=False)
    after = sorted(entry.name for entry in purelib.iterdir())
    assert report["cov_pth"] is None, report
    assert report["exists_after_import"] is False, report
    assert after == before, (
        f"real purelib changed: {purelib}; added={sorted(set(after) - set(before))}; "
        f"removed={sorted(set(before) - set(after))}"
    )


if __name__ == "__main__":
    verify_isolated_runner_import_spares_temporary_purelib()
    print("[OK] isolated runner import spared temporary purelib")
    verify_controller_runner_import_installs_nothing()
    print("[OK] controller runner import installed no startup hook")
    verify_startup_coverage_hook_creator_removes_owned_hook()
    print("[OK] hook creator removed its own startup hook")
    verify_startup_coverage_hook_preserves_existing_hook()
    print("[OK] hook installer preserved a pre-existing startup hook")
    verify_isolated_runner_import_spares_real_purelib()
    print("[OK] isolated runner import spared real site-packages")
