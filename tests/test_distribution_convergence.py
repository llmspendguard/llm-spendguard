"""Offline red→green convergence and mutation proofs; no real installers or daemons."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-convergence-")
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from spendguard import distribution as distribution, manifest  # noqa: E402

FIXTURE_CURRENT_VERSION = "fixture-current"
FIXTURE_PREVIOUS_VERSION = "fixture-previous"
FIXTURE_CURRENT_SHA = "fixture-green-sha"
FIXTURE_WHEEL_INSTALL_KIND = manifest.MANIFEST_WHEEL_KIND


def exercise_distribution_fixture():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        checkout = root / "checkout"
        interpreter = str(root / "consumer" / "bin" / "python")
        target = {"sha": FIXTURE_CURRENT_SHA, "version": FIXTURE_CURRENT_VERSION,
                  "checkout": str(checkout)}
        state = {"version": FIXTURE_PREVIOUS_VERSION, "metadata_version": FIXTURE_PREVIOUS_VERSION,
                 "sha": None, "gate_enforcing": True, "confirmed": True, "dirty": True,
                 "import_path": str(root / "consumer" / "site-packages" / "spendguard" / "__init__.py"),
                 "site_packages": [str(root / "consumer" / "site-packages")]}
        events = []
        inventory = {"interpreters": [{"python": interpreter, "venv": str(root / "consumer"), "kind": "venv"}],
                     "gaps": []}
        audit = {"consumers": [], "pruned_at_depth": []}

        def fixture_distribution_probe(python, settings):
            events.append(("probe", python))
            return copy.deepcopy(state)

        def fixture_distribution_reinstall(python, wheel_cache, version, timeout):
            events.append(("install", python))
            state.update(version=FIXTURE_CURRENT_VERSION, metadata_version=FIXTURE_CURRENT_VERSION)

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(distribution.fleet, "interpreter_registration_refusal", return_value=None))
            stack.enter_context(patch("spendguard.platform.host_scheduler_boundary.require_host_installation_consistency"))
            stack.enter_context(patch.object(distribution, "resolve_distribution_target", return_value=target))
            stack.enter_context(patch.object(distribution.config, "consumer_audit_settings", return_value={}))
            stack.enter_context(patch.object(distribution.setup, "discover_distribution_interpreters", return_value=inventory))
            stack.enter_context(patch.object(distribution.consumer_audit, "audit_consumer_workspaces", return_value=audit))
            stack.enter_context(patch.object(distribution, "probe_distribution_interpreter", side_effect=fixture_distribution_probe))
            stack.enter_context(patch.object(
                distribution.setup, "refresh_consumer_wheel_package",
                side_effect=fixture_distribution_reinstall))
            stack.enter_context(patch.object(distribution, "prepare_distribution_checkout", return_value=str(checkout)))
            stack.enter_context(patch.object(distribution, "ensure_distribution_wheel"))
            stack.enter_context(patch.object(distribution, "distribution_preflight_requirements", return_value=[]))
            stack.enter_context(patch.object(distribution, "compare_distribution_wheel_record", return_value=(True, None)))
            stack.enter_context(patch.object(distribution, "proven_distribution_target_wheels", return_value=[root / "fixture.whl"]))
            stack.enter_context(patch.object(distribution, "distribution_preflight_consumer",
                                             side_effect=lambda python, *_, **kwargs: {"surface": python, "evaluated": True, "unprovidable_requirements": [], "pip": {"returncode": 0}}))
            stack.enter_context(patch.object(
                distribution, "inspect_distribution_install",
                return_value={"install_kind": manifest.MANIFEST_WHEEL_KIND,
                              "wheel_version": FIXTURE_CURRENT_VERSION, "editable_origin": None}))
            stack.enter_context(patch.object(manifest, "manifest_path", return_value=root / "absent-manifest.json"))
            stack.enter_context(patch.object(distribution.setup, "install_hook", return_value=0))
            stack.enter_context(patch.object(distribution, "attest_distribution_host", return_value=distribution.distribution_surface_row("host", "host", True, True)))
            stack.enter_context(patch.object(distribution, "attest_distribution_api_consumers", return_value=[]))
            stack.enter_context(patch.object(distribution, "attest_distribution_daemons", return_value=[]))

            def assert_distribution_old_consumer_is_red():
                result = distribution.distribute_fleet(check=True)
                assert result["exit_code"] != 0 and interpreter in result["summary"]["stragglers"], result
                assert not any(event[0] == "install" for event in events)
                return result

            assert_distribution_old_consumer_is_red()
            # Removing either wheel identity check must make its corresponding red assertion fail.
            for field, wrong in (("version", FIXTURE_PREVIOUS_VERSION),
                                 ("metadata_version", FIXTURE_PREVIOUS_VERSION)):
                state.update(version=FIXTURE_CURRENT_VERSION, metadata_version=FIXTURE_CURRENT_VERSION,
                             sha=None, dirty=True)
                state[field] = wrong
                assert_distribution_old_consumer_is_red()
                original = distribution.distribution_wheel_interpreter_on_target
                def omit_distribution_identity_check(probe, expected, omitted=field, original=original):
                    modified = dict(probe)
                    modified[omitted] = expected["version"]
                    return original(modified, expected)
                with patch.object(distribution, "distribution_wheel_interpreter_on_target",
                                  side_effect=omit_distribution_identity_check):
                    try:
                        assert_distribution_old_consumer_is_red()
                    except AssertionError:
                        pass
                    else:
                        raise AssertionError(f"removed {field} check survived")
            state.update(version=FIXTURE_PREVIOUS_VERSION, metadata_version=FIXTURE_PREVIOUS_VERSION,
                         sha=None, dirty=True)
            dry = distribution.distribute_fleet(dry_run=True)
            assert dry["exit_code"] != 0 and not any(event[0] == "install" for event in events)
            green = distribution.distribute_fleet()
            assert green["exit_code"] == 0 and not green["summary"]["stragglers"]
            green_rows = {row["surface"]: row for row in green["surfaces"]}
            assert green_rows[interpreter]["on_version"] is True
            assert ("install", interpreter) in events
            assert events.index(("probe", interpreter)) < events.index(("install", interpreter))
            events.clear()
            assert distribution.distribute_fleet(check=True)["exit_code"] == 0
            assert not any(event[0] == "install" for event in events)
            audit["pruned_at_depth"].append(str(root))
            complete = distribution.distribute_fleet(check=True)
            assert complete["exit_code"] == 0
            assert complete["enumeration"]["audit_pruned_at_depth"] == [str(root)]
            audit["pruned_at_depth"].clear()
            # Host health is load-bearing even when all package identities match.
            with patch.object(distribution, "attest_distribution_host", return_value=distribution.distribution_surface_row("host", "host", True, False, reason="doctor failed")):
                assert "host" in distribution.distribute_fleet(check=True)["summary"]["stragglers"]
            inventory["gaps"].append({"surface": "unreadable-subtree", "reason": "enumeration denied"})
            assert "unreadable-subtree" in distribution.distribute_fleet(check=True)["summary"]["unreviewed"]
            inventory["gaps"].clear()
            # CLI returns the same nonzero contract and complete JSON.
            state["version"] = FIXTURE_PREVIOUS_VERSION
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = distribution.distribute_command(["--check", "--json", "--roots", str(root)])
            assert code != 0 and interpreter in json.loads(output.getvalue())["summary"]["stragglers"]
    print("OK distribution old consumer red→green; wheel version/metadata mutation kills; dry/check read-only; host/gaps/CLI")


exercise_distribution_fixture()


def exercise_distribution_wheel_live_probe_gate():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        interpreter = str(root / "consumer" / "bin" / "python")
        target = {"sha": FIXTURE_CURRENT_SHA, "version": FIXTURE_CURRENT_VERSION,
                  "green_version": FIXTURE_CURRENT_VERSION, "checkout": str(root)}
        installed = {"install_kind": FIXTURE_WHEEL_INSTALL_KIND,
                     "wheel_version": FIXTURE_PREVIOUS_VERSION, "editable_origin": None}
        inventory = {"interpreters": [{"python": interpreter, "venv": str(root / "consumer"),
                                        "kind": "venv", "install": installed}], "gaps": []}

        def run_case(initial_probe, expected_action, mutation_expected):
            probe = copy.deepcopy(initial_probe)
            mutations = []

            def refresh_wheel(candidate, wheel, version, timeout):
                mutations.append(candidate)
                probe.update(version=FIXTURE_CURRENT_VERSION, metadata_version=FIXTURE_CURRENT_VERSION,
                             sha=None, confirmed=True, dirty=True)

            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(distribution.fleet, "interpreter_registration_refusal", return_value=None))
                stack.enter_context(patch("spendguard.platform.host_scheduler_boundary.require_host_installation_consistency"))
                stack.enter_context(patch.object(distribution, "resolve_distribution_target", return_value=target))
                stack.enter_context(patch.object(distribution.config, "consumer_audit_settings", return_value={}))
                stack.enter_context(patch.object(distribution.setup, "discover_distribution_interpreters", return_value=inventory))
                stack.enter_context(patch.object(distribution.consumer_audit, "audit_consumer_workspaces",
                                                 return_value={"consumers": [], "pruned_at_depth": []}))
                stack.enter_context(patch.object(distribution, "compare_distribution_wheel_record", return_value=(True, None)))
                stack.enter_context(patch.object(distribution, "prepare_distribution_checkout", return_value=str(root)))
                stack.enter_context(patch.object(distribution, "ensure_distribution_wheel"))
                stack.enter_context(patch.object(distribution, "distribution_preflight_requirements", return_value=[]))
                stack.enter_context(patch.object(distribution, "distribution_preflight_consumer",
                                                 side_effect=lambda python, *_, **kwargs: {"surface": python, "evaluated": True, "unprovidable_requirements": [], "pip": {"returncode": 0}}))
                stack.enter_context(patch.object(distribution, "probe_distribution_interpreter",
                                                 side_effect=lambda candidate, settings: copy.deepcopy(probe)))
                stack.enter_context(patch.object(distribution.setup, "refresh_consumer_wheel_package",
                                                 side_effect=refresh_wheel))
                stack.enter_context(patch.object(distribution.setup, "install_hook", return_value=0))
                stack.enter_context(patch.object(distribution, "inspect_distribution_install", return_value=installed))
                stack.enter_context(patch.object(manifest, "manifest_path", return_value=root / "absent-manifest.json"))
                stack.enter_context(patch.object(distribution, "attest_distribution_host",
                                                 return_value=distribution.distribution_surface_row(
                                                     "host", "host", True, True)))
                stack.enter_context(patch.object(distribution, "attest_distribution_api_consumers", return_value=[]))
                stack.enter_context(patch.object(distribution, "attest_distribution_daemons", return_value=[]))
                result = distribution.distribute_fleet()
            surface = next(row for row in result["surfaces"] if row["surface"] == interpreter)
            assert surface["action_taken"] == expected_action, surface
            assert bool(mutations) is mutation_expected, mutations

        target_probe = {"confirmed": True, "version": FIXTURE_CURRENT_VERSION,
                        "metadata_version": FIXTURE_CURRENT_VERSION, "sha": None,
                        "gate_enforcing": True, "dirty": True,
                        "import_path": str(root / "consumer" / "site-packages" / "spendguard" / "__init__.py"),
                        "site_packages": [str(root / "consumer" / "site-packages")]}
        stale_probe = {**target_probe, "version": FIXTURE_PREVIOUS_VERSION,
                       "metadata_version": FIXTURE_PREVIOUS_VERSION}
        run_case(target_probe, distribution.DISTRIBUTION_WHEEL_ALREADY_CONVERGED_ACTION, False)
        run_case(stale_probe, "wheel-installed", True)
    print("OK distribution wheel live probe skips converged mutation and installs stale candidate")


exercise_distribution_wheel_live_probe_gate()


def exercise_distribution_foreign_import_safety():
    """Real interpreter startup exposes symlink, editable and hook shadowing."""
    import venv
    from unittest.mock import Mock

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        checkout = root / "canonical"
        foreign = root / "foreign" / "src"
        package = foreign / "spendguard"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text(
            "__version__ = 'fixture'\ndef install(): pass\ndef require(): pass\n")
        (package / "release.py").write_text("def served_sha(): return {}\n")
        target = {"checkout": str(checkout), "version": FIXTURE_CURRENT_VERSION}
        policy = distribution.distribution_policy()
        for layout in ("symlink", "editable", "hook", "wheel"):
            environment = root / layout
            venv.EnvBuilder(with_pip=False).create(environment)
            python = environment / "bin" / "python"
            site = environment / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
            if layout == "symlink":
                (site / "spendguard").symlink_to(package, target_is_directory=True)
            elif layout == "editable":
                (site / "__editable__.llm_spendguard-fixture.pth").write_text(str(foreign) + "\n")
            else:
                import shutil
                shutil.copytree(package, site / "spendguard")
                if layout == "hook":
                    (site / distribution.setup._PTH_NAME).write_text(
                        distribution.setup._gate_hook_for_checkout_src(str(foreign)))
            before = {str(path.relative_to(environment)): path.read_bytes()
                      for path in environment.rglob("*") if path.is_file() and not path.is_symlink()}
            probe = distribution.probe_distribution_interpreter(python, policy)
            reason = distribution.distribution_foreign_source_reason(python, probe, target, environment)
            if layout == "wheel":
                assert reason is None, (probe, reason)
            else:
                assert "foreign_source:" in reason and str(package.resolve()) in reason, (probe, reason)
                if layout == "hook":
                    assert "foreign_hook_source:" in reason and str(foreign.resolve()) in reason
                refresh = Mock()
                with patch.object(distribution.setup, "refresh_consumer_wheel_package", refresh):
                    try:
                        distribution.install_distribution_wheel_after_live_probe(
                            python, {"venv": str(environment)}, {}, policy, target)
                    except ValueError as exc:
                        assert "foreign_source:" in str(exc)
                    else:
                        raise AssertionError("foreign source repair was not blocked")
                refresh.assert_not_called()
            after = {str(path.relative_to(environment)): path.read_bytes()
                     for path in environment.rglob("*") if path.is_file() and not path.is_symlink()}
            # Startup can write bytecode; compare the managed source and registration artifacts.
            assert all(after[path] == data for path, data in before.items()), layout
    print("OK foreign interpreter sources and hook paths detected; repair blocked")


exercise_distribution_foreign_import_safety()


def exercise_distribution_canonical_checkout_hook_trust():
    """A consumer outside a checkout trusts the canonical release hook and import."""
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        checkout = root / "release"
        source = checkout / "src"
        consumer = root / "consumer"
        site = consumer / "site-packages"
        site.mkdir(parents=True)
        (site / distribution.setup._PTH_NAME).write_text(
            distribution.setup._gate_hook_for_checkout_src(str(source)))
        probe = {"confirmed": True, "import_path": str(source / "spendguard" / "__init__.py"),
                 "site_packages": [str(site)]}
        reason = distribution.distribution_foreign_source_reason(
            consumer / "bin" / "python", probe, {"checkout": str(checkout)}, consumer)
        assert reason is None, reason
    print("OK external consumer trusts canonical release checkout hook and import")


exercise_distribution_canonical_checkout_hook_trust()
