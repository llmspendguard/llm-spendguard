"""Declared hook-free venvs stay unarmed and owned hooks are removed."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-hook-free-")
from pathlib import Path
import importlib.util
import sys
import subprocess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.platform import distribution, setup

PREPUSH_TEST_VENV_NAME = ".venv.prepush-ci"


def test_prepush_help_uses_checkout_without_package_import():
    script = Path(__file__).resolve().parents[1] / "scripts/test/prepush_ci_parity_gate.py"
    result = subprocess.run([sys.executable, "-I", str(script), "--help"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_unmarked_prepush_venv_is_declared_and_disarmed():
    with TemporaryDirectory() as scratch:
        venv = Path(scratch) / PREPUSH_TEST_VENV_NAME
        site = venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        site.mkdir(parents=True)
        (venv / "bin").mkdir()
        python = str(venv / "bin" / "python")
        Path(python).touch()
        owned = site / setup._SITECUSTOMIZE_HOOK_NAME
        owned.write_text(setup._SENTINEL)
        item = {"venv": str(venv), "kind": "venv"}
        with patch.object(setup, "_interpreter_purelib", return_value=str(site)), \
             patch.object(distribution, "inspect_distribution_install", side_effect=AssertionError("must not probe")):
            planned = distribution.plan_distribution_interpreter_sources({python: item}, {}, {})
            assert planned[0][3:] == ("hook_free_declared", None)
            rows = []
            distribution.append_distribution_interpreter_rows(
                planned, False, False, None, {}, {}, {}, None, None, {}, {}, rows)
        assert (venv / setup.HOOK_FREE_VENV_MARKER).is_file()
        assert not owned.exists()
        assert rows[0]["kind"] == "hook_free_declared"


def test_distribution_hook_free_declaration():
    with TemporaryDirectory() as scratch:
        venv = Path(scratch) / "venv"
        site = venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        site.mkdir(parents=True)
        marker = venv / setup.HOOK_FREE_VENV_MARKER
        marker.touch()
        (venv / "pyvenv.cfg").touch()
        (venv / "bin").mkdir()
        (venv / "bin" / "python").touch()
        assert setup.classify_distribution_interpreter_structure(venv / "bin" / "python")["hook_free_declared"]
        item = {"venv": str(venv), "kind": "venv"}
        python = str(venv / "bin" / "python")
        install = {"install_kind": "editable"}
        assert distribution.distribution_dev_venv_status(install, {}, venv) == ("hook_free_declared", None)
        assert not distribution.distribution_consumer_arm_allowed(venv, {}, {})
        site_hook = site / setup._SITECUSTOMIZE_HOOK_NAME
        pth_hook = site / setup._PTH_NAME
        site_hook.write_text(setup._SENTINEL)
        pth_hook.write_text(setup._PTH_SENTINEL)
        with patch.object(setup, "_interpreter_purelib", return_value=str(site)), \
             patch.object(setup, "install_hook") as arm:
            for check, dry_run, expected in ((True, False, "present"), (False, True, "would remove")):
                preview = []
                distribution.append_distribution_interpreter_rows(
                    [(python, item, install, "hook_free_declared", None)], check, dry_run, None, {}, {}, {},
                    None, None, {}, {}, preview)
                assert expected in preview[0]["action_taken"] and site_hook.exists() and pth_hook.exists()
            rows = []
            distribution.append_distribution_interpreter_rows(
                [(python, item, install, "hook_free_declared", None)], False, False, None, {}, {}, {},
                None, None, {}, {}, rows)
            assert not site_hook.exists() and not pth_hook.exists()
            assert rows[0]["kind"] == "hook_free_declared"
            assert rows[0]["straggler_reason"].startswith("UNREVIEWED: interpreter probe unavailable:")
            assert "removed" in rows[0]["action_taken"]
            arm.assert_not_called()
            site_hook.write_text("a foreign hook")
            distribution.disarm_declared_hook_free_venv(venv)
            assert site_hook.read_text() == "a foreign hook"
            distribution.converge_editable_dev_venv_after_live_probe(python, item, None, {}, None, {}, {}, None)
            arm.assert_not_called()
            marker.unlink()
            with patch.object(distribution, "probe_distribution_interpreter", return_value={}), \
                 patch.object(distribution, "distribution_foreign_source_reason", return_value=None), \
                 patch.object(distribution, "distribution_editable_install_already_on_target", return_value=True):
                arm.return_value = 0
                result = distribution.converge_editable_dev_venv_after_live_probe(
                    python, item, None, {}, None, {}, {}, None)
                assert result[1] is None
                arm.assert_called_once_with(str(venv), install_pkg=False)


def test_prepush_declares_reused_hook_free_environment():
    spec = importlib.util.spec_from_file_location(
        "prepush_ci_parity_gate", Path(__file__).resolve().parents[1] / "scripts/test/prepush_ci_parity_gate.py")
    parity = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(parity)
    with TemporaryDirectory() as scratch:
        cache = Path(scratch)
        (cache / "bin").mkdir()
        (cache / "bin" / "python").touch()
        stamp = cache / "stamp"
        stamp.write_text("fixture fingerprint")
        with patch.object(parity, "PREPUSH_CACHE", cache), patch.object(parity, "PREPUSH_STAMP", stamp), \
             patch.object(parity, "prepush_dependency_fingerprint", return_value="fixture fingerprint"), \
             patch.object(parity, "verify_prepush_hook_absence"), \
             patch.object(parity, "prepush_requirement_gaps", return_value=[]):
            parity.prepare_prepush_clean_interpreter({})
        assert (cache / setup.HOOK_FREE_VENV_MARKER).is_file()


if __name__ == "__main__":
    test_prepush_help_uses_checkout_without_package_import()
    test_unmarked_prepush_venv_is_declared_and_disarmed()
    test_distribution_hook_free_declaration()
    test_prepush_declares_reused_hook_free_environment()
    print("PASS: declared hook-free distribution")
