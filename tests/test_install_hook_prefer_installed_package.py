"""An installed consumer package survives prefer-installed hook setup."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-prefer-installed-package-")
import contextlib
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import venv

from spendguard import setup
from spendguard.platform import manifest

PREFERRED_FIXTURE_VERSION = "1.2.3"
PREFERRED_FIXTURE_MISSING_EXIT = 3
PREFERRED_FIXTURE_PACKAGE = "spendguard"
PREFERRED_FIXTURE_DIST = "llm_spendguard-" + PREFERRED_FIXTURE_VERSION + ".dist-info"


def test_prefer_installed_preserves_wheel_and_reports_missing_fallback():
    with tempfile.TemporaryDirectory(prefix="sg-preferred-package-") as temporary_directory:
        root = Path(temporary_directory)
        target = root / "venv"
        venv.EnvBuilder(with_pip=False).create(target)
        interpreter = target / "bin" / "python"
        purelib = Path(setup._interpreter_purelib(str(interpreter)))
        package = purelib / PREFERRED_FIXTURE_PACKAGE
        package.mkdir()
        marker = package / "__init__.py"
        marker.write_text("# installed wheel fixture\n")
        metadata = purelib / PREFERRED_FIXTURE_DIST
        metadata.mkdir()
        (metadata / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: llm-spendguard\nVersion: {PREFERRED_FIXTURE_VERSION}\n")
        output = io.StringIO()
        with patch.object(manifest, "inspect_current_interpreter_install_kind", return_value={"install_kind": manifest.MANIFEST_EDITABLE_KIND}), \
             patch.object(setup, "refresh_consumer_editable_package") as refresh, \
             patch.object(setup, "_startup_gate_active", return_value=True), \
             patch.object(setup, "_sdk_gate_states", return_value={name: "absent" for name in setup._GATED_SDKS}), \
             patch.object(setup, "_run_user_site_locked_probe", return_value=SimpleNamespace(stdout="", stderr="")), \
             contextlib.redirect_stdout(output):
            assert setup.install_hook(venv=os.fspath(target), prefer_installed=True) == 0
            refresh.assert_not_called()
            assert marker.read_text() == "# installed wheel fixture\n"
            marker.write_text("raise RuntimeError('broken package fixture')\n")
            assert setup.install_hook(venv=os.fspath(target), prefer_installed=True) == 1
            refresh.assert_not_called()
            assert "could not be imported" in output.getvalue()
            marker.write_text(f"raise SystemExit({PREFERRED_FIXTURE_MISSING_EXIT})\n")
            assert setup.install_hook(venv=os.fspath(target), prefer_installed=True) == 1
            refresh.assert_not_called()
            marker.write_text(f"import os; os._exit({PREFERRED_FIXTURE_MISSING_EXIT})\n")
            assert setup.install_hook(venv=os.fspath(target), prefer_installed=True) == 1
            refresh.assert_not_called()
            marker.unlink()
            package.rmdir()
            assert setup.install_hook(venv=os.fspath(target), prefer_installed=True) == 0
            refresh.assert_called_once()
            assert "fall" in output.getvalue().lower()


if __name__ == "__main__":
    test_prefer_installed_preserves_wheel_and_reports_missing_fallback()
    print("[OK] prefer-installed preserves an importable package and reports fallback")
