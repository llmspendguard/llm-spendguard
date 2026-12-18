"""Installed metadata must come from this interpreter, not checkout egg-info."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-installed-record-drift-ignores-in-tree-egg-info-")
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch
import venv

SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"
FIXTURE_OLD_VERSION = "0.0.1"
DISTRIBUTION_NAME = "llm-spendguard"
FIXTURE_REFRESH_TIMEOUT = 30
FIXTURE_BACKUP_RETENTION = 2
CHILD_DRIFT_PROBE = """import json
from spendguard.manage.admission.gate import _stale_editable_install
print(json.dumps(_stale_editable_install()))
"""


class InstalledRecordFixture:
    def __init__(self, root, *, system_site_packages=False, base_interpreter=False):
        self.root = root
        venv.create(root / "venv", with_pip=False, system_site_packages=system_site_packages)
        self.python = root / "venv" / "bin" / "python"
        self.env = os.environ.copy()
        self.env.update(PYTHONUSERBASE=str(root / "user"), SPENDGUARD_HOME=str(root / "home"),
                        SPENDGUARD_NO_AUTOINSTALL="1")
        self.site = Path(subprocess.check_output(
            [str(self.python), "-c", "import site; print(site.getsitepackages()[0])"],
            env=self.env, text=True).strip())
        self.user_site = root / "user-site"
        self.user_site.mkdir()
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        self.env["PYTHONPATH"] = os.pathsep.join((str(self.checkout), str(SOURCE_ROOT)))
        # Restrict both probes to temporary sites, even when emulating a base interpreter.
        (self.checkout / "sitecustomize.py").write_text(
            "import site,sys\n"
            f"site.getsitepackages=lambda: [{str(self.site)!r}]\n"
            f"site.getusersitepackages=lambda: {str(self.user_site)!r}\n"
            f"sys.path.insert(0, {str(self.user_site)!r})\n"
            f"site.ENABLE_USER_SITE={system_site_packages or base_interpreter!r}\n"
            + ("sys.base_prefix=sys.prefix\n" if base_interpreter else ""))
        self.code = subprocess.check_output(
            [str(self.python), "-c", "from spendguard.platform._version import __version__; print(__version__)"],
            env=self.env, text=True).strip()
        (root / "pyproject.toml").write_text(f"[project]\nname = {DISTRIBUTION_NAME!r}\n")

    def write_fixture_installed_record(self, site, version):
        record = site / f"llm_spendguard-{version}.dist-info"
        record.mkdir()
        (record / "METADATA").write_text(f"Name: {DISTRIBUTION_NAME}\nVersion: {version}\n")
        (record / "RECORD").write_text("fixture,,\n")
        return record

    def read_fixture_installed_drift(self):
        return json.loads(subprocess.check_output([str(self.python), "-c", CHILD_DRIFT_PROBE],
                                                  env=self.env, text=True))

    def verify_fixture_installed_refresh(self):
        from spendguard.platform import distribution_user_site, platform_accessors, setup
        with patch.object(platform_accessors, "resolve_distribution_config_value", side_effect=lambda setting:
                          FIXTURE_BACKUP_RETENTION if setting == distribution_user_site.USER_SITE_BACKUP_RETENTION_SETTING
                          else str(self.root / "quarantine")):
            setup.verify_refreshed_editable_records(self.python, self.root, self.code,
                                                    FIXTURE_REFRESH_TIMEOUT, self.env)


def test_record_site_order_does_not_stat_unrelated_sys_path():
    from spendguard.platform import platform_accessors
    import site

    with tempfile.TemporaryDirectory() as temporary:
        unrelated = Path(temporary) / "unrelated"
        unrelated.mkdir()
        resolved_unrelated = Path(os.path.realpath(unrelated))
        calls = []
        original_stat = Path.stat

        def record_path_stat(path, *args, **kwargs):
            calls.append(path)
            return original_stat(path, *args, **kwargs)

        with patch.object(site, "getsitepackages", return_value=[]), \
             patch.object(site, "ENABLE_USER_SITE", False), \
             patch.object(sys, "path", [str(unrelated)]), \
             patch.object(Path, "stat", record_path_stat):
            assert platform_accessors._interpreter_record_site_order() == []
        assert resolved_unrelated not in calls, f"unrelated sys.path entry was statted: {resolved_unrelated}"


def test_installed_record_drift_pin():
    with tempfile.TemporaryDirectory() as temporary:
        fixture = InstalledRecordFixture(Path(temporary))
        fixture.write_fixture_installed_record(fixture.site, FIXTURE_OLD_VERSION)
        egg = fixture.checkout / "llm_spendguard.egg-info"
        egg.mkdir()
        (egg / "PKG-INFO").write_text(f"Name: {DISTRIBUTION_NAME}\nVersion: {fixture.code}\n")
        assert fixture.read_fixture_installed_drift() == [True, fixture.code, FIXTURE_OLD_VERSION]


def test_installed_record_current_ignores_checkout_egg():
    with tempfile.TemporaryDirectory() as temporary:
        fixture = InstalledRecordFixture(Path(temporary))
        fixture.write_fixture_installed_record(fixture.site, fixture.code)
        egg = fixture.checkout / "llm_spendguard.egg-info"
        egg.mkdir()
        (egg / "PKG-INFO").write_text(f"Name: {DISTRIBUTION_NAME}\nVersion: {FIXTURE_OLD_VERSION}\n")
        assert fixture.read_fixture_installed_drift() == [False, fixture.code, fixture.code]


def test_base_user_site_records_refresh_order():
    with tempfile.TemporaryDirectory() as temporary:
        fixture = InstalledRecordFixture(Path(temporary), base_interpreter=True)
        current = fixture.write_fixture_installed_record(fixture.site, fixture.code)
        user = fixture.write_fixture_installed_record(fixture.user_site, FIXTURE_OLD_VERSION)
        assert fixture.read_fixture_installed_drift() == [True, fixture.code, FIXTURE_OLD_VERSION]
        fixture.verify_fixture_installed_refresh()
        assert current.exists() and not user.exists()
        user = fixture.write_fixture_installed_record(fixture.user_site, fixture.code)
        fixture.verify_fixture_installed_refresh()
        assert user.exists() and not current.exists()


def test_disabled_user_site_record_is_ignored():
    with tempfile.TemporaryDirectory() as temporary:
        fixture = InstalledRecordFixture(Path(temporary), base_interpreter=True)
        with (fixture.checkout / "sitecustomize.py").open("a") as customizer:
            customizer.write("site.ENABLE_USER_SITE=False\n")
        fixture.write_fixture_installed_record(fixture.site, fixture.code)
        fixture.write_fixture_installed_record(fixture.user_site, FIXTURE_OLD_VERSION)
        assert fixture.read_fixture_installed_drift() == [False, fixture.code, fixture.code]


def test_venv_enabled_user_site_record_is_not_owned():
    with tempfile.TemporaryDirectory() as temporary:
        fixture = InstalledRecordFixture(Path(temporary), system_site_packages=True)
        fixture.write_fixture_installed_record(fixture.site, fixture.code)
        user = fixture.write_fixture_installed_record(fixture.user_site, FIXTURE_OLD_VERSION)
        pth = fixture.user_site / "fixture.pth"
        pth.write_bytes(b"fixture\n")
        (user / "RECORD").write_text(f"{pth.name},,\n")
        before = {path.relative_to(fixture.user_site): path.read_bytes()
                  for path in (user / "METADATA", user / "RECORD", pth)}
        assert fixture.read_fixture_installed_drift() == [False, fixture.code, fixture.code]
        fixture.verify_fixture_installed_refresh()
        assert {path: (fixture.user_site / path).read_bytes() for path in before} == before


def test_duplicate_site_records_are_reconciled():
    with tempfile.TemporaryDirectory() as temporary:
        fixture = InstalledRecordFixture(Path(temporary))
        fixture.write_fixture_installed_record(fixture.site, FIXTURE_OLD_VERSION)
        current = fixture.write_fixture_installed_record(fixture.site, fixture.code)
        assert fixture.read_fixture_installed_drift()[0] is True
        fixture.verify_fixture_installed_refresh()
        assert list(fixture.site.glob("llm_spendguard-*.dist-info")) == [current]


def test_installed_record_consumers_use_owned_version():
    with tempfile.TemporaryDirectory() as temporary:
        fixture = InstalledRecordFixture(Path(temporary))
        record = fixture.write_fixture_installed_record(fixture.site, FIXTURE_OLD_VERSION)
        current_metadata = f"Name: {DISTRIBUTION_NAME}\nVersion: {fixture.code}\n"
        probe = f"""
