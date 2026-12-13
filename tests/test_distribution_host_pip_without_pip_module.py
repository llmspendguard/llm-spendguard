"""Host pip resolution works with a real pip-less interpreter."""
import subprocess
import ensurepip
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

from spendguard.platform import distribution

HOST_PIP_TEST_REQUIREMENT = "platformdirs"
HOST_PIP_TEST_TIMEOUT = 120
HOST_PIP_TEST_VERSION = "1.0"
HOST_PIP_TEST_NEWER_VERSION = "23.0.1+local"
HOST_PIP_TEST_MINIMUM_VERSION = "23.0.1"
HOST_PIP_TEST_OLDER_VERSION = "23.0"
HOST_PIP_TEST_VERSION_SOURCE = "pip/_vendor/packaging/version.py"
HOST_PIP_TEST_FUTURE_IMPORT = b"from __future__ import annotations\n"
HOST_PIP_TEST_ABSOLUTE_IMPORT = b"from pip._vendor.packaging import _structures\n"


def test_distribution_pipless_host_resolver():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        host = root / "host"
        consumer = root / "consumer"
        empty = root / "empty"
        empty.mkdir()
        for env in (host, consumer):
            subprocess.run([sys._base_executable, "-m", "venv", "--without-pip", str(env)], check=True)
        host_python = host / "bin" / "python"
        consumer_python = consumer / "bin" / "python"
        with patch.object(distribution.sys, "executable", str(host_python)):
            prefix, error = distribution.distribution_host_pip_capability()
            assert error is None and prefix[1].endswith(".whl/pip"), (prefix, error)
            subprocess.run([*prefix, "--version"], check=True, capture_output=True)
            outcome = distribution.distribution_preflight_consumer(
                consumer_python, {"install_timeout_s": HOST_PIP_TEST_TIMEOUT},
                [(HOST_PIP_TEST_REQUIREMENT, HOST_PIP_TEST_REQUIREMENT)],
                ["--no-index", "--find-links", str(empty)], host_pip_prefix=prefix)
            assert HOST_PIP_TEST_REQUIREMENT in outcome["unprovidable_requirements"], outcome
            assert outcome["pip"]["command"][:len(prefix)] == prefix
            site = next(consumer.glob("lib/python*/site-packages"))
            metadata = site / f"{HOST_PIP_TEST_REQUIREMENT}-{HOST_PIP_TEST_VERSION}.dist-info"
            metadata.mkdir()
            (metadata / "METADATA").write_text(
                f"Metadata-Version: 2.1\nName: {HOST_PIP_TEST_REQUIREMENT}\nVersion: {HOST_PIP_TEST_VERSION}\n")
            available = distribution.distribution_preflight_consumer(
                consumer_python, {"install_timeout_s": HOST_PIP_TEST_TIMEOUT},
                [(HOST_PIP_TEST_REQUIREMENT, HOST_PIP_TEST_REQUIREMENT)],
                ["--no-index", "--find-links", str(empty)], host_pip_prefix=prefix)
            assert available["pip"]["returncode"] == 0, available
            with patch.object(ensurepip, "_WHEEL_PKG_DIR", str(empty), create=True):
                missing, reason = distribution.distribution_host_pip_capability()
            assert missing is None and "module:" in reason and "bundled wheel:" in reason, reason
        prefix, error = distribution.distribution_host_pip_capability()
        assert error is None, (prefix, error)
        assert prefix == [sys.executable, "-m", "pip"] or prefix[1].endswith(".whl/pip"), prefix


