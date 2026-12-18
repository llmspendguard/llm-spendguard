"""Only the configured checkout venv receives editable development treatment."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-configured-dev-venv-")
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.platform import distribution


def test_configured_dev_venv_selection():
    with TemporaryDirectory() as directory:
        checkout = Path(directory) / "checkout"
        (checkout / ".git").mkdir(parents=True)
        install = {"install_kind": "editable", "editable_origin": str(checkout)}
        target = {"checkout": str(checkout)}
        with patch.object(distribution, "distribution_config_value", return_value="custom-dev"):
            assert distribution.distribution_dev_venv_status(install, target, checkout / "custom-dev") == (True, None)
            assert distribution.distribution_dev_venv_status(install, target, checkout / "other") == (False, None)


if __name__ == "__main__":
    test_configured_dev_venv_selection()
