"""Commit provenance prevents same-version wheel reuse and false convergence."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-wheel-commit-")
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import base64
import hashlib
import subprocess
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
REAL_PIP_COMMIT_WHEEL_POLICY = {"install_timeout_s": distribution.DISTRIBUTION_INSTALL_TIMEOUT_S}
COMMIT_DEPENDENCY_WHEEL = "fixture_dependency-1.0-py3-none-any.whl"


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
            output_directory = Path(command[command.index("--wheel-dir") + 1])
            make_commit_fixture_wheel(output_directory / COMMIT_WHEEL_FILENAME, "new")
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
            output_directory = Path(command[command.index("--wheel-dir") + 1])
            make_commit_fixture_wheel(output_directory / filename, target["sha"])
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
        fresh_target = dict(target)
        assert distribution.ensure_distribution_wheel(fresh_target, tmp_path, COMMIT_WHEEL_POLICY) == rollback_wheel
        assert len(builds) == 4



def test_commit_scoped_wheels_are_reused_and_rollback_rebuilt(tmp_path):
    cache = tmp_path / distribution.DISTRIBUTION_WHEELS_DIRECTORY
    cache.mkdir()
    legacy = cache / COMMIT_WHEEL_FILENAME
    make_commit_fixture_wheel(legacy, "unattributed")
    target = {"version": COMMIT_WHEEL_VERSION, "green_version": COMMIT_WHEEL_VERSION,
              "sha": COMMIT_WHEEL_NEW_SHA}
    builds = []

    def build_target_commit(command, **kwargs):
        if command[0] != "git":
            builds.append(target["sha"])
            output_directory = Path(command[command.index("--wheel-dir") + 1])
            make_commit_fixture_wheel(output_directory / COMMIT_WHEEL_FILENAME, target["sha"])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch.object(distribution.config, "HOME", tmp_path), \
         patch.object(distribution, "ensure_distribution_build_pip"), \
         patch.object(distribution, "ensure_distribution_build_backend"), \
         patch.object(distribution.shutil, "unpack_archive"), \
         patch.object(distribution.subprocess, "run", side_effect=build_target_commit):
        first = distribution.ensure_distribution_wheel(target, tmp_path, COMMIT_WHEEL_POLICY)
        assert first.parent.name == COMMIT_WHEEL_NEW_SHA
        assert distribution.ensure_distribution_wheel(target, tmp_path, COMMIT_WHEEL_POLICY) == first
        target.update(sha=COMMIT_WHEEL_OLD_SHA, green_version=COMMIT_WHEEL_ROLLBACK_VERSION)
        rollback = distribution.ensure_distribution_wheel(target, tmp_path, COMMIT_WHEEL_POLICY)
        assert rollback.parent.name == COMMIT_WHEEL_OLD_SHA and rollback != first
        target.update(sha=COMMIT_WHEEL_NEW_SHA, green_version=COMMIT_WHEEL_VERSION)
        assert distribution.ensure_distribution_wheel(target, tmp_path, COMMIT_WHEEL_POLICY) == first
        assert builds == [COMMIT_WHEEL_NEW_SHA, COMMIT_WHEEL_OLD_SHA]
        assert legacy.exists()


def test_target_wheel_proof_reads_bytes_once_per_run(tmp_path):
    target = distribution.DistributionRunWheelTarget(
        {"version": COMMIT_WHEEL_VERSION, "green_version": COMMIT_WHEEL_VERSION,
         "sha": COMMIT_WHEEL_NEW_SHA})
    wheel_dir = tmp_path / distribution.DISTRIBUTION_WHEELS_DIRECTORY / target["sha"]
    wheel_dir.mkdir(parents=True)
    wheel = wheel_dir / COMMIT_WHEEL_FILENAME
    record = make_commit_fixture_wheel(wheel, "target")
    import hashlib
    import json
    wheel.with_name(wheel.name + distribution.DISTRIBUTION_WHEEL_PROVENANCE_SUFFIX).write_text(
        json.dumps({"sha": target["sha"], "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}))
    original_read = Path.read_bytes
    reads = []

    def count_wheel_reads(path):
        if path == wheel:
            reads.append(path)
        return original_read(path)

    with patch.object(distribution.config, "HOME", tmp_path), patch.object(Path, "read_bytes", count_wheel_reads), \
         patch.object(distribution, "cached_distribution_wheels", return_value=[wheel]):
        assert distribution.compare_distribution_wheel_record({"installed_record": record}, target)[0]
        assert distribution.compare_distribution_wheel_record({"installed_record": record}, target)[0]
    assert len(reads) == 1
    assert json.loads(json.dumps(target))["sha"] == COMMIT_WHEEL_NEW_SHA


def test_real_pip_installs_target_among_same_version_commits(tmp_path):
    cache = tmp_path / distribution.DISTRIBUTION_WHEELS_DIRECTORY
    site = tmp_path / "pip-target"
    record_name = f"llm_spendguard-{COMMIT_WHEEL_VERSION}.dist-info/RECORD"
    metadata_dir = record_name.rsplit("/", 1)[0]
    for commit in (COMMIT_WHEEL_OLD_SHA, COMMIT_WHEEL_NEW_SHA):
        directory = cache / commit
        directory.mkdir(parents=True)
        files = {"spendguard_commit_identity.py": f"IDENTITY = {commit!r}\n".encode(),
                 f"{metadata_dir}/METADATA": f"Metadata-Version: 2.1\nName: llm-spendguard\nVersion: {COMMIT_WHEEL_VERSION}\n".encode(),
                 f"{metadata_dir}/WHEEL": b"Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        for name, content in files.items():
            digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
            writer.writerow([name, f"sha256={digest}", str(len(content))])
        writer.writerow([record_name, "", ""])
        with zipfile.ZipFile(directory / COMMIT_WHEEL_FILENAME, "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content)
            archive.writestr(record_name, stream.getvalue())
    target = {"version": COMMIT_WHEEL_VERSION, "sha": COMMIT_WHEEL_NEW_SHA}
    def install_fixture_with_real_pip(python, wheel_cache, version, timeout):
        command = distribution.setup.consumer_wheel_install_command(python, wheel_cache, version)
        prefix, error = distribution.distribution_host_pip_capability()
        assert error is None, error
        command[:3] = prefix
        command[-1:-1] = ["--target", str(site), "--force-reinstall", "--no-deps"]
        subprocess.run(command, check=True, capture_output=True, text=True, timeout=timeout)
    with patch.object(distribution.config, "HOME", tmp_path), \
         patch.object(distribution, "probe_distribution_interpreter", return_value={}), \
         patch.object(distribution.setup, "refresh_consumer_wheel_package", side_effect=install_fixture_with_real_pip), \
         patch.object(distribution.setup, "install_hook", return_value=0):
        action, code = distribution.install_distribution_wheel_after_live_probe(
            sys.executable, {}, {}, REAL_PIP_COMMIT_WHEEL_POLICY, target,
            cache / target["sha"] / COMMIT_WHEEL_FILENAME)
    assert action == "wheel-installed" and code == 0
    assert (site / "spendguard_commit_identity.py").read_text().strip() == f"IDENTITY = {COMMIT_WHEEL_NEW_SHA!r}"


def test_distribution_scopes_offline_dependency_wheels(tmp_path):
    cache = tmp_path / distribution.DISTRIBUTION_WHEELS_DIRECTORY
    cache.mkdir()
    dependency = cache / COMMIT_DEPENDENCY_WHEEL
    dependency.write_bytes(b"dependency fixture")
    legacy = cache / COMMIT_WHEEL_FILENAME
    make_commit_fixture_wheel(legacy, "unattributed")
    target = {"version": COMMIT_WHEEL_VERSION, "green_version": COMMIT_WHEEL_VERSION,
              "sha": COMMIT_WHEEL_NEW_SHA}

    def build_with_dependency(command, **kwargs):
        if command[0] != "git":
            output = Path(command[command.index("--wheel-dir") + 1])
            make_commit_fixture_wheel(output / COMMIT_WHEEL_FILENAME, "target")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch.object(distribution.config, "HOME", tmp_path), \
         patch.object(distribution, "ensure_distribution_build_pip"), \
         patch.object(distribution, "ensure_distribution_build_backend"), \
         patch.object(distribution.shutil, "unpack_archive"), \
         patch.object(distribution.subprocess, "run", side_effect=build_with_dependency):
        wheel = distribution.ensure_distribution_wheel(target, tmp_path, COMMIT_WHEEL_POLICY)
    assert (wheel.parent / COMMIT_DEPENDENCY_WHEEL).read_bytes() == dependency.read_bytes()
    assert (wheel.parent / COMMIT_WHEEL_FILENAME).read_bytes() != legacy.read_bytes()


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        test_distribution_same_version_wheel_requires_commit_provenance(Path(directory))
    with TemporaryDirectory() as directory:
        test_distribution_rebuilds_known_same_version_commit(Path(directory))
    with TemporaryDirectory() as directory:
        test_commit_scoped_wheels_are_reused_and_rollback_rebuilt(Path(directory))
    with TemporaryDirectory() as directory:
        test_target_wheel_proof_reads_bytes_once_per_run(Path(directory))
    with TemporaryDirectory() as directory:
        test_real_pip_installs_target_among_same_version_commits(Path(directory))
    with TemporaryDirectory() as directory:
        test_distribution_scopes_offline_dependency_wheels(Path(directory))
    print("PASS distribution wheel commit cache")
