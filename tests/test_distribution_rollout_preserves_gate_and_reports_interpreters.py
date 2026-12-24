"""Offline distribution proofs for hook preservation and interpreter report truth."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-rollout-gate-proof-", enabled=__name__ == "__main__")

import contextlib
import os
from pathlib import Path
import sys
from unittest.mock import patch

from spendguard.platform import distribution, fleet, setup
from spendguard.platform import host_scheduler_boundary
from spendguard.platform import distribution_service_targets
from test_distribution_inventory_fail_closed import distribution_inventory_fixture


PROOF_OLD_VERSION = "0.1.0"
PROOF_NEW_VERSION = "0.2.0"
PROOF_SHA = "proof-release"
PROOF_HOOK_BODY = "# " + setup._SENTINEL + "\nproof_hook = True\n"
PROOF_PTH_BODY = "# " + setup._PTH_SENTINEL + "\nproof_pth = True\n"
PROOF_HOOK_NAMES = (setup._SITECUSTOMIZE_HOOK_NAME, setup._PTH_NAME)
PROOF_REGISTRATION_REFUSAL = fleet.interpreter_registration_refusal
PROOF_ARM_FAILURE_CODE = 1
PROOF_REPLACEMENT_HOOK_BODY = b"# synthetic failed arm\n"
PROOF_UNAVAILABLE_ERROR = "synthetic probe unavailable"


def rollout_proof_python(venv):
    return str(venv.resolve() / "bin" / "python")


def rollout_proof_venv(root, name, *, armed=True):
    venv = root / name
    site = venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    site.mkdir(parents=True)
    (venv / "bin").mkdir()
    (venv / "pyvenv.cfg").write_text("home = synthetic\n")
    python = venv / "bin" / "python"
    python.touch()
    (site / "spendguard").mkdir()
    (site / "spendguard" / "__init__.py").write_text("# synthetic distribution\n")
    if armed:
        (site / PROOF_HOOK_NAMES[0]).write_text(PROOF_HOOK_BODY)
        (site / PROOF_HOOK_NAMES[1]).write_text(PROOF_PTH_BODY)
    return venv


def rollout_proof_hook_bytes(venv):
    site = next((venv / "lib").glob("python*/site-packages"))
    return {name: (site / name).read_bytes() if (site / name).exists() else None for name in PROOF_HOOK_NAMES}


def rollout_proof_tree_bytes(venv):
    return {str(path.relative_to(venv)): None if path.is_dir() else path.read_bytes()
            for path in venv.rglob("*")}


def rollout_proof_linked_tree(root, owner, name):
    main = root / owner
    main.mkdir()
    (main / ".git" / "worktrees" / name).mkdir(parents=True)
    linked = root / name
    linked.mkdir()
    (linked / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / name}\n")
    return main, linked


@contextlib.contextmanager
def rollout_proof_fleet(venvs, root, *, check=False, dry_run=False, installed=None,
                        preflight_failure=None, install_failure=None, arm_failure=False, service=None, installs=None,
                        unprobeable=None):
    """Reuse the inventory fixture while exercising real planning, apply and aggregation."""
    with distribution_inventory_fixture() as (_fixture_root, _state, _workspace, settings), contextlib.ExitStack() as stack:
        target_checkout = root / "development-main"
        target_checkout.mkdir(exist_ok=True)
        (target_checkout / ".git").mkdir(exist_ok=True)
        target = {"sha": PROOF_SHA, "version": PROOF_NEW_VERSION, "checkout": str(target_checkout)}
        versions = installed if installed is not None else {}
        candidates = []
        registrations = [{"python_executable": rollout_proof_python(venv), "venv_root": str(venv.resolve())}
                         for venv in venvs]
        temporary_root = root / "temporary"
        scratch_root = root / "scratch"

        def proof_refusal(python):
            return PROOF_REGISTRATION_REFUSAL(python, temporary_roots=[temporary_root], scratchpad_root=scratch_root)

        def proof_probe(python, _policy):
            venv = Path(python).parent.parent.resolve()
            if unprobeable and str(venv) in unprobeable:
                return {"confirmed": False, "error": PROOF_UNAVAILABLE_ERROR}
            site = next((venv / "lib").glob("python*/site-packages"))
            hooks = rollout_proof_hook_bytes(venv)
            version = versions.get(str(venv), PROOF_OLD_VERSION)
            return {"confirmed": True, "version": version, "metadata_version": version,
                    "sha": PROOF_SHA if version == PROOF_NEW_VERSION else "older-release",
                    "dirty": False, "gate_enforcing": any(hooks.values()),
                    "import_path": str(site / "spendguard" / "__init__.py"),
                    "site_packages": [str(site)], "loaded_from_distribution": True}

        def proof_preflight(wheel, _check, _dry_run, _target, _policy, wheel_candidates,
                            _editable_candidates, _checkout, _user_sites, _host_pip, candidate_sites):
            candidates.extend(entry[0] for entry in wheel_candidates)
            for python, item, _install in wheel_candidates:
                candidate_sites[python] = str(next((Path(item["venv"]) / "lib").glob("python*/site-packages")))
            failure = ({"surface": preflight_failure, "error": "synthetic preflight refusal",
                        "unprovidable_requirements": []}
                       if preflight_failure else None)
            return wheel, {"evaluated": True, "passed": failure is None,
                           "failures": [failure] if failure else [], "surfaces": []}

        def proof_refresh(python, *_args, **_kwargs):
            if install_failure:
                raise install_failure
            versions[str(Path(python).parent.parent.resolve())] = PROOF_NEW_VERSION

        def proof_arm(venv, **_kwargs):
            site = next((Path(venv) / "lib").glob("python*/site-packages"))
            if arm_failure:
                (site / PROOF_HOOK_NAMES[0]).write_bytes(PROOF_REPLACEMENT_HOOK_BODY)
                (site / PROOF_HOOK_NAMES[1]).unlink()
                return PROOF_ARM_FAILURE_CODE
            (site / PROOF_HOOK_NAMES[0]).write_text(PROOF_HOOK_BODY)
            (site / PROOF_HOOK_NAMES[1]).write_text(PROOF_PTH_BODY)
            return 0

        def proof_inspect(python, _policy):
            if installs and python in installs:
                return installs[python]
            return {"install_kind": "wheel", "wheel_version": PROOF_OLD_VERSION}

        replacements = (
            (setup._platform_accessors, "resolve_registered_interpreters", registrations),
            (setup._platform_accessors, "resolve_discover_host_spendguard_installations", []),
            (fleet, "interpreter_registration_refusal", proof_refusal),
            (distribution, "resolve_distribution_target", target),
            (distribution, "distribution_policy", {"install_timeout_s": distribution.DISTRIBUTION_INSTALL_TIMEOUT_S,
                                                    "probe_timeout_s": distribution.DISTRIBUTION_PROBE_TIMEOUT_S}),
            (distribution, "probe_distribution_interpreter", proof_probe),
            (distribution, "inspect_distribution_install", proof_inspect),
            (distribution, "prepare_distribution_checkout", str(target_checkout)),
            (distribution, "ensure_distribution_wheel", root / "synthetic.whl"),
            (distribution, "evaluate_distribution_preflight", proof_preflight),
            (distribution, "compare_distribution_wheel_record", (True, None)),
            (setup, "refresh_consumer_wheel_package", proof_refresh),
            (setup, "install_hook", proof_arm),
            (distribution, "attest_distribution_api_consumers", []),
            (distribution, "distribution_service_declarations", service or []),
        )
        for owner, attribute, value in replacements:
            stack.enter_context(patch.object(owner, attribute, side_effect=value) if callable(value)
                                else patch.object(owner, attribute, return_value=value))
        stack.enter_context(patch.object(host_scheduler_boundary, "require_host_installation_consistency"))
        stack.enter_context(patch.object(distribution_service_targets, "distribution_service_loaded_state",
                                         return_value=True))
        yield lambda: (distribution.distribute_fleet(check=check, dry_run=dry_run, roots=[], settings=settings), candidates)


def test_rollout_foreign_worktree_is_wheel_candidate_and_keeps_gate():
    with distribution_inventory_fixture() as (root, _state, _workspace, _settings):
        _owner, linked = rollout_proof_linked_tree(root, "other-repository", "other-worktree")
        venv = rollout_proof_venv(linked, "consumer")
        before = rollout_proof_hook_bytes(venv)
        with rollout_proof_fleet([venv], root) as run:
            result, candidates = run()
        python = rollout_proof_python(venv)
        row = next(row for row in result["surfaces"] if row["surface"] == python)
        after = rollout_proof_hook_bytes(venv)
        assert python in candidates and (after == before or row.get("probe", {}).get("gate_enforcing")), (
            f"wheel_candidates={candidates}; hooks_before={before}; hooks_after={after}; row={row}")


def test_rollout_temporary_and_scratch_venvs_keep_hook_bytes():
    with distribution_inventory_fixture() as (root, _state, _workspace, _settings):
        venvs = [rollout_proof_venv(root / name, "consumer") for name in ("temporary", "scratch")]
        before = {str(venv): rollout_proof_hook_bytes(venv) for venv in venvs}
        with rollout_proof_fleet(venvs, root) as run:
            result, _candidates = run()
        after = {str(venv): rollout_proof_hook_bytes(venv) for venv in venvs}
        rows = {row["surface"]: row for row in result["surfaces"]}
        assert after == before and all(rollout_proof_python(venv) in rows for venv in venvs), (
            f"hooks_before={before}; hooks_after={after}; rows={result['surfaces']}")


def test_rollout_development_worktree_and_linked_venv_do_not_disarm_or_duplicate():
    with distribution_inventory_fixture() as (root, _state, _workspace, _settings):
        main, linked = rollout_proof_linked_tree(root, "development-main", "development-linked")
        own = rollout_proof_venv(linked, "own-venv")
        shared = rollout_proof_venv(main, "shared-venv")
        (linked / ".venv.nosync").symlink_to(shared, target_is_directory=True)
        own_before = rollout_proof_hook_bytes(own)
        before = rollout_proof_hook_bytes(shared)
        own_install = {"install_kind": "editable", "editable_origin": str(linked.resolve())}
        with rollout_proof_fleet([own, shared, linked / ".venv.nosync"], root,
                                 installs={rollout_proof_python(own): own_install}) as run:
            own_arm_allowed = distribution.distribution_consumer_arm_allowed(
                own, {"checkout": str(main)}, {})
            result, _candidates = run()
        shared_rows = [row for row in result["surfaces"] if row["surface"] == rollout_proof_python(shared)]
        own_row = next((row for row in result["surfaces"] if row["surface"] == rollout_proof_python(own)), None)
        assert (not own_arm_allowed and rollout_proof_hook_bytes(shared) == before and len(shared_rows) == 1
                and rollout_proof_hook_bytes(own) == own_before
                and own_row is not None and own_row["classification"] == "development_checkout"), (
            f"shared_hooks_before={before}; shared_hooks_after={rollout_proof_hook_bytes(shared)}; "
            f"own_hooks_before={own_before}; own_hooks_after={rollout_proof_hook_bytes(own)}; "
            f"shared_rows={shared_rows}; own_row={own_row}")


def test_rollout_check_and_dry_run_preserve_entire_venv_trees():
    for mode in ("check", "dry_run"):
        with distribution_inventory_fixture() as (root, _state, _workspace, _settings):
            venvs = [rollout_proof_venv(root / "temporary", "temporary-venv"),
                     rollout_proof_venv(root / "consumer", "ordinary-venv")]
            before = {str(venv): rollout_proof_tree_bytes(venv) for venv in venvs}
            with rollout_proof_fleet(venvs, root, check=mode == "check", dry_run=mode == "dry_run") as run:
                result, _candidates = run()
            after = {str(venv): rollout_proof_tree_bytes(venv) for venv in venvs}
            surfaces = {row["surface"] for row in result["surfaces"]}
            assert after == before and all(rollout_proof_python(venv) in surfaces for venv in venvs), (
                f"mode={mode}; before={before}; after={after}; rows={result['surfaces']}")


def test_rollout_failed_timeout_and_preflight_refusal_preserve_gate_and_report_state():
    for failure_kind in ("failed", "timeout", "preflight", "arm_failed"):
        with distribution_inventory_fixture() as (root, _state, _workspace, _settings):
            venv = rollout_proof_venv(root / "consumer", "ordinary-venv")
            before = rollout_proof_hook_bytes(venv)
            failure = (TimeoutError("synthetic install timeout") if failure_kind == "timeout"
                       else RuntimeError("synthetic install failure"))
            options = ({"preflight_failure": rollout_proof_python(venv)} if failure_kind == "preflight" else
                       {"arm_failure": True} if failure_kind == "arm_failed" else {"install_failure": failure})
            with rollout_proof_fleet([venv], root, **options) as run:
                result, _candidates = run()
            row = next((row for row in result["surfaces"] if row["surface"] == rollout_proof_python(venv)), None)
            after = rollout_proof_hook_bytes(venv)
            expected_action = ("preflight-refused" if failure_kind == "preflight" else
                               "wheel-installed" if failure_kind == "arm_failed" else "wheel-install-failed")
            assert (after == before and row is not None and row.get("action_taken") == expected_action
                    and row.get("probe", {}).get("gate_enforcing") is True
                    and row.get("straggler_reason") and not row["on_version"] and not row["healthy"]), (
                f"failure={failure_kind}; hooks_before={before}; hooks_after={after}; row={row}; "
                f"surfaces={result['surfaces']}")


def test_rollout_rows_probe_every_interpreter_and_name_unarmed_states():
    failures = []
    for check in (True, False):
        with distribution_inventory_fixture() as (root, _state, _workspace, _settings):
            venvs = [rollout_proof_venv(root / "temporary", "armed"),
                     rollout_proof_venv(root / "scratch", "already-unarmed", armed=False),
                     rollout_proof_venv(root / "consumer", "unarmed-consumer", armed=False),
                     rollout_proof_venv(root / "temporary", "unprobeable")]
            target_versions = {str(venv.resolve()): PROOF_NEW_VERSION for venv in venvs}
            target_installs = {rollout_proof_python(venv): {"install_kind": "wheel", "wheel_version": PROOF_NEW_VERSION}
                               for venv in venvs}
            with rollout_proof_fleet(venvs, root, check=check, installed=target_versions,
                                     installs=target_installs,
                                     unprobeable={str(venvs[-1].resolve())}) as run:
                result, _candidates = run()
            rows = {row["surface"]: row for row in result["surfaces"]}
            names = [rollout_proof_python(venv) for venv in venvs]
            missing = [name for name in names if not rows.get(name, {}).get("probe")]
            unchecked_healthy = [name for name in missing if rows[name]["healthy"] or rows[name]["on_version"]]
            armed, already_unarmed, consumer, unavailable = names
            left_unarmed = not any(rollout_proof_hook_bytes(venvs[0]).values())
            already_listed = already_unarmed in result["summary"].get("already_unarmed_skipped", [])
            left_named = not left_unarmed or (
                rows[armed].get("straggler_reason") == "left unarmed by this run"
                and armed in result["summary"]["stragglers"] and result["exit_code"] != 0)
            consumer_truth = (rows[consumer].get("probe", {}).get("gate_enforcing") is False
                              and rows[consumer].get("straggler_reason") == "gate not enforcing"
                              and consumer in result["summary"]["stragglers"] and result["exit_code"] != 0
                              if check else rows[consumer].get("probe", {}).get("gate_enforcing") is True)
            target = {"sha": PROOF_SHA, "version": PROOF_NEW_VERSION,
                      "checkout": str(root / "development-main")}
            recovering = distribution.distribution_skipped_interpreter_row(
                armed, "temporary_root", {}, {}, target, action="temporary_root skipped",
                observed_probe={"confirmed": False, "error": PROOF_UNAVAILABLE_ERROR})
            with patch.object(distribution, "probe_distribution_interpreter", return_value=rows[armed]["probe"]):
                distribution.refresh_distribution_interpreter_probes_after_audit({armed: recovering}, {}, target)
            recovered_ok = (recovering["probe"]["confirmed"] and recovering["on_version"]
                            and recovering["healthy"] and recovering["straggler_reason"] == (
                                distribution.consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS[
                                    "temporary_root"]))
            with patch.object(distribution, "probe_distribution_interpreter", return_value={
                    "confirmed": False, "error": PROOF_UNAVAILABLE_ERROR}):
                distribution.refresh_distribution_interpreter_probes_after_audit({armed: recovering}, {}, target)
            later_unavailable_ok = (not recovering["healthy"] and not recovering["on_version"]
                                    and recovering["straggler_reason"].startswith("UNREVIEWED:"))
            if not (not missing and not unchecked_healthy
                    and rows[already_unarmed].get("already_unarmed") is True
                    and rows[already_unarmed].get("straggler_reason") == (
                        "was already unarmed; "
                        + distribution.consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS["scratchpad"])
                    and already_listed and left_named and recovered_ok and later_unavailable_ok
                    and rows[consumer].get("probe", {}).get("version") == PROOF_NEW_VERSION
                    and consumer_truth
                    and rows[unavailable]["probe"]["confirmed"] is False
                    and rows[unavailable]["probe"]["error"] == PROOF_UNAVAILABLE_ERROR
                    and rows[unavailable]["straggler_reason"].startswith("UNREVIEWED:")
                    and not rows[unavailable]["on_version"] and not rows[unavailable]["healthy"]
                    and unavailable not in result["summary"]["unreviewed"]
                    and unavailable not in result["summary"]["stragglers"]
                    and result["summary"]["temporary_roots"] == 2
                    and (result["exit_code"] != 0) == check):
                failures.append(
                    f"check={check}; missing_probes={missing}; unchecked_healthy={unchecked_healthy}; "
                    f"left_unarmed={left_unarmed}; recovered={recovering}; rows={rows}; summary={result['summary']}; "
                    f"exit_code={result['exit_code']}")
    assert not failures, "\n".join(failures)


def test_rollout_declared_hook_free_and_superseded_service_exceptions():
    with distribution_inventory_fixture() as (root, _state, _workspace, _settings):
        declared = rollout_proof_venv(root / "consumer", "declared")
        (declared / setup.HOOK_FREE_VENV_MARKER).touch()
        current = rollout_proof_venv(root / "services", "service-env-2.3")
        retired = rollout_proof_venv(root / "services", "service-env-2.2")
        import plistlib
        declaration = root / "service.plist"
        declaration.write_bytes(plistlib.dumps({"ProgramArguments": [str(current / "bin" / "python")]}))
        with rollout_proof_fleet([declared, retired], root, service=[declaration]) as run:
            result, _candidates = run()
        rows = {row["surface"]: row for row in result["surfaces"]}
        assert rows[rollout_proof_python(declared)]["kind"] == "hook_free_declared" and not any(
            rollout_proof_hook_bytes(declared).values()), rows
        assert rows[rollout_proof_python(retired)]["kind"] == "superseded_service_venv" and not any(
            rollout_proof_hook_bytes(retired).values()), rows


def test_rollout_interrupted_step_row_is_judged_on_retry_probe():
    with distribution_inventory_fixture() as (root, _state, _workspace, _settings):
        venv = rollout_proof_venv(root / "consumer", "ordinary-venv")
        python = rollout_proof_python(venv)
        with rollout_proof_fleet([venv], root) as run:
            with patch.object(distribution, "distribution_install_attestation",
                              side_effect=RuntimeError("synthetic attestation crash")):
                result, _candidates = run()
        row = next(row for row in result["surfaces"] if row["surface"] == python)
        assert (row["on_version"] and row["healthy"]
                and row["straggler_reason"].startswith("interpreter attestation unavailable:")
                and python in result["summary"]["stragglers"]
                and python not in result["summary"]["unreviewed"] and result["exit_code"] != 0), (
            f"row={row}; summary={result['summary']}; exit_code={result['exit_code']}")


def test_rollout_already_unarmed_field_excludes_duplicate_user_sites():
    with distribution_inventory_fixture() as (root, _state, _workspace, settings):
        site = root / "shared-user-site"
        site.mkdir()
        first, second = (str(root / name) for name in ("python-a", "python-b"))
        target = {"sha": PROOF_SHA, "version": PROOF_NEW_VERSION, "checkout": str(root)}
        inventory = {"interpreters": [{"python": name, "kind": "framework-python"}
                                      for name in (first, second)], "gaps": []}
        unarmed_probe = {"confirmed": True, "gate_enforcing": False, "version": PROOF_NEW_VERSION,
                         "metadata_version": PROOF_NEW_VERSION, "sha": PROOF_SHA, "dirty": False}
        with patch.object(distribution, "resolve_distribution_target", return_value=target), \
             patch.object(distribution, "distribution_policy",
                          return_value={"probe_timeout_s": distribution.DISTRIBUTION_PROBE_TIMEOUT_S,
                                        "install_timeout_s": distribution.DISTRIBUTION_INSTALL_TIMEOUT_S}), \
             patch.object(distribution.setup, "discover_distribution_interpreters", return_value=inventory), \
             patch.object(distribution, "inspect_distribution_install", return_value={}), \
             patch.object(distribution, "probe_distribution_interpreter", return_value=unarmed_probe), \
             patch.object(distribution, "distribution_framework_on_target", return_value=(True, None)), \
             patch.object(distribution, "attest_distribution_api_consumers", return_value=[]), \
             patch.object(distribution, "distribution_service_declarations", return_value=[]), \
             patch.object(distribution.distribution_user_site, "probe_distribution_user_site",
                          return_value={"site": str(site)}), \
             patch.object(distribution.distribution_user_site, "recorded_distribution_user_artifacts",
                          return_value=[]):
            result = distribution.distribute_fleet(dry_run=True, roots=[], settings=settings)
        duplicate = {row["surface"]: row for row in result["surfaces"]}.get(second, {})
        assert (duplicate.get("kind") == "duplicate_user_site"
                and duplicate.get("straggler_reason") == "was already unarmed"
                and second in result["summary"]["stragglers"]
                and second not in result["summary"]["already_unarmed_skipped"]), (
            f"duplicate_row={duplicate}; summary={result['summary']}")


def test_rollout_hook_restore_write_failure_keeps_original_bytes():
    with distribution_inventory_fixture() as (root, _state, _workspace, _settings):
        venv = rollout_proof_venv(root / "consumer", "restore-venv")
        hook = next((venv / "lib").glob("python*/site-packages")) / PROOF_HOOK_NAMES[0]
        original = hook.read_bytes()
        real_write_bytes = Path.write_bytes

        def install_leaves_hooks_untouched():
            return ("wheel-install-failed", PROOF_ARM_FAILURE_CODE)

        def partial_write_bytes(self, data):
            if data == original:
                real_write_bytes(self, data[:1])
                raise OSError("synthetic partial restore write")
            return real_write_bytes(self, data)

        with patch.object(Path, "write_bytes", partial_write_bytes):
            try:
                distribution.run_distribution_venv_install_preserving_hooks(str(venv), install_leaves_hooks_untouched)
            except OSError:
                pass
        assert hook.read_bytes() == original, f"hook_bytes={hook.read_bytes()!r}"


def test_rollout_hook_restore_covers_symlinked_site_packages():
    with distribution_inventory_fixture() as (root, _state, _workspace, _settings):
        outside = root / "outside-environment-lib"
        site = outside / "site-packages"
        site.mkdir(parents=True)
        bodies = {PROOF_HOOK_NAMES[0]: PROOF_HOOK_BODY, PROOF_HOOK_NAMES[1]: PROOF_PTH_BODY}
        for name, body in bodies.items():
            (site / name).write_text(body)
        venv = root / "linked-lib-venv"
        (venv / "lib").mkdir(parents=True)
        (venv / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}").symlink_to(
            outside, target_is_directory=True)
        before = {name: (site / name).read_bytes() for name in PROOF_HOOK_NAMES}

        def install_removes_hooks():
            for name in PROOF_HOOK_NAMES:
                (site / name).unlink()
            return ("wheel-install-failed", PROOF_ARM_FAILURE_CODE)

        result = distribution.run_distribution_venv_install_preserving_hooks(str(venv), install_removes_hooks)
        after = {name: (site / name).read_bytes() if (site / name).exists() else None
                 for name in PROOF_HOOK_NAMES}
        assert result[1] == PROOF_ARM_FAILURE_CODE and after == before, (
            f"before={before}; after={after}; result={result}")


def test_rollout_relative_gitdir_resolves_against_worktree():
    with distribution_inventory_fixture() as (root, _state, _workspace, _settings):
        repos = root / "repos"
        repos.mkdir()
        own_main, own_linked = rollout_proof_linked_tree(repos, "own-main", "own-linked")
        foreign_main, foreign_linked = rollout_proof_linked_tree(repos, "foreign-main", "foreign-linked")
        for linked, main, name in ((own_linked, own_main, "own-linked"),
                                   (foreign_linked, foreign_main, "foreign-linked")):
            relative = Path(os.path.relpath(main / ".git" / "worktrees" / name, linked))
            (linked / ".git").write_text(f"gitdir: {relative}\n")
        target = {"sha": PROOF_SHA, "version": PROOF_NEW_VERSION, "checkout": str(own_main)}
        own_python = rollout_proof_python(rollout_proof_venv(own_linked, "own-venv"))
        foreign_python = rollout_proof_python(rollout_proof_venv(foreign_linked, "foreign-venv"))
        elsewhere = root / "elsewhere"
        elsewhere.mkdir()
        previous = os.getcwd()
        os.chdir(elsewhere)
        try:
            own_git, own_error = distribution.distribution_common_git_directory(own_linked)
            foreign_git, foreign_error = distribution.distribution_common_git_directory(foreign_linked)
            own_refusal = distribution.distribution_linked_worktree_refusal(own_python, target)
            foreign_refusal = distribution.distribution_linked_worktree_refusal(foreign_python, target)
        finally:
            os.chdir(previous)
        assert (own_error is None and own_git == (own_main / ".git").resolve()
                and own_refusal == ("development_checkout", None)
                and foreign_error is None and foreign_git == (foreign_main / ".git").resolve()
                and foreign_refusal == (None, None)), (
            f"own_git={own_git}; own_error={own_error}; own_refusal={own_refusal}; "
            f"foreign_git={foreign_git}; foreign_error={foreign_error}; foreign_refusal={foreign_refusal}")


if __name__ == "__main__":
    from _pytest_fixture_bridge import run_pytest_style
    raise SystemExit(run_pytest_style(globals()))
