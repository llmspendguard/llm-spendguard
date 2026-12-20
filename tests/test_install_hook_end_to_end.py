"""End-to-end install-hook regression using only isolated, offline state."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-install-hook-end-to-end-")
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from spendguard.platform.distribution import ignore_distribution_checkout_build_artifacts
from spendguard.setup import (
    _NO_BUILD_ISOLATION_OPTION,
    _consumer_editable_install_command,
    _declared_setuptools_build_requirement, distribution_packaging_evaluate,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONSUMER_VENV_DIRECTORY_NAME = "consumer-venv"
ISOLATED_SPENDGUARD_DIRECTORY_NAME = "spendguard-home"
FAKE_OPENAI_API_KEY = "offline-install-hook-openai-key"
FAKE_ANTHROPIC_API_KEY = "offline-install-hook-anthropic-key"
ENFORCING_DOCTOR_MARKER = "ENFORCING HERE: 🟢 YES"
STARTUP_GATE_MODULE_PROBE = "import sys; print('spendguard' in sys.modules)"
STARTUP_GATE_ACTIVE_OUTPUT = "True"
VENV_CONFIGURATION_FILE_NAME = "pyvenv.cfg"
SYSTEM_SITE_PACKAGES_ENABLED_SETTING = "include-system-site-packages = true"
SYSTEM_SITE_PACKAGES_DISABLED_SETTING = "include-system-site-packages = false"
BUILD_ISOLATION_FAILURE_MARKER = "No matching distribution found for setuptools"
EDITABLE_INSTALL_FAILURE_PREFIX = "editable build backend unavailable offline:"
PEP517_EDITABLE_INSTALL_OPTION = "--use-pep517"
PIPLESS_CONSUMER_DIRECTORY_NAME = "pipless-consumer-venv"
PIP_IMPORT_PROBE = "import pip"


def run_install_hook_end_to_end_regression():
    with tempfile.TemporaryDirectory(prefix="spendguard-install-hook-e2e-") as scratch_directory:
        scratch_root = Path(scratch_directory)
        checkout = scratch_root / "checkout"
        shutil.copytree(PROJECT_ROOT, checkout, ignore=ignore_distribution_checkout_build_artifacts)
        consumer_venv = scratch_root / CONSUMER_VENV_DIRECTORY_NAME
        isolated_spendguard_home = scratch_root / ISOLATED_SPENDGUARD_DIRECTORY_NAME
        subprocess.run(
            [sys.executable, "-m", "venv", "--system-site-packages", os.fspath(consumer_venv)],
            check=True,
            cwd=PROJECT_ROOT,
        )
        isolated_environment = os.environ.copy()
        isolated_environment.update({
            "HOME": os.fspath(scratch_root),
            "SPENDGUARD_HOME": os.fspath(isolated_spendguard_home),
            "SPENDGUARD_TEST_ISOLATED": "1",
            "PIP_NO_INDEX": "1",
            "PIP_NO_DEPS": "1",
            "OPENAI_API_KEY": FAKE_OPENAI_API_KEY,
            "ANTHROPIC_API_KEY": FAKE_ANTHROPIC_API_KEY,
        })
        isolated_environment.pop("PIP_FIND_LINKS", None)
        # This E2E proves install-hook wires an ENFORCING consumer venv — a property of the
        # installed hook, independent of the invoking shell's runtime kill switch. The kill switch
        # (GATE_DISABLE=1, set by `spendguard off`) leaks in via os.environ.copy() and the runner's
        # _child_env; left in place it forces install-hook's own startup-gate verification to report
        # INACTIVE, so the subprocess returns 1 and the test false-fails. Strip it so the test owns
        # its enforcement scenario and stays green whether or not the developer has the gate disabled.
        isolated_environment.pop("GATE_DISABLE", None)
        consumer_python = consumer_venv / "bin" / "python"
        declared_build_requirement = _declared_setuptools_build_requirement(PROJECT_ROOT)
        importable_backend_probe = subprocess.run(
            [os.fspath(consumer_python), "-c", (
                "import importlib.metadata as m; import setuptools; "
                "print(m.version('setuptools'))")],
            capture_output=True,
            text=True,
            env=isolated_environment,
            cwd=PROJECT_ROOT,
        )
        assert importable_backend_probe.returncode == 0, (
            f"{EDITABLE_INSTALL_FAILURE_PREFIX} {declared_build_requirement} not importable "
            f"in {consumer_python}: {importable_backend_probe.stderr}")
        assert distribution_packaging_evaluate("satisfies", [[declared_build_requirement, importable_backend_probe.stdout.strip()]])[0]

        isolated_build_reproduction = subprocess.run(
            [os.fspath(consumer_python), "-m", "pip", "install", "-e", os.fspath(checkout),
             PEP517_EDITABLE_INSTALL_OPTION, "--no-cache-dir"],
            capture_output=True,
            text=True,
            env=isolated_environment,
            cwd=checkout,
        )
        isolated_build_output = isolated_build_reproduction.stdout + isolated_build_reproduction.stderr
        assert isolated_build_reproduction.returncode != 0, isolated_build_output
        assert BUILD_ISOLATION_FAILURE_MARKER in isolated_build_output, isolated_build_output

        offline_install_command = _consumer_editable_install_command(
            consumer_python, PROJECT_ROOT, timeout=None, environment=isolated_environment)
        assert _NO_BUILD_ISOLATION_OPTION in offline_install_command
        install_result = subprocess.run(
            [sys.executable, "-m", "spendguard", "install-hook", "--venv", os.fspath(consumer_venv)],
            capture_output=True,
            text=True,
            env=isolated_environment,
            cwd=PROJECT_ROOT,
        )
        install_output = install_result.stdout + install_result.stderr
        assert install_result.returncode == 0, install_output
        assert "Traceback" not in install_output, install_output

        startup_probe_result = subprocess.run(
            [os.fspath(consumer_python), "-c", STARTUP_GATE_MODULE_PROBE],
            capture_output=True,
            text=True,
            env=isolated_environment,
            cwd=PROJECT_ROOT,
        )
        assert startup_probe_result.returncode == 0, startup_probe_result.stderr
        assert startup_probe_result.stdout.strip() == STARTUP_GATE_ACTIVE_OUTPUT, startup_probe_result.stdout

        venv_configuration = consumer_venv / VENV_CONFIGURATION_FILE_NAME
        venv_configuration_text = venv_configuration.read_text()
        assert SYSTEM_SITE_PACKAGES_ENABLED_SETTING in venv_configuration_text
        venv_configuration.write_text(venv_configuration_text.replace(
            SYSTEM_SITE_PACKAGES_ENABLED_SETTING,
            SYSTEM_SITE_PACKAGES_DISABLED_SETTING,
        ))
        doctor_result = subprocess.run(
            [os.fspath(consumer_python), "-m", "spendguard", "doctor"],
            capture_output=True,
            text=True,
            env=isolated_environment,
            cwd=PROJECT_ROOT,
        )
        doctor_output = doctor_result.stdout + doctor_result.stderr
        assert ENFORCING_DOCTOR_MARKER in doctor_output, doctor_output

        bare_venv = scratch_root / "bare-consumer-venv"
        subprocess.run([sys.executable, "-m", "venv", os.fspath(bare_venv)], check=True, cwd=PROJECT_ROOT)
        bare_python = bare_venv / "bin" / "python"
        subprocess.run(
            [os.fspath(bare_python), "-m", "pip", "uninstall", "--yes", distribution_packaging_evaluate("requirements", [declared_build_requirement])[0][1]],
            check=True,
            capture_output=True,
            text=True,
            cwd=PROJECT_ROOT,
        )
        try:
            _consumer_editable_install_command(
                bare_python, PROJECT_ROOT, timeout=None, environment=isolated_environment)
        except RuntimeError as backend_gap:
            assert str(backend_gap).startswith(EDITABLE_INSTALL_FAILURE_PREFIX), str(backend_gap)
            assert str(declared_build_requirement) in str(backend_gap), str(backend_gap)
            assert os.fspath(bare_python) in str(backend_gap), str(backend_gap)
        else:
            raise AssertionError("offline bare interpreter did not name its unavailable editable build backend")
        online_environment = isolated_environment.copy()
        online_environment.pop("PIP_NO_INDEX")
        bare_install_command = _consumer_editable_install_command(
            bare_python, PROJECT_ROOT, timeout=None, environment=online_environment)
        assert PEP517_EDITABLE_INSTALL_OPTION in bare_install_command
        assert _NO_BUILD_ISOLATION_OPTION not in bare_install_command

        pipless_consumer = scratch_root / PIPLESS_CONSUMER_DIRECTORY_NAME
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", os.fspath(pipless_consumer)],
                       check=True, cwd=PROJECT_ROOT)
        pipless_python = pipless_consumer / "bin" / "python"
        missing_pip_probe = subprocess.run([os.fspath(pipless_python), "-c", PIP_IMPORT_PROBE],
                                           capture_output=True, text=True, env=isolated_environment)
        assert missing_pip_probe.returncode != 0, missing_pip_probe.stdout
        pipless_install = subprocess.run(
            [sys.executable, "-m", "spendguard", "install-hook", "--venv", os.fspath(pipless_consumer)],
            capture_output=True, text=True, env=isolated_environment, cwd=PROJECT_ROOT)
        assert pipless_install.returncode == 0, pipless_install.stdout + pipless_install.stderr
        pipless_startup = subprocess.run(
            [os.fspath(pipless_python), "-c", STARTUP_GATE_MODULE_PROBE],
            capture_output=True, text=True, env=isolated_environment, cwd=PROJECT_ROOT)
        assert pipless_startup.returncode == 0, pipless_startup.stderr
        assert pipless_startup.stdout.strip() == STARTUP_GATE_ACTIVE_OUTPUT, pipless_startup.stdout
        subprocess.run([os.fspath(pipless_consumer / "bin" / "spendguard"), "--help"],
                       check=True, capture_output=True, text=True, env=isolated_environment, cwd=PROJECT_ROOT)


run_install_hook_end_to_end_regression()
print("[OK] install-hook completes and the consumer venv reports enforcing")
