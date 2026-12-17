"""A launchd declaration selects only its referenced versioned service venv."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-service-target-")
import plistlib
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.platform import distribution



def test_launchd_service_version_reference():
    from spendguard.platform.distribution_service_targets import classify_versioned_service_target
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        active = root / "service-env-2.3"
        retired = root / "service-env-2.2"
        other = root / "other-env-2.2"
        for venv in (active, retired, other):
            (venv / "bin").mkdir(parents=True)
            (venv / "pyvenv.cfg").touch()
            (venv / "bin" / "python").touch()
        declaration = root / "agent.plist"
        declaration.write_bytes(plistlib.dumps({"ProgramArguments": [str(active / "bin" / "python")]}))
        assert classify_versioned_service_target(retired, [declaration]) == ("superseded_service_venv", str(declaration))
        assert classify_versioned_service_target(active, [declaration]) == ("active_service_venv", str(declaration))
        assert classify_versioned_service_target(other, [declaration]) == (None, None)
        declaration.write_bytes(plistlib.dumps({"ProgramArguments": [str(active / "bin" / "python"),
                                                                     str(retired / "bin" / "python")]}))
        assert classify_versioned_service_target(retired, [declaration])[0] == "service_reference_unknown"
        declaration.write_bytes(b"invalid plist")
        assert classify_versioned_service_target(retired, [declaration]) == ("service_reference_unknown", str(declaration))
        declaration.write_bytes(plistlib.dumps([]))
        assert classify_versioned_service_target(retired, [declaration]) == ("service_reference_unknown", str(declaration))


def test_distribution_skips_superseded_service_target():
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        current, old = (root / name for name in ("service-env-2.3", "service-env-2.2"))
        for venv in (current, old):
            (venv / "bin").mkdir(parents=True)
            (venv / "pyvenv.cfg").touch()
            (venv / "bin" / "python").touch()
        declaration = root / "agent.plist"
        declaration.write_bytes(plistlib.dumps({"Program": str(current / "bin" / "python")}))
        site = old / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        site.mkdir(parents=True)
        owned = site / distribution.setup._SITECUSTOMIZE_HOOK_NAME
        foreign = site / distribution.setup._PTH_NAME
        owned.write_text(distribution.setup._SENTINEL)
        foreign.write_text("unrelated startup content")
        python = str(old / "bin" / "python")
        item = {"kind": "venv", "venv": str(old)}
        with patch.object(distribution, "distribution_service_declarations", return_value=[declaration], create=True), \
             patch.object(distribution.fleet, "interpreter_registration_refusal", return_value=None, create=True), \
             patch.object(distribution, "inspect_distribution_install", side_effect=AssertionError("must not probe")):
            planned = distribution.plan_distribution_interpreter_sources({python: item}, {}, {})
            assert planned[0][3:] == ("superseded_service_venv", None)
            for check, dry_run in ((True, False), (False, True)):
                preview = []
                distribution.append_distribution_interpreter_rows(
                    planned, check, dry_run, None, {}, {}, {}, None, None, {}, {}, preview)
                assert owned.exists() and preview[0]["kind"] == "superseded_service_venv"
            rows = []
            distribution.append_distribution_interpreter_rows(
                planned, False, False, None, {}, {}, {}, None, None, {}, {}, rows)
            assert not owned.exists() and foreign.exists()
            assert rows[0]["kind"] == "superseded_service_venv"
            assert rows[0]["classification_source"] == str(declaration)
            assert not distribution.distribution_consumer_arm_allowed(old, {}, {})
            declaration.write_bytes(b"invalid plist")
            unknown = distribution.plan_distribution_interpreter_sources({python: item}, {}, {})
            assert "service reference unproved" in unknown[0][4]
            try:
                distribution.distribution_consumer_arm_allowed(old, {}, {})
            except distribution.ConsumerArmProvenanceRefusal as exc:
                assert "service reference unproved" in str(exc)
            else:
                raise AssertionError("unreadable service declarations must refuse arming")


if __name__ == "__main__":
    test_distribution_skips_superseded_service_target()
    test_launchd_service_version_reference()
    print("PASS: service target selection")
