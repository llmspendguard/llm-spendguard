"""A launchd declaration selects only its referenced versioned service venv."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-service-target-")
import os
import plistlib
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.platform import distribution



@patch("spendguard.platform.distribution_service_targets.distribution_service_loaded_state", new=lambda document: True, create=True)
def test_launchd_service_version_reference():
    from spendguard.platform.distribution_service_targets import classify_versioned_service_target
    if sys.platform != "darwin":
        return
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


@patch("spendguard.platform.distribution_service_targets.distribution_service_loaded_state", new=lambda document: True, create=True)
def test_launchd_service_indirections():
    from spendguard.platform.distribution_service_targets import classify_versioned_service_target
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        active, retired = (root / name for name in ("service-env-2.3", "service-env-2.2"))
        for venv in (active, retired):
            (venv / "bin").mkdir(parents=True)
            (venv / "pyvenv.cfg").touch()
            (venv / "bin" / "python").touch()
        (active / "bin" / "python").unlink()
        executable = root / "python-binary"
        executable.touch()
        executable.chmod(0o700)
        (active / "bin" / "python").symlink_to(executable)
        alias = root / "current"
        alias.symlink_to(active, target_is_directory=True)
        declaration = root / "agent.plist"
        declaration.write_bytes(plistlib.dumps({"ProgramArguments": [str(alias / "bin" / "python")]}))
        assert classify_versioned_service_target(active, [declaration]) == ("active_service_venv", str(declaration))
        assert classify_versioned_service_target(retired, [declaration]) == ("superseded_service_venv", str(declaration))
        wrapper = root / "start-service"
        wrapper.write_text(f'#!/bin/sh\nexec "{active}/bin/python" "$@"\n')
        declaration.write_bytes(plistlib.dumps({"ProgramArguments": [str(wrapper)]}))
        assert classify_versioned_service_target(active, [declaration]) == ("active_service_venv", str(declaration))
        assert classify_versioned_service_target(retired, [declaration]) == ("superseded_service_venv", str(declaration))
        wrapper.write_text('#!/bin/sh\nexec "$SERVICE_ENV/bin/python" "$@"\n')
        declaration.write_bytes(plistlib.dumps({"ProgramArguments": [str(wrapper)],
                                                "EnvironmentVariables": {"SERVICE_ENV": str(active)}}))
        assert classify_versioned_service_target(active, [declaration]) == ("active_service_venv", str(declaration))
        wrapper.write_text('#!/bin/sh\nexec python "$@"\n')
        declaration.write_bytes(plistlib.dumps({"ProgramArguments": [str(wrapper)],
                                                "EnvironmentVariables": {"PATH": os.pathsep.join((str(root / "other"), str(active / "bin")))}}))
        assert classify_versioned_service_target(active, [declaration]) == ("active_service_venv", str(declaration))
        wrapper.write_text('#!/bin/sh\nexec "$(choose_python)" "$@"\n')
        assert classify_versioned_service_target(retired, [declaration]) == ("service_reference_unknown", str(declaration))


@patch("spendguard.platform.distribution_service_targets.distribution_service_loaded_state", new=lambda document: True, create=True)
def test_launchd_unused_path_directory_does_not_select_sibling():
    from spendguard.platform.distribution_service_targets import classify_versioned_service_target
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        active, other = (root / name for name in ("service-env-2.3", "service-env-2.2"))
        for venv in (active, other):
            (venv / "bin").mkdir(parents=True)
            (venv / "pyvenv.cfg").touch()
            (venv / "bin" / "python").touch()
        declaration = root / "agent.plist"
        declaration.write_bytes(plistlib.dumps({"ProgramArguments": [str(active / "bin" / "python")],
                                                "EnvironmentVariables": {"PATH": str(other / "bin")}}))
        assert classify_versioned_service_target(active, [declaration]) == ("active_service_venv", str(declaration))
        assert classify_versioned_service_target(other, [declaration]) == ("superseded_service_venv", str(declaration))


@patch("spendguard.platform.distribution_service_targets.distribution_service_loaded_state", new=lambda document: True, create=True)
def test_launchd_unquoted_expansion_refuses_shell_splitting():
    from spendguard.platform.distribution_service_targets import classify_versioned_service_target
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        active = root / "with space" / "service-env-2.3"
        (active / "bin").mkdir(parents=True)
        (active / "pyvenv.cfg").touch()
        (active / "bin" / "python").touch()
        (active / "bin" / "p*").touch()
        wrapper = root / "start-service"
        wrapper.write_text('#!/bin/sh\nexec $COMMAND\n')
        declaration = root / "agent.plist"
        for command in (str(active / "bin" / "python"), str(active / "bin" / "p*")):
            declaration.write_bytes(plistlib.dumps({"ProgramArguments": [str(wrapper)],
                                                    "EnvironmentVariables": {"COMMAND": command}}))
            assert classify_versioned_service_target(active, [declaration]) == ("service_reference_unknown", str(declaration))


@patch("spendguard.platform.distribution_service_targets.distribution_service_loaded_state", new=lambda document: True, create=True)
def test_launchd_shell_invoked_wrapper():
    from spendguard.platform.distribution_service_targets import classify_versioned_service_target
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        active = root / "service-env-2.3"
        (active / "bin").mkdir(parents=True)
        (active / "pyvenv.cfg").touch()
        (active / "bin" / "python").touch()
        shell = root / "sh"
        shell.touch()
        wrapper = root / "start-service"
        wrapper.write_text(f'exec "{active}/bin/python" "$@"\n')
        declaration = root / "agent.plist"
        declaration.write_bytes(plistlib.dumps({"ProgramArguments": [str(shell), str(wrapper)]}))
        assert classify_versioned_service_target(active, [declaration]) == ("active_service_venv", str(declaration))
        declaration.write_bytes(plistlib.dumps({"ProgramArguments": [str(shell), "-c", str(wrapper)]}))
        assert classify_versioned_service_target(active, [declaration]) == ("service_reference_unknown", str(declaration))


@patch("spendguard.platform.distribution_service_targets.distribution_service_loaded_state", new=lambda document: True, create=True)
def test_launchd_versioned_venv_symlink():
    from spendguard.platform.distribution_service_targets import classify_versioned_service_target
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        physical = root / "actual-environment"
        (physical / "bin").mkdir(parents=True)
        (physical / "pyvenv.cfg").touch()
        (physical / "bin" / "python").touch()
        active = root / "service-env-2.3"
        active.symlink_to(physical, target_is_directory=True)
        declaration = root / "agent.plist"
        declaration.write_bytes(plistlib.dumps({"ProgramArguments": [str(active / "bin" / "python")]}))
        assert classify_versioned_service_target(active, [declaration]) == ("active_service_venv", str(declaration))


@patch("spendguard.platform.distribution_service_targets.distribution_service_loaded_state", new=lambda document: True, create=True)
def test_launchd_service_wrapper_exec():
    from spendguard.platform.distribution_service_targets import classify_versioned_service_target
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        active = root / "service-env-2.3"
        (active / "bin").mkdir(parents=True)
        (active / "pyvenv.cfg").touch()
        (active / "bin" / "python").touch()
        wrapper = root / "start-service"
        wrapper.write_text(f'#!/bin/sh\nexec "{active}/bin/python" "$@"\n')
        declaration = root / "agent.plist"
        declaration.write_bytes(plistlib.dumps({"ProgramArguments": [str(wrapper)]}))
        assert classify_versioned_service_target(active, [declaration]) == ("active_service_venv", str(declaration))


@patch("spendguard.platform.distribution_service_targets.distribution_service_loaded_state", new=lambda document: True, create=True)
def test_launchd_platform_xml_comment():
    from spendguard.platform.distribution_service_targets import classify_versioned_service_target
    if sys.platform != "darwin":
        return
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        active = root / "service-env-2.3"
        (active / "bin").mkdir(parents=True)
        (active / "pyvenv.cfg").touch()
        (active / "bin" / "python").touch()
        declaration = root / "agent.plist"
        xml = plistlib.dumps({"ProgramArguments": [str(active / "bin" / "python")]})
        declaration.write_bytes(xml.replace(b"<dict>", b"<!-- --max-usd -->\n<dict>"))
        assert classify_versioned_service_target(active, [declaration]) == ("active_service_venv", str(declaration))


@patch("spendguard.platform.distribution_service_targets.distribution_service_loaded_state", new=lambda document: True, create=True)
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





@patch("spendguard.platform.distribution_service_targets.distribution_service_loaded_state", new=lambda document: True, create=True)
def test_launchd_unrelated_multiline_shell_does_not_block_reference():
    from spendguard.platform.distribution_service_targets import classify_versioned_service_target
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        active = root / "service-venv-1.2"
        (active / "bin").mkdir(parents=True)
        (active / "pyvenv.cfg").touch()
        (active / "bin" / "python").touch()
        shell = root / "bash"
        shell.touch()
        unrelated = root / "backup.plist"
        unrelated.write_bytes(plistlib.dumps({"ProgramArguments": [str(shell), "-c", "echo backup\necho finished\n"]}))
        related = root / "service.plist"
        related.write_bytes(plistlib.dumps({"ProgramArguments": [str(active / "bin" / "python")]}))
        assert classify_versioned_service_target(active, [unrelated, related]) == ("active_service_venv", str(related))


def test_launchd_loaded_and_unloaded_working_directory_references():
    from subprocess import CompletedProcess
    from spendguard.platform import distribution_service_targets as targets
    from spendguard.platform import host_scheduler_boundary
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        active = root / "service-venv-1.2"
        (active / "bin").mkdir(parents=True)
        (active / "pyvenv.cfg").touch()
        executable = root / "server"
        executable.touch()
        declaration = root / "agent.plist"
        declaration.write_bytes(plistlib.dumps({"Label": "example.service", "ProgramArguments": [str(executable)],
                                                "WorkingDirectory": str(active)}))
        with patch.object(host_scheduler_boundary, "read_launchd_job_print") as read_job:
            read_job.return_value = CompletedProcess([], 0, stdout="state = running", stderr="")
            assert targets.classify_versioned_service_target(active, [declaration]) == ("active_service_venv", str(declaration))
            read_job.assert_called_once_with(os.getuid(), "example.service", targets.DISTRIBUTION_LAUNCHD_PRINT_TIMEOUT_SECONDS)
            read_job.return_value = CompletedProcess([], 113, stdout="", stderr="Could not find service")
            assert targets.classify_versioned_service_target(active, [declaration]) == ("not_loaded_service_venv", str(declaration))
            read_job.side_effect = FileNotFoundError("launchctl unavailable")
            assert targets.classify_versioned_service_target(active, [declaration]) == ("service_reference_unknown", str(declaration))


if __name__ == "__main__":
    test_distribution_skips_superseded_service_target()
    test_launchd_service_version_reference()
    test_launchd_service_indirections()
    test_launchd_platform_xml_comment()
    test_launchd_service_wrapper_exec()
    test_launchd_versioned_venv_symlink()
    test_launchd_unused_path_directory_does_not_select_sibling()
    test_launchd_unquoted_expansion_refuses_shell_splitting()
    test_launchd_shell_invoked_wrapper()
    test_launchd_unrelated_multiline_shell_does_not_block_reference()
    test_launchd_loaded_and_unloaded_working_directory_references()
    print("PASS: service target selection")
