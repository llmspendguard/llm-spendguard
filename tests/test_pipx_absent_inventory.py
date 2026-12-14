"""Offline guards for absent pipx inventory and manifest propagation."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-pipx-absent-inventory-")
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard import fleet
from spendguard.platform import manifest


def test_pipx_absent_inventory_cases():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        home = root / "pipx-home"
        path = root / "path"
        path.mkdir()
        environment = {"PATH": str(path), "PIPX_HOME": str(home), fleet.FLEET_TEST_ISOLATION_ENV: ""}
        with patch.dict(os.environ, environment):
            empty = fleet.discover_host_spendguard_installations(cli_paths=[])
            assert empty == {"installations": [], "gaps": []}, empty
            python = home / "venvs" / "foo" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.touch()
            leftover = fleet.discover_host_spendguard_installations(cli_paths=[])
            assert leftover["installations"] or leftover["gaps"], leftover
            assert leftover["gaps"][0]["source"] == fleet.FLEET_PIPX_INVENTORY_SOURCE
            executable = path / "pipx"
            executable.write_text("#!/bin/sh\nexit 1\n")
            executable.chmod(0o755)
            failed = fleet.discover_host_spendguard_installations(cli_paths=[])
            assert failed["gaps"] and "failed" in failed["gaps"][0]["reason"], failed


def test_manifest_build_absent_pipx_is_clean():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        path = root / "path"
        path.mkdir()
        environment = {"PATH": str(path), "PIPX_HOME": str(root / "home"), fleet.FLEET_TEST_ISOLATION_ENV: ""}
        def discover_fixture(**_kwargs):
            result = fleet.discover_host_spendguard_installations(cli_paths=[])
            return {"interpreters": [], "gaps": result["gaps"]}
        with patch.dict(os.environ, environment), patch.object(manifest.setup, "discover_distribution_interpreters",
                side_effect=discover_fixture), patch.object(manifest.fleet, "running_consumers", return_value=[]), \
                patch.object(manifest, "manifest_path", return_value=root / "manifest.json"):
            assert manifest.manifest_command(["build", "--json"]) == 0


def test_pipx_default_homes_and_unreadable_inventory():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        current = root / "current"
        legacy = root / ".local" / "pipx"
        with patch.dict(os.environ, {"PATH": str(root), fleet.FLEET_TEST_ISOLATION_ENV: ""}), \
                patch.object(fleet.pathlib.Path, "home", return_value=root), \
                patch("platformdirs.user_data_path", return_value=current):
            os.environ.pop("PIPX_HOME", None)
            for home in (current, legacy):
                venvs = home / "venvs"
                venvs.mkdir(parents=True)
                (venvs / "leftover").mkdir()
                result = fleet.discover_host_spendguard_installations(cli_paths=[])
                assert result["gaps"] and str(venvs) in result["gaps"][0]["reason"], result
                (venvs / "leftover").rmdir()
            with patch.object(fleet.os, "scandir", side_effect=PermissionError("denied")):
                result = fleet.discover_host_spendguard_installations(cli_paths=[])
                assert result["gaps"] and "cannot inventory" in result["gaps"][0]["reason"], result


if __name__ == "__main__":
    test_pipx_absent_inventory_cases()
    print("PASS test_pipx_absent_inventory_cases")
    test_manifest_build_absent_pipx_is_clean()
    print("PASS test_manifest_build_absent_pipx_is_clean")
    test_pipx_default_homes_and_unreadable_inventory()
    print("PASS test_pipx_default_homes_and_unreadable_inventory")
