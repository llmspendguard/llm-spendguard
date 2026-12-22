"""A consumer's own valid pin takes precedence over the release."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-expected-version-")
from pathlib import Path
import tempfile
from spendguard import setup

PIN_VERSION = "1.2.3"
RELEASE_VERSION = "2.3.4"
INVALID_VERSION = "invalid version"


def test_expected_venv_version_pin_release_and_invalid():
    with tempfile.TemporaryDirectory(prefix="sg-expected-version-") as directory:
        root = Path(directory)
        marker = root / setup.VENV_VERSION_PIN_MARKER
        assert setup.expected_venv_version(root, RELEASE_VERSION) == RELEASE_VERSION
        marker.write_text(PIN_VERSION)
        assert setup.expected_venv_version(root, RELEASE_VERSION) == PIN_VERSION
        marker.write_text(INVALID_VERSION)
        try:
            setup.expected_venv_version(root, RELEASE_VERSION)
        except ValueError as exc:
            assert str(marker) in str(exc)
        else:
            raise AssertionError("invalid pin was accepted")


if __name__ == "__main__":
    test_expected_venv_version_pin_release_and_invalid()
    print("[OK] expected venv version")
