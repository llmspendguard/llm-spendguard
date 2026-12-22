"""Hook setup reports and enforces the version retained in a consumer."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-hook-version-expectation-")
import contextlib
import io
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import venv
from spendguard import setup
from spendguard.platform import manifest

INSTALLED_VERSION = "1.2.3"
OTHER_VERSION = "2.3.4"


def exercise_hook_version_case(case):
    with tempfile.TemporaryDirectory(prefix="sg-hook-version-") as directory:
        target = Path(directory) / "venv"
        venv.EnvBuilder(with_pip=False).create(target)
        site = Path(setup._interpreter_purelib(str(target / "bin" / "python")))
        package = site / "spendguard"
        package.mkdir()
        (package / "__init__.py").write_text("")
        metadata = site / ("llm_spendguard-" + INSTALLED_VERSION + ".dist-info")
        metadata.mkdir()
        (metadata / "METADATA").write_text(f"Metadata-Version: 2.1\nName: llm-spendguard\nVersion: {INSTALLED_VERSION}\n")
        output = io.StringIO()
        with patch.object(manifest, "inspect_current_interpreter_install_kind", return_value={"install_kind": manifest.MANIFEST_EDITABLE_KIND}), \
             patch.object(setup, "refresh_consumer_editable_package") as refresh, \
             patch.object(setup, "_startup_gate_active", return_value=True), \
             patch.object(setup, "_sdk_gate_states", return_value={name: "absent" for name in setup._GATED_SDKS}), \
             patch.object(setup, "_run_user_site_locked_probe", return_value=SimpleNamespace(stdout="", stderr="")), \
             contextlib.redirect_stdout(output):
            if case == "pin":
                pin = target / setup.VENV_VERSION_PIN_MARKER
                pin.write_text(OTHER_VERSION)
                assert setup.install_hook(str(target)) != 0
                assert INSTALLED_VERSION in output.getvalue() and OTHER_VERSION in output.getvalue()
                assert not (site / "sitecustomize.py").exists()
            elif case == "kept":
                assert setup.install_hook(str(target), prefer_installed=True) == 0
                assert INSTALLED_VERSION in output.getvalue()
            else:
                assert setup.install_hook(str(target), prefer_installed=True, install_pkg=False, expected_version=OTHER_VERSION) != 0
                assert INSTALLED_VERSION in output.getvalue() and OTHER_VERSION in output.getvalue()
            refresh.assert_not_called()


def test_hook_pinned_mismatch():
    exercise_hook_version_case("pin")


def test_hook_kept_version_report():
    exercise_hook_version_case("kept")


def test_hook_requested_version_conflict():
    exercise_hook_version_case("requested")


if __name__ == "__main__":
    import traceback
    failures = []
    for regression in (test_hook_pinned_mismatch, test_hook_kept_version_report, test_hook_requested_version_conflict):
        try:
            regression()
            print(f"[OK] {regression.__name__}")
        except Exception:
            traceback.print_exc()
            failures.append(regression.__name__)
    if failures:
        raise SystemExit("[FAIL] " + ", ".join(failures))
