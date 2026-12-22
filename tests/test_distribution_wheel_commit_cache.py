"""Commit provenance prevents same-version wheel reuse and false convergence."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-wheel-commit-")
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import csv
import io
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
for module_name in list(sys.modules):
    if module_name == "spendguard" or module_name.startswith("spendguard."):
        del sys.modules[module_name]
from spendguard import distribution

COMMIT_WHEEL_VERSION = "8.7.6"
COMMIT_WHEEL_OLD_SHA = "old-commit"
COMMIT_WHEEL_ROLLBACK_VERSION = "7.6.5"
COMMIT_WHEEL_NEW_SHA = "new-commit"
COMMIT_WHEEL_FILENAME = f"llm_spendguard-{COMMIT_WHEEL_VERSION}-py3-none-any.whl"
COMMIT_WHEEL_POLICY = {"install_timeout_s": 3.0}


def make_commit_fixture_wheel(path, digest):
    record_name = f"llm_spendguard-{COMMIT_WHEEL_VERSION}.dist-info/RECORD"
    stream = io.StringIO(newline="")
    csv.writer(stream).writerows([["spendguard/__init__.py", digest, "1"], [record_name, "", ""]])
    with zipfile.ZipFile(path, "w") as wheel:
        wheel.writestr(record_name, stream.getvalue())
    return stream.getvalue()


def test_distribution_same_version_wheel_requires_commit_provenance(tmp_path):
    cache = tmp_path / distribution.DISTRIBUTION_WHEELS_DIRECTORY
    cache.mkdir()
    wheel = cache / COMMIT_WHEEL_FILENAME
    old_record = make_commit_fixture_wheel(wheel, "old")
    target = {"version": COMMIT_WHEEL_VERSION, "green_version": COMMIT_WHEEL_VERSION,
              "sha": COMMIT_WHEEL_NEW_SHA}
    builds = []

    def commit_fixture_build(command, **kwargs):
        if command[0] != "git":
            builds.append(command)
            make_commit_fixture_wheel(wheel, "new")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch.object(distribution.config, "HOME", tmp_path), \
         patch.object(distribution, "ensure_distribution_build_pip"), \
         patch.object(distribution, "ensure_distribution_build_backend"), \
         patch.object(distribution.shutil, "unpack_archive"), \
         patch.object(distribution.subprocess, "run", side_effect=commit_fixture_build):
        selected = distribution.ensure_distribution_wheel(target, tmp_path, COMMIT_WHEEL_POLICY)
        assert builds, "unattributed cached wheel was silently reused"
        assert distribution.ensure_distribution_wheel(target, tmp_path, COMMIT_WHEEL_POLICY) == selected
        assert len(builds) == 1
        assert not distribution.compare_distribution_wheel_record({"installed_record": old_record}, target)[0]
        later_target = {**target, "sha": COMMIT_WHEEL_OLD_SHA}
        distribution.ensure_distribution_wheel(later_target, tmp_path, COMMIT_WHEEL_POLICY)
        assert len(builds) >= 2, "same-version wheel from another commit was reused"
        assert not distribution.compare_distribution_wheel_record({"installed_record": old_record}, later_target)[0]
        probe = {"confirmed": True, "version": COMMIT_WHEEL_VERSION,
                 "metadata_version": COMMIT_WHEEL_VERSION, "installed_record": old_record}
        install = {"install_kind": "wheel", "wheel_version": COMMIT_WHEEL_VERSION}
        assert not distribution.distribution_install_attestation(install, probe, later_target)[0]


def test_distribution_rebuilds_known_same_version_commit(tmp_path):
    cache = tmp_path / distribution.DISTRIBUTION_WHEELS_DIRECTORY
    target = {"version": COMMIT_WHEEL_VERSION, "green_version": COMMIT_WHEEL_VERSION,
              "sha": COMMIT_WHEEL_OLD_SHA}
    builds = []

    def commit_switch_fixture_build(command, **kwargs):
        if command[0] != "git":
            builds.append(target["sha"])
            filename = f"llm_spendguard-{target['version']}-py3-none-any.whl"
            make_commit_fixture_wheel(cache / filename, target["sha"])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch.object(distribution.config, "HOME", tmp_path), \
         patch.object(distribution, "ensure_distribution_build_pip"), \
         patch.object(distribution, "ensure_distribution_build_backend"), \
         patch.object(distribution.shutil, "unpack_archive"), \
         patch.object(distribution.subprocess, "run", side_effect=commit_switch_fixture_build):
        selected = distribution.ensure_distribution_wheel(target, tmp_path, COMMIT_WHEEL_POLICY)
        with zipfile.ZipFile(selected) as built:
            old_record = built.read(built.namelist()[0]).decode()
        target["sha"] = COMMIT_WHEEL_NEW_SHA
        distribution.ensure_distribution_wheel(target, tmp_path, COMMIT_WHEEL_POLICY)
        assert builds == [COMMIT_WHEEL_OLD_SHA, COMMIT_WHEEL_NEW_SHA]
        assert not distribution.compare_distribution_wheel_record({"installed_record": old_record}, target)[0]
        target.update(version=COMMIT_WHEEL_ROLLBACK_VERSION, green_version=COMMIT_WHEEL_ROLLBACK_VERSION)
        rollback_wheel = distribution.ensure_distribution_wheel(target, tmp_path, COMMIT_WHEEL_POLICY)
        target["green_version"] = COMMIT_WHEEL_VERSION
        assert distribution.ensure_distribution_wheel(target, tmp_path, COMMIT_WHEEL_POLICY) == rollback_wheel
        assert len(builds) == 3
        rollback_wheel.with_name(rollback_wheel.name + distribution.DISTRIBUTION_WHEEL_PROVENANCE_SUFFIX).unlink()
        try:
            distribution.ensure_distribution_wheel(target, tmp_path, COMMIT_WHEEL_POLICY)
        except FileNotFoundError as exc:
            assert "provenance" in str(exc)
        else:
            raise AssertionError("unattributed rollback wheel was silently trusted")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        test_distribution_same_version_wheel_requires_commit_provenance(Path(directory))
    with TemporaryDirectory() as directory:
        test_distribution_rebuilds_known_same_version_commit(Path(directory))
    print("PASS distribution wheel commit cache")
