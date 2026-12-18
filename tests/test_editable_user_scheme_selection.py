"""Editable installs and record verification agree on an unwritable system site."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-editable-user-scheme-")
import contextlib
import io
import json
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path
from unittest import mock

from spendguard.platform import distribution_user_site, setup

SCHEME_FIXTURE_PROJECT = "fixture-project"
SCHEME_FIXTURE_VERSION = "1.2.3"


def run_editable_scheme_fixture():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        system_site = root / "system"
        user_site = root / "user"
        system_site.mkdir()
        user_site.mkdir()
        (root / "pyproject.toml").write_text(f'[project]\nname = "{SCHEME_FIXTURE_PROJECT}"\n')
        record = user_site / f"fixture_project-{SCHEME_FIXTURE_VERSION}.dist-info"
        record.mkdir()
        (record / "METADATA").write_text(f"Name: {SCHEME_FIXTURE_PROJECT}\nVersion: {SCHEME_FIXTURE_VERSION}\n")
        (record / "RECORD").write_text(f"{record.name}/METADATA,,\n{record.name}/RECORD,,\n")
        paths = {"purelib": str(system_site), "platlib": str(system_site)}
        user_paths = {"purelib": str(user_site), "platlib": str(user_site)}
        def run_fixture_scheme_probe(command, **kwargs):
            output = io.StringIO()
            with mock.patch.object(sysconfig, "get_paths", return_value=paths), \
                 mock.patch.object(setup.os, "access", return_value=False), \
                 mock.patch.object(sys, "prefix", sys.base_prefix), contextlib.redirect_stdout(output):
                exec(command[2], {})
            assert json.loads(output.getvalue()) is True
            return subprocess.CompletedProcess(command, 0, output.getvalue(), "")
        with mock.patch.object(setup, "_declared_setuptools_build_requirement"), \
             mock.patch.object(setup, "_consumer_has_satisfying_setuptools", return_value=True), \
             mock.patch.object(subprocess, "run", side_effect=run_fixture_scheme_probe):
            command = setup._consumer_editable_install_command(sys.executable, root, None, {})
        assert "--user" in command
        def run_fixture_site_probe(command, **kwargs):
            probe_output = io.StringIO()
            with mock.patch.object(sys, "argv", command[2:]), \
                 mock.patch.object(sysconfig, "get_preferred_scheme", return_value="fixture-user"), \
                 mock.patch.object(sysconfig, "get_paths", side_effect=lambda scheme=None: user_paths if scheme else paths), \
                 contextlib.redirect_stdout(probe_output):
                exec(command[2], {})
            return subprocess.CompletedProcess(command, 0, probe_output.getvalue(), "")
        with mock.patch.object(setup._platform_accessors, "resolve_distribution_config_value", return_value=str(root / "quarantine")), \
             mock.patch.object(distribution_user_site, "lock_distribution_user_site_processes", wraps=distribution_user_site.lock_distribution_user_site_processes) as lock:
            setup.verify_refreshed_editable_records(sys.executable, root, SCHEME_FIXTURE_VERSION, None, {},
                                                   execute=run_fixture_site_probe, user_scheme=True)
        assert [call.args[0] for call in lock.call_args_list] == [user_site.resolve()]
        assert record.exists()


if __name__ == "__main__":
    run_editable_scheme_fixture()
    print("editable user scheme fixture passed")