from unittest.mock import patch
from spendguard.platform import fleet, setup, platform_accessors
from spendguard.interface import cli, mcp_server
assert fleet.register_enforcing_interpreter(), fleet._registration_failure
with fleet._fleet_db() as db:
    version = db.execute('SELECT metadata_version FROM registered_interpreters').fetchone()[0]
assert version == {FIXTURE_OLD_VERSION!r}, version
with patch.object(platform_accessors, 'resolve_release_status', return_value={{}}):
    status = mcp_server.capability_version_operation({{}})
assert status['metadata_version'] == {FIXTURE_OLD_VERSION!r}, status
called = []
def refresh_fixture(*args, **kwargs):
    called.append(True)
    open({str(record / 'METADATA')!r}, 'w').write({current_metadata!r})
with patch.object(setup, 'refresh_consumer_editable_package', side_effect=refresh_fixture):
    assert cli._deploy_align_active_editable_install({str(fixture.root)!r})[0]
assert called
"""
        subprocess.run([str(fixture.python), "-c", probe], env=fixture.env,
                       text=True, check=True, capture_output=True)
        assert fixture.read_fixture_installed_drift() == [False, fixture.code, fixture.code]


def test_no_installed_record():
    with tempfile.TemporaryDirectory() as temporary:
        fixture = InstalledRecordFixture(Path(temporary))
        assert fixture.read_fixture_installed_drift() == [False, fixture.code, None]


if __name__ == "__main__":
    test_record_site_order_does_not_stat_unrelated_sys_path()
    test_installed_record_drift_pin()
    test_installed_record_current_ignores_checkout_egg()
    test_base_user_site_records_refresh_order()
    test_disabled_user_site_record_is_ignored()
    test_venv_enabled_user_site_record_is_not_owned()
    test_duplicate_site_records_are_reconciled()
    test_installed_record_consumers_use_owned_version()
    test_no_installed_record()
