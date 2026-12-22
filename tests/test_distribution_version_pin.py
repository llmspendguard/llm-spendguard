"""A pinned scratch consumer is reported without changing its package or hook."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-test-distribution-pin-")
import contextlib
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import venv
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from spendguard import distribution, manifest  # noqa: E402

PIN_VERSION = "1.2.3"
OTHER_VERSION = "2.3.4"
MALFORMED_PIN = "not a version\nextra"
PIN_FILENAME = ".spendguard-version-pin"


def test_distribution_version_pin_preserves_consumer():
    with tempfile.TemporaryDirectory(prefix="sg-pin-consumer-") as scratch:
        root = Path(scratch)
        consumer = root / "consumer"
        venv.EnvBuilder(with_pip=False).create(consumer)
        python = str(consumer / "bin" / "python")
        site = consumer / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        package = site / "spendguard"
        package.mkdir()
        package_file = package / "__init__.py"
        package_file.write_text("# scratch package sentinel\n")
        hook = site / distribution.setup._PTH_NAME
        hook.write_text("# scratch hook sentinel\n")
        pin = consumer / PIN_FILENAME
        installed = {"install_kind": manifest.MANIFEST_WHEEL_KIND,
                     "wheel_version": PIN_VERSION, "editable_origin": None}
        target = {"sha": "fixture-sha", "version": OTHER_VERSION,
                  "green_version": OTHER_VERSION, "checkout": str(root)}
        inventory = {"interpreters": [{"python": python, "venv": str(consumer),
                                      "kind": "venv", "install": installed}], "gaps": []}
        state = {"confirmed": True, "version": PIN_VERSION, "metadata_version": PIN_VERSION,
                 "sha": None, "gate_enforcing": True, "dirty": True,
                 "import_path": str(package_file), "site_packages": [str(site)]}
        mutations = []
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(distribution.fleet, "interpreter_registration_refusal", return_value=None))
            stack.enter_context(patch("spendguard.platform.host_scheduler_boundary.require_host_installation_consistency"))
            stack.enter_context(patch.object(distribution, "resolve_distribution_target", return_value=target))
            stack.enter_context(patch.object(distribution.config, "consumer_audit_settings", return_value={}))
            stack.enter_context(patch.object(distribution.setup, "discover_distribution_interpreters", return_value=inventory))
            stack.enter_context(patch.object(distribution.consumer_audit, "audit_consumer_workspaces", return_value={"consumers": [], "pruned_at_depth": []}))
            stack.enter_context(patch.object(distribution, "probe_distribution_interpreter", side_effect=lambda *_: copy.deepcopy(state)))
            stack.enter_context(patch.object(distribution, "prepare_distribution_checkout", return_value=str(root)))
            stack.enter_context(patch.object(distribution, "ensure_distribution_wheel"))
            stack.enter_context(patch.object(distribution, "distribution_preflight_requirements", return_value=[]))
            stack.enter_context(patch.object(distribution, "cached_distribution_wheels", return_value=[root / "fixture.whl"]))
            stack.enter_context(patch.object(distribution, "distribution_preflight_consumer", side_effect=lambda candidate, *a, **kw: {"surface": candidate, "evaluated": True, "unprovidable_requirements": [], "pip": {"returncode": 0}}))
            stack.enter_context(patch.object(distribution, "inspect_distribution_install", return_value=installed))
            stack.enter_context(patch.object(manifest, "manifest_path", return_value=root / "absent-manifest.json"))
            stack.enter_context(patch.object(distribution.setup, "refresh_consumer_wheel_package", side_effect=lambda *a, **kw: mutations.append("package")))
            stack.enter_context(patch.object(distribution.setup, "install_hook", side_effect=lambda *a, **kw: mutations.append("hook")))
            stack.enter_context(patch.object(distribution, "attest_distribution_host", return_value=distribution.distribution_surface_row("host", "host", True, True)))
            stack.enter_context(patch.object(distribution, "attest_distribution_api_consumers", return_value=[]))
            stack.enter_context(patch.object(distribution, "attest_distribution_daemons", return_value=[]))
            for content, version, healthy in ((PIN_VERSION, PIN_VERSION, True),
                                              (PIN_VERSION, OTHER_VERSION, False),
                                              (PIN_VERSION, None, False),
                                              (MALFORMED_PIN, PIN_VERSION, False)):
                pin.write_text(content)
                if version is None:
                    package_file.unlink(missing_ok=True)
                else:
                    package_file.write_text("# scratch package sentinel\n")
                state.update(version=version, metadata_version=version,
                             confirmed=version is not None,
                             import_path=str(package_file) if version is not None else None)
                installed["wheel_version"] = version
                before = (package_file.read_bytes() if package_file.exists() else None,
                          hook.read_bytes(), pin.read_bytes())
                for options in ({"check": True}, {"dry_run": True}, {}):
                    result = distribution.distribute_fleet(**options)
                    row = next(row for row in result["surfaces"] if row["surface"] == python)
                    description = json.dumps({key: value for key, value in row.items()
                                              if key not in ("surface", "probe", "install")}).lower()
                    assert "pin" in description, row
                    if content == PIN_VERSION:
                        assert PIN_VERSION in description, row
                    if version is not None:
                        assert version in description, row
                    assert (result["exit_code"] == 0) == healthy, result
                    assert not mutations, mutations
                    assert before == (package_file.read_bytes() if package_file.exists() else None,
                                      hook.read_bytes(), pin.read_bytes())


if __name__ == "__main__":
    test_distribution_version_pin_preserves_consumer()
