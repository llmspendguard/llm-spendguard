
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-doctor-remediation-matches-install-type-")
from unittest import mock
from pathlib import Path
from tempfile import TemporaryDirectory

from spendguard.platform import fleet
from spendguard.platform._version import __version__
from spendguard import pricing
from spendguard import gate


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


def guard_duplicate_records_are_detected_by_consumer_probe():
    import contextlib
    import importlib.metadata
    import io
    import json
    import site
    class ProbeDistribution:
        metadata = {"Name": "llm-spendguard"}
        version = __version__
        def __init__(self, path):
            self._path = Path(path)
        def read_text(self, name):
            return '{"dir_info":{"editable":true}}' if name == "direct_url.json" else "owned"
    records = [ProbeDistribution("/probe-site/first.dist-info"), ProbeDistribution("/probe-site/second.dist-info")]
    output = io.StringIO()
    with (mock.patch.object(importlib.metadata, "distribution", return_value=records[0]),
          mock.patch.object(importlib.metadata, "distributions", return_value=records),
          mock.patch.object(site, "getsitepackages", return_value=["/probe-site"]),
          contextlib.redirect_stdout(output)):
        exec(fleet._CONSUMER_INSTALL_PROBE, {})
    assert len(json.loads(output.getvalue())["install_records"]) == len(records)
    duplicate = {"state": "editable_duplicate_records", "code_version": __version__,
                 "metadata_version": __version__, "catalog_verified": pricing.PRICING_VERIFIED}
    assert not fleet._consumer_install_is_verified_fresh(duplicate, __version__, pricing.PRICING_VERIFIED)


def guard_symlinked_sites_count_one_install_record():
    import contextlib
    import importlib.metadata
    import io
    import json
    import site
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        site_dir = root / "lib" / "python" / "site-packages"
        site_dir.mkdir(parents=True)
        (root / "lib64").symlink_to(root / "lib", target_is_directory=True)
        alias = root / "lib64" / "python" / "site-packages"
        record_dir = site_dir / f"llm_spendguard-{__version__}.dist-info"
        record_dir.mkdir()
        (record_dir / "METADATA").write_text(f"Name: llm-spendguard\nVersion: {__version__}\n")
        (record_dir / "RECORD").write_text("owned\n")
        output = io.StringIO()
        with (mock.patch.object(site, "getsitepackages", return_value=[str(site_dir), str(alias)]),
              mock.patch.object(importlib.metadata, "version", return_value=__version__),
              mock.patch.object(importlib.metadata, "distribution", return_value=importlib.metadata.PathDistribution(record_dir)),
              mock.patch.object(importlib.metadata, "distributions", side_effect=lambda **kwargs: [
                  importlib.metadata.PathDistribution(record_dir),
                  importlib.metadata.PathDistribution(alias / record_dir.name)]),
              contextlib.redirect_stdout(output)):
            assert gate._stale_editable_install()[0] is False
            exec(fleet._CONSUMER_INSTALL_PROBE, {})
        assert json.loads(output.getvalue())["install_records"] == [str(record_dir.resolve())]


if __name__ == "__main__":
    guard_wheel_remediation_matches_install_type()
    guard_installed_doctor_does_not_invent_checkout()
    guard_duplicate_records_are_detected_by_consumer_probe()
    guard_symlinked_sites_count_one_install_record()
    print("GREEN: current wheel is healthy; stale wheel receives wheel-valid remediation")
