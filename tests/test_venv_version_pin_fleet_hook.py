"""Pinned scratch consumers retain their package and are identified in fleet output."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-version-pin-hook-")
import contextlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import traceback
from types import SimpleNamespace
from unittest.mock import patch
import venv

import spendguard
from spendguard import config, fleet, setup
from spendguard.interface import cli
from spendguard.platform import manifest

PIN_FIXTURE_VERSION = "1.2.3"
INSTALLED_FIXTURE_VERSION = "1.2.4"
RUNNING_FIXTURE_VERSION = "1.2.5"
MALFORMED_FIXTURE_VERSION = "not a version"
PIN_FIXTURE_FILENAME = ".spendguard-version-pin"


def test_pin_install_hook_preserves_consumer_package():
    with tempfile.TemporaryDirectory(prefix="sg-pin-install-") as temporary:
        target = Path(temporary) / "venv"
        venv.EnvBuilder(with_pip=False).create(target)
        (target / PIN_FIXTURE_FILENAME).write_text(PIN_FIXTURE_VERSION)
        purelib = Path(setup._interpreter_purelib(str(target / "bin" / "python")))
        package = purelib / "spendguard"
        package.mkdir()
        package_marker = package / "__init__.py"
        package_marker.write_text("# installed package\n")
        metadata = purelib / ("llm_spendguard-" + PIN_FIXTURE_VERSION + ".dist-info")
        metadata.mkdir()
        (metadata / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: llm-spendguard\nVersion: {PIN_FIXTURE_VERSION}\n")
        with patch.object(manifest, "inspect_current_interpreter_install_kind", return_value={"install_kind": manifest.MANIFEST_EDITABLE_KIND}), \
             patch.object(setup, "refresh_consumer_editable_package") as refresh, \
             patch.object(setup, "_startup_gate_active", return_value=True), \
             patch.object(setup, "_sdk_gate_states", return_value={name: "absent" for name in setup._GATED_SDKS}), \
             patch.object(setup, "_run_user_site_locked_probe", return_value=SimpleNamespace(stdout="", stderr="")):
            assert setup.install_hook(venv=os.fspath(target)) == 0
            refresh.assert_not_called()
        assert package_marker.read_text() == "# installed package\n"
        assert (target / PIN_FIXTURE_FILENAME).read_text() == PIN_FIXTURE_VERSION


def test_pin_user_hook_refuses_checkout_injection():
    with tempfile.TemporaryDirectory(prefix="sg-pin-user-hook-") as temporary:
        root = Path(temporary)
        target = root / "venv"
        venv.EnvBuilder(with_pip=False).create(target)
        (target / PIN_FIXTURE_FILENAME).write_text(PIN_FIXTURE_VERSION)
        userbase = root / "userbase"
        with patch.dict(os.environ, {"HOME": str(root), "PYTHONUSERBASE": str(userbase)}):
            assert setup.install_hook(user=True, python=str(target / "bin" / "python")) != 0
        assert not list(userbase.rglob("usercustomize.py"))
        assert (target / PIN_FIXTURE_FILENAME).read_text() == PIN_FIXTURE_VERSION


def test_pin_fleet_stale_names_versions():
    with tempfile.TemporaryDirectory(prefix="sg-pin-fleet-") as temporary:
        target = Path(temporary) / "venv"
        venv.EnvBuilder(with_pip=False).create(target)
        (target / PIN_FIXTURE_FILENAME).write_text(PIN_FIXTURE_VERSION)
        purelib = Path(setup._interpreter_purelib(str(target / "bin" / "python")))
        metadata = purelib / ("llm_spendguard-" + INSTALLED_FIXTURE_VERSION + ".dist-info")
        metadata.mkdir()
        (metadata / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: llm-spendguard\nVersion: {INSTALLED_FIXTURE_VERSION}\n")
        consumer = {"pid": os.getpid(), "venv_root": str(target), "python_executable": str(target / "bin" / "python"),
                    "version": RUNNING_FIXTURE_VERSION, "served_short": None, "cmdline": "fixture", "stale": True,
                    "liveness": "live", "identity_verified": True}
        output = io.StringIO()
        with patch.object(fleet, "running_consumers", return_value=[consumer]), \
             patch.object(fleet, "fleet_retired_identity_count", return_value=0), \
             contextlib.redirect_stdout(output):
            assert cli._dispatch(["fleet", "--stale"]) == 0
        rendered = output.getvalue().lower()
        assert "pinned" in rendered, rendered
        assert PIN_FIXTURE_VERSION in rendered, rendered
        assert INSTALLED_FIXTURE_VERSION in rendered, rendered


def test_pin_fleet_refresh_refuses_pinned_and_malformed():
    with tempfile.TemporaryDirectory(prefix="sg-pin-refresh-") as temporary:
        root = Path(temporary)
        targets = [root / "pinned", root / "malformed"]
        for target, content in zip(targets, (PIN_FIXTURE_VERSION, MALFORMED_FIXTURE_VERSION)):
            venv.EnvBuilder(with_pip=False).create(target)
            (target / PIN_FIXTURE_FILENAME).write_text(content)
        with patch.object(config, "HOME", root), patch.object(fleet, "_refresh_editable_install") as refresh:
            with fleet._fleet_db() as connection:
                for index, target in enumerate(targets):
                    connection.execute("INSERT INTO consumers(pid,venv_root,python_executable) VALUES(?,?,?)",
                                       (os.getpid() + index, str(target), str(target / "bin" / "python")))
            results = [fleet.refresh_stale_installs(apply=apply) for apply in (False, True)]
            refresh.assert_not_called()
            for result in results:
                assert not result["refreshed"], result
                assert all(str(target) in str(result) for target in targets), result
                assert any(item.get("venv") == str(targets[1]) for item in result["failed"]), result


def test_pin_gated_run_reregisters_consumer():
    with tempfile.TemporaryDirectory(prefix="sg-pin-registration-") as temporary:
        root = Path(temporary)
        target = root / "venv"
        venv.EnvBuilder(with_pip=False).create(target)
        pin = target / PIN_FIXTURE_FILENAME
        pin.write_text(spendguard.__version__)
        purelib = Path(setup._interpreter_purelib(str(target / "bin" / "python")))
        shutil.copytree(Path(spendguard.__file__).parent, purelib / "spendguard")
        metadata = purelib / ("llm_spendguard-" + spendguard.__version__ + ".dist-info")
        metadata.mkdir()
        (metadata / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: llm-spendguard\nVersion: {spendguard.__version__}\n")
        (purelib / "litellm.py").write_text("success_callback = []\n")
        child_environment = dict(os.environ, HOME=str(root), SPENDGUARD_HOME=str(root / "spendguard-home"),
                                 PYTHONUSERBASE=str(root / "user-base"))
        child_environment.pop("GATE_DISABLE", None)
        child_environment.pop("SPENDGUARD_NO_AUTOINSTALL", None)
        child_environment.pop("PYTHONPATH", None)
        child_environment["PIN_TEST_ROOT"] = str(target)
        child_environment["PIN_TEST_EXPECTED"] = spendguard.__version__
        with patch.dict(os.environ, child_environment, clear=True):
            assert setup.install_hook(str(target), install_pkg=False, prefer_installed=True) == 0
        child_code = ("import os; from pathlib import Path; import spendguard; import litellm; "
                      "assert Path(spendguard.__file__).is_relative_to(Path(os.environ['PIN_TEST_ROOT'])); "
                      "assert spendguard.__version__ == os.environ['PIN_TEST_EXPECTED']; spendguard.require(); "
                      "from spendguard import fleet; "
                      "assert fleet.enforcing_interpreter_registration_status()['registered']")
        result = subprocess.run([str(target / "bin" / "python"), "-c", child_code],
                                env=child_environment, capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
        assert pin.read_text() == spendguard.__version__


if __name__ == "__main__":
    failures = []
    for regression in (test_pin_install_hook_preserves_consumer_package, test_pin_user_hook_refuses_checkout_injection,
                       test_pin_fleet_stale_names_versions,
                       test_pin_fleet_refresh_refuses_pinned_and_malformed, test_pin_gated_run_reregisters_consumer):
        try:
            regression()
            print(f"[OK] {regression.__name__}")
        except Exception:
            traceback.print_exc()
            failures.append(regression.__name__)
    if failures:
        raise SystemExit("[FAIL] " + ", ".join(failures))