def test_distribution_bundled_packaging_without_host_packages():
    import os
    import textwrap
    with tempfile.TemporaryDirectory() as directory:
        from spendguard.platform import setup as helper
        _, wheels = helper.distribution_bundled_pip_wheels()
        assert len(wheels) == 1
        synthetic_wheel = Path(directory) / wheels[0].name
        with zipfile.ZipFile(wheels[0]) as source, zipfile.ZipFile(synthetic_wheel, "w") as target:
            for member in source.namelist():
                if member.startswith("pip/_vendor/packaging/") and not member.endswith("/"):
                    content = source.read(member)
                    if member == HOST_PIP_TEST_VERSION_SOURCE:
                        assert HOST_PIP_TEST_FUTURE_IMPORT in content
                        content = content.replace(HOST_PIP_TEST_FUTURE_IMPORT,
                                                  HOST_PIP_TEST_FUTURE_IMPORT + HOST_PIP_TEST_ABSOLUTE_IMPORT, 1)
                    target.writestr(member, content)
            target.writestr("pip/__init__.py", "")
            target.writestr("pip/_vendor/__init__.py", "")
        host = Path(directory) / "host"
        subprocess.run([sys._base_executable, "-m", "venv", "--without-pip", str(host)], check=True)
        site = next(host.glob("lib/python*/site-packages"))
        for entry in map(Path, sys.path):
            if entry.name != "site-packages" or not entry.is_dir():
                continue
            for package in entry.iterdir():
                if package.name.lower().startswith(("pip", "packaging", "spendguard", "sitecustomize", "usercustomize")) or package.suffix == ".pth":
                    continue
                target = site / package.name
                if not target.exists():
                    target.symlink_to(package)
        script = textwrap.dedent('''
            import importlib.util, sys
            from unittest.mock import patch
            for name in ("pip", "packaging"):
                assert importlib.util.find_spec(name) is None, name
            import tempfile, subprocess
            from pathlib import Path
            from spendguard.platform import setup as helper, distribution as subject
            versions = [[sys.argv[5], sys.argv[6]], [sys.argv[7], sys.argv[6]]]
            assert helper.distribution_packaging_evaluate("versions", versions) == [True, False]
            assert helper.distribution_packaging_evaluate("requirements", [sys.argv[3]]) == [[sys.argv[3], sys.argv[3]]]
            wheel = Path(sys.argv[4])
            with patch.object(helper, "distribution_bundled_pip_wheels", return_value=(wheel.parent, [wheel])):
                assert helper.distribution_packaging_evaluate("versions", versions) == [True, False]
                assert helper.distribution_packaging_evaluate("requirements", [sys.argv[3]]) == [[sys.argv[3], sys.argv[3]]]
            prefix, error = subject.distribution_host_pip_capability()
            assert error is None and prefix[1].endswith(".whl/pip"), (prefix, error)
            assert subject.distribution_editable_preflight_requirements(sys.argv[1])
            with tempfile.TemporaryDirectory() as scratch:
                consumer = Path(scratch) / "consumer"
                empty = Path(scratch) / "empty"
                empty.mkdir()
                subprocess.run([sys._base_executable, "-m", "venv", "--without-pip", str(consumer)], check=True)
                outcome = subject.distribution_preflight_consumer(
                    consumer / "bin" / "python", {"install_timeout_s": int(sys.argv[2])},
                    [(sys.argv[3], sys.argv[3])], ["--no-index", "--find-links", str(empty)],
                    host_pip_prefix=prefix)
                assert sys.argv[3] in outcome["unprovidable_requirements"], outcome
            for name in ("pip", "packaging"):
                assert importlib.util.find_spec(name) is None, name
                assert name not in sys.modules, name
        ''')
        env = dict(os.environ, PYTHONPATH=str(Path(distribution.__file__).parents[2]), PYTHONNOUSERSITE="1")
        subprocess.run([str(host / "bin" / "python"), "-c", script, str(Path(distribution.__file__).parents[3]),
                        str(HOST_PIP_TEST_TIMEOUT), HOST_PIP_TEST_REQUIREMENT, str(synthetic_wheel),
                        HOST_PIP_TEST_NEWER_VERSION, HOST_PIP_TEST_MINIMUM_VERSION, HOST_PIP_TEST_OLDER_VERSION],
                       env=env, check=True)


def test_distribution_host_pip_pep440_versions():
    from types import SimpleNamespace
    minimum = distribution.DISTRIBUTION_MINIMUM_HOST_PIP_BREAK_SYSTEM_VERSION
    def probe(version):
        return SimpleNamespace(returncode=0, stdout=f"pip {version} from test", stderr="")
    with patch.object(distribution.subprocess, "run", return_value=probe(minimum + "+local")):
        prefix, reason = distribution.distribution_host_pip_capability()
        assert prefix and reason is None
    with patch.object(distribution.subprocess, "run", return_value=probe(HOST_PIP_TEST_VERSION)):
        prefix, reason = distribution.distribution_host_pip_capability()
        assert prefix is None and "upgrade host pip" in reason
    with patch.object(distribution.setup, "distribution_bundled_pip_wheels", side_effect=ImportError("missing")):
        with patch.object(distribution.subprocess, "run", return_value=probe(minimum)):
            prefix, reason = distribution.distribution_host_pip_capability()
            assert prefix and reason is None
        with patch.object(distribution.subprocess, "run", return_value=probe(HOST_PIP_TEST_VERSION)):
            prefix, reason = distribution.distribution_host_pip_capability()
            assert prefix is None and "bundled wheel: ensurepip unavailable" in reason


if __name__ == "__main__":
    test_distribution_pipless_host_resolver()
    test_distribution_bundled_packaging_without_host_packages()
    test_distribution_host_pip_pep440_versions()
