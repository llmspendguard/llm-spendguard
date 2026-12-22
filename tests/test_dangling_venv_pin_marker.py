"""A broken pin marker must not allow an automatic venv upgrade."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-dangling-venv-pin-")

import tempfile
import venv
from pathlib import Path

from spendguard.platform import setup


def test_dangling_venv_pin_marker_is_rejected():
    with tempfile.TemporaryDirectory() as scratch:
        target = Path(scratch) / "venv"
        venv.EnvBuilder(with_pip=False).create(target)
        marker = target / setup.VENV_VERSION_PIN_MARKER
        marker.symlink_to(target / "missing-pin-target")
        try:
            setup.read_venv_version_pin(target)
        except ValueError as error:
            assert str(marker) in str(error)
        else:
            raise AssertionError("dangling pin marker was treated as absent")


if __name__ == "__main__":
    test_dangling_venv_pin_marker_is_rejected()
