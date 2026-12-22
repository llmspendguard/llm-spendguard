"""Scratch-host regression for unattributed cached release wheels."""

from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-unattributed-wheel-")

import contextlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

from spendguard.platform import distribution, fleet
from spendguard.platform import offline_python_build
from _distribution_runtime_dependency_fixture import (
    DISTRIBUTION_PIN_GIT_EMAIL, DISTRIBUTION_PIN_GIT_NAME, DISTRIBUTION_PIN_PACKAGE,
    DISTRIBUTION_PIN_TIMEOUT, distribution_pin_project,
)

SCRATCH_RELEASE_VERSIONS = ("0.16.83", "0.16.84")
SCRATCH_PYTHON = Path("bin") / "python"
SCRATCH_POLICY = {"probe_timeout_s": DISTRIBUTION_PIN_TIMEOUT, "install_timeout_s": DISTRIBUTION_PIN_TIMEOUT}


def run_unattributed_scratch_command(*arguments, env):
    return subprocess.run([str(argument) for argument in arguments], env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def test_unattributed_scratch_wheels_converge_rollback_and_roll_forward():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        home = root / "home"
        home.mkdir()
        environment = dict(os.environ, HOME=str(home), SPENDGUARD_HOME=str(home / "state"),
                           PYTHONUSERBASE=str(home / "user"), PYTHONNOUSERSITE="1", PIP_NO_INDEX="1")
        environment.pop("PYTHONPATH", None)
        checkout = root / "checkout"
        distribution_pin_project(checkout, DISTRIBUTION_PIN_PACKAGE, SCRATCH_RELEASE_VERSIONS[0], "spendguard")
        builder = root / "builder"
        run_unattributed_scratch_command(sys.executable, "-m", "venv", builder, env=environment)
        builder_python = builder / SCRATCH_PYTHON
        offline_python_build.ensure_python_build_backend(checkout, str(builder_python))
        (checkout / "src" / "spendguard" / "platform" / "__init__.py").write_text("")
        manifest = checkout / "pyproject.toml"
        def write_unattributed_scratch_release(version):
            (checkout / "src" / "spendguard" / "platform" / "__init__.py").write_text(
                f"__version__ = {version!r}\n")
            (checkout / "src" / "spendguard" / "__init__.py").write_text(
                f"__version__ = {version!r}\ndef install(): pass\ndef require(): pass\n")
            (checkout / "setup.py").write_text(
                "from setuptools import setup\n"
                f"setup(name={DISTRIBUTION_PIN_PACKAGE!r}, version={version!r}, "
                "packages=['spendguard'], package_dir={'': 'src'})\n")
            manifest.write_text('[build-system]\nrequires = ["setuptools>=64"]\nbuild-backend = "setuptools.build_meta"\n'
                                f'\n[project]\nname = {DISTRIBUTION_PIN_PACKAGE!r}\nversion = {version!r}\ndependencies = []\n')
        def run_unattributed_scratch_git(*arguments):
            return run_unattributed_scratch_command("git", "-C", checkout, *arguments, env=environment)
        run_unattributed_scratch_git("init", "-q")
        commits = []
        cache = home / distribution.DISTRIBUTION_WHEELS_DIRECTORY
        cache.mkdir()
        for version in SCRATCH_RELEASE_VERSIONS:
            shutil.rmtree(checkout / "build", ignore_errors=True)
            for generated_metadata in (checkout / "src").glob("*.egg-info"):
                shutil.rmtree(generated_metadata)
            write_unattributed_scratch_release(version)
            run_unattributed_scratch_git("add", ".")
            run_unattributed_scratch_git("-c", f"user.name={DISTRIBUTION_PIN_GIT_NAME}", "-c", f"user.email={DISTRIBUTION_PIN_GIT_EMAIL}",
                "commit", "-qm", version)
            commits.append(run_unattributed_scratch_git("rev-parse", "HEAD"))
            run_unattributed_scratch_git("tag", f"v{version}")
            run_unattributed_scratch_command(builder_python, "-m", "pip", "wheel", "--no-index", "--no-deps",
                                            "--no-build-isolation", "--wheel-dir", cache, checkout, env=environment)
        assert len(list(cache.glob("*.whl"))) == len(SCRATCH_RELEASE_VERSIONS)
        assert not list(cache.glob("*" + distribution.DISTRIBUTION_WHEEL_PROVENANCE_SUFFIX))
        consumer = root / "consumer"
        run_unattributed_scratch_command(sys.executable, "-m", "venv", consumer, env=environment)
        python = consumer / SCRATCH_PYTHON
        run_unattributed_scratch_command(python, "-m", "pip", "install", "--no-index", "--no-deps", "--find-links",
                                        cache, f"{DISTRIBUTION_PIN_PACKAGE}=={SCRATCH_RELEASE_VERSIONS[0]}", env=environment)
        def read_unattributed_scratch_git(*arguments):
            result = subprocess.run(["git", "-C", str(checkout), *arguments], env=environment,
                                    capture_output=True, text=True)
            return result.stdout.strip() if result.returncode == 0 else None
        probe = distribution.probe_distribution_interpreter
        def probe_unattributed_scratch_python(python_path, policy):
            return {**probe(python_path, policy), "gate_enforcing": True}
        audit = {"consumers": [], "pruned_at_depth": []}
        inventory = {"interpreters": [{"python": str(python), "venv": str(consumer), "kind": "venv"}], "gaps": []}
        patches = [patch.dict(os.environ, environment, clear=True), patch.object(distribution.config, "HOME", home),
                   patch.object(distribution.release, "green_pointer", return_value={"sha": commits[-1], "version": SCRATCH_RELEASE_VERSIONS[-1]}),
                   patch.object(distribution.release, "_git_src", side_effect=read_unattributed_scratch_git),
                   patch.object(distribution, "distribution_policy", return_value=SCRATCH_POLICY),
                   patch.object(distribution, "prepare_distribution_checkout", return_value=checkout),
                   patch.object(distribution, "ensure_distribution_build_pip"),
                   patch.object(distribution, "ensure_distribution_build_backend"),
                   patch.object(fleet, "interpreter_registration_refusal", return_value=None),
                   patch("spendguard.platform.host_scheduler_boundary.require_host_installation_consistency"),
                   patch.object(distribution.setup, "discover_distribution_interpreters", return_value=inventory),
                   patch.object(distribution.consumer_audit, "audit_consumer_workspaces", return_value=audit),
                   patch.object(distribution.setup._platform_accessors, "resolve_discover_host_spendguard_installations", return_value=[]),
                   patch.object(distribution, "attest_distribution_daemons", return_value=[]),
                   patch.object(distribution, "attest_distribution_api_consumers", return_value=[]),
                   patch.object(distribution, "attest_distribution_host", return_value=distribution.distribution_surface_row("host", "host", True, True)),
                   patch.object(distribution, "probe_distribution_interpreter", side_effect=probe_unattributed_scratch_python),
                   patch.object(distribution.setup, "install_hook", return_value=0)]
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(distribution.sys, "executable", str(builder_python)))
            for item in patches:
                stack.enter_context(item)
            refresh = stack.enter_context(patch.object(distribution.setup, "refresh_consumer_wheel_package",
                                                       wraps=distribution.setup.refresh_consumer_wheel_package))
            for requested, expected, expected_refreshes in ((None, 1, 1), (None, 1, 1),
                                                           (SCRATCH_RELEASE_VERSIONS[0], 0, 2), (None, 1, 3)):
                result = distribution.distribute_fleet(settings={}, roots=[], version=requested)
                if result["exit_code"]:
                    print("SCRATCH_FAILURE", [(row["surface"], row["straggler_reason"],
                        {key: (row.get("probe") or {}).get(key) for key in ("confirmed", "version", "metadata_version", "import_path", "sha", "dirty")}) for row in result["surfaces"]], flush=True)
                assert result["exit_code"] == 0, [(row["surface"], row["straggler_reason"]) for row in result["surfaces"]]
                assert result["target"]["sha"] == commits[expected], result
                actual = run_unattributed_scratch_command(python, "-c", "import spendguard; print(spendguard.__version__)", env=environment)
                assert actual == SCRATCH_RELEASE_VERSIONS[expected]
                assert refresh.call_count == expected_refreshes


if __name__ == "__main__":
    test_unattributed_scratch_wheels_converge_rollback_and_roll_forward()
