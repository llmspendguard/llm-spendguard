
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-doctor-remediation-matches-install-type-")
from unittest import mock
from pathlib import Path
from tempfile import TemporaryDirectory

from spendguard.platform import fleet
from spendguard.platform._version import __version__
from spendguard import pricing


def guard_wheel_remediation_matches_install_type():
    current = {"state": "noneditable_pinned", "code_version": __version__,
               "metadata_version": __version__, "catalog_verified": pricing.PRICING_VERIFIED}
    stale = {**current, "metadata_version": None}
    database = mock.MagicMock()
    database.execute.return_value.fetchall.return_value = [("consumer", "consumer-python")]
    database.__enter__.return_value = database
    with (mock.patch.object(fleet, "_fleet_db", return_value=database),
          mock.patch.object(fleet, "_consumer_install_state", return_value=current)):
        assert fleet.consumer_install_drift() == []
    with (mock.patch.object(fleet, "_fleet_db", return_value=database),
          mock.patch.object(fleet, "_consumer_install_state", return_value=stale)):
        drift = fleet.consumer_install_drift()
    assert len(drift) == 1
    assert " install -e " not in drift[0]["remediation"]
    assert " --upgrade " in drift[0]["remediation"]


def guard_installed_doctor_does_not_invent_checkout():
    stale = {"state": "editable_stale", "metadata_version": None}
    database = mock.MagicMock()
    database.execute.return_value.fetchall.return_value = [("other-base", "other-python")]
    with TemporaryDirectory() as temporary:
        installed_module = Path(temporary) / "lib" / "site-packages" / "spendguard" / "fleet.py"
        with (mock.patch.object(fleet, "__file__", str(installed_module)),
              mock.patch.object(fleet, "_fleet_db", return_value=database),
              mock.patch.object(fleet, "_consumer_install_state", return_value=stale)):
            remediation = fleet.consumer_install_drift()[0]["remediation"]
    assert " install -e " not in remediation
    assert " --upgrade " in remediation


if __name__ == "__main__":
    guard_wheel_remediation_matches_install_type()
    guard_installed_doctor_does_not_invent_checkout()
    print("GREEN: current wheel is healthy; stale wheel receives wheel-valid remediation")
