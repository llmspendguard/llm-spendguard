"""Pending rollout verdict for unsupervised stale processes; apply-run prune of dead registrations.

Fails on this branch's round-1 HEAD, where the unsupervised-stale mapping returned straggler
and failed the run, and no run removed registrations whose interpreter is proven absent, so
every run listed them again.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-rollout-pending-prune-", enabled=__name__ == "__main__")

import contextlib
import json
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

from spendguard.store.configuration import config
from spendguard.analyze.assurance import consumer_audit
from spendguard.platform import distribution, fleet, manifest, setup
from spendguard.platform import host_scheduler_boundary

PRUNE_TARGET = {"version": "prune-fixture-version", "sha": "prune-fixture-sha"}
PRUNE_PENDING_PID = 907


def prune_distribution_stack(inventory, api_rows=()):
    """Patch distribute_fleet's external seams; the registration store stays real."""
    stack = contextlib.ExitStack()
    for owner, attribute, value in (
        (distribution, "distribution_host_pip_capability", ([sys.executable, "-m", "pip"], None)),
        (distribution, "resolve_distribution_target", PRUNE_TARGET),
        (distribution, "distribution_policy", {}),
        (distribution.config, "consumer_audit_settings", {}),
        (distribution.consumer_audit, "audit_consumer_workspaces", {"consumers": [], "pruned_at_depth": []}),
        (distribution.setup, "discover_distribution_interpreters", inventory),
        (distribution, "review_distribution_pending_restores", []),
        (distribution.fleet, "running_consumers", []),
        (distribution, "prepare_distribution_checkout", "prune-fixture-checkout"),
        (distribution, "ensure_distribution_wheel", "prune-fixture-wheel"),
        (distribution, "attest_distribution_api_consumers", list(api_rows)),
        (distribution, "attest_distribution_daemons", []),
        (distribution, "attest_distribution_host",
         distribution.distribution_surface_row("host", "host", True, True)),
        (distribution.fleet, "fleet_retired_identity_count", 0),
        (host_scheduler_boundary, "require_host_installation_consistency", None),
        (manifest, "build_surface_manifest", {"surfaces": [], "gaps": []}),
    ):
        stack.enter_context(patch.object(owner, attribute, return_value=value))
    return stack


def test_rollout_pending_processes_listed_without_arguments():
    """A pending process is listed by pid and command name only, and never fails the run."""
    row = distribution.distribution_surface_row(
        f"api:{PRUNE_PENDING_PID}", "api", False, False,
        reason=consumer_audit.CONSUMER_AUDIT_ROLL_OUT_UNSUPERVISED_STALE_REASON,
        registration={"pid": PRUNE_PENDING_PID,
                      "cmdline": "/fixture/bin/python /fixture/private/script.py --fixture-flag"},
        unsupervised_stale=True)
    verdict = distribution.distribution_rollout_row_verdict(row)
    assert verdict == distribution.DISTRIBUTION_ROLL_OUT_VERDICT_PENDING, verdict
    summary, exit_code = distribution.summarize_distribution_rollout([row], [], 0)
    assert exit_code == 0, summary
    assert summary["pending"] == [{"pid": PRUNE_PENDING_PID, "command": "python"}], summary
    rendered = json.dumps(summary["pending"])
    assert "script.py" not in rendered and "--fixture-flag" not in rendered, rendered
    assert summary["class_paths"][distribution.DISTRIBUTION_ROLL_OUT_VERDICT_PENDING] in (
        consumer_audit.CONSUMER_AUDIT_ROLL_OUT_UNSUPERVISED_STALE_REASON)
    print("OK pending process listed by pid and command name only; run stays green")


def test_rollout_successful_apply_prunes_absent_registrations():
    """A successful apply run retires proven-absent registrations; --check stays read-only."""
    removed = Path(config.HOME) / "prune-fixture-removed-environment"
    drifted_python = str(removed / "bin" / "python")
    legacy_python = "/sg-prune-fixture-unmounted/removed/bin/python"
    home_device, _home_fsid = fleet._fleet_filesystem_identity(Path(config.HOME))
    fleet._fleet_db().close()
    with sqlite3.connect(Path(config.HOME) / "fleet.db") as connection:
        # The recorded filesystem identity no longer matches (e.g. after a remount): absence
        # is unprovable under the recorded-filesystem rule, but the interpreter file is gone.
        connection.execute(
            "INSERT INTO registered_interpreters(python_executable,venv_root,first_seen,last_seen,"
            "venv_device,venv_fsid) VALUES(?,?,?,?,?,?)",
            (drifted_python, str(removed), "prune-fixture", "prune-fixture",
             home_device, "prune-fixture-other-fsid"))
        # A legacy record outside every trusted retirement boundary, with no recorded identity.
        connection.execute(
            "INSERT INTO registered_interpreters(python_executable,venv_root,first_seen,last_seen)"
            " VALUES(?,?,?,?)",
            (legacy_python, "/sg-prune-fixture-unmounted/removed", "prune-fixture", "prune-fixture"))
    settings = {"workspace_roots": [], "workspace_extra_venv_dirs": (), "consumer_audit_exempt": (),
                "workspace_scan_depth": 1}
    with patch.object(setup._platform_accessors, "resolve_discover_host_spendguard_installations",
                      return_value=[]):
        discovery = setup.discover_distribution_interpreters(roots=[], settings=settings)
    dead = {drifted_python, legacy_python}
    dead_gaps = [gap for gap in discovery["gaps"] if gap["surface"] in dead]
    assert len(dead_gaps) == 2 and all(gap["interpreter_absent"] is True for gap in dead_gaps), discovery["gaps"]
    inventory = {"interpreters": [], "gaps": discovery["gaps"]}

    with prune_distribution_stack(inventory):
        check_result = distribution.distribute_fleet(check=True)
    assert check_result["exit_code"] == 0, check_result["summary"]
    assert check_result["summary"]["absent_registrations_pruned"] == 0, check_result["summary"]
    for surface in dead:
        gap_row = next(row for row in check_result["surfaces"] if row["surface"] == surface)
        assert gap_row["interpreter_absent"] is True, gap_row
        assert consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS["retired_gone"] in (
            gap_row["straggler_reason"]), gap_row
        assert distribution.distribution_rollout_row_verdict(gap_row) == (
            distribution.DISTRIBUTION_ROLL_OUT_VERDICT_RETIRED_GONE)
    assert dead <= {row["python_executable"] for row in fleet.registered_interpreters()}

    with prune_distribution_stack(inventory):
        apply_result = distribution.distribute_fleet()
    assert apply_result["exit_code"] == 0, apply_result["summary"]
    assert apply_result["summary"]["absent_registrations_pruned"] == 2, apply_result["summary"]
    assert not dead & {row["python_executable"] for row in fleet.registered_interpreters()}
    with sqlite3.connect(Path(config.HOME) / "fleet.db") as connection:
        audit = connection.execute(
            "SELECT identity,reason FROM fleet_retirement_audit").fetchall()
    assert sorted(audit) == sorted(
        [(surface, fleet.FLEET_RETIRED_ABSENT_REREGISTRATION_REASON) for surface in dead]), audit

    # The next run lists none: the store no longer carries the dead records, and a re-created
    # environment registers itself again through the gate's own registration path.
    assert distribution.sweep_distribution_interpreter_retirements([]) == []
    with patch.object(setup._platform_accessors, "resolve_discover_host_spendguard_installations",
                      return_value=[]):
        after = setup.discover_distribution_interpreters(roots=[], settings=settings)
    assert not [gap for gap in after["gaps"] if gap["surface"] in dead], after["gaps"]
    recreated = Path(config.HOME) / "prune-fixture-recreated-environment"
    (recreated / "bin").mkdir(parents=True)
    (recreated / "bin" / "python").touch()
    with patch.object(fleet.sys, "executable", str(recreated / "bin" / "python")), \
            patch.object(fleet.sys, "prefix", str(recreated)):
        assert fleet.register_enforcing_interpreter()
    assert str(recreated / "bin" / "python") in {
        row["python_executable"] for row in fleet.registered_interpreters()}
    print("OK successful apply prunes proven-absent registrations; check stays read-only")


def test_rollout_apply_with_straggler_still_prunes_absent_registrations():
    """Another row's verdict never decides whether a proven-absent registration is retired."""
    absent = Path(config.HOME) / "prune-fixture-absent-beside-straggler"
    present = Path(config.HOME) / "prune-fixture-present-beside-straggler"
    (present / "bin").mkdir(parents=True)
    (present / "bin" / "python").touch()
    fleet._fleet_db().close()
    with sqlite3.connect(Path(config.HOME) / "fleet.db") as connection:
        connection.executemany(
            "INSERT INTO registered_interpreters(python_executable,venv_root,first_seen,last_seen) VALUES(?,?,?,?)",
            [(str(root / "bin" / "python"), str(root), "prune-fixture", "prune-fixture")
             for root in (absent, present)])
    straggler = distribution.distribution_surface_row("prune-fixture-straggler", "api")
    with prune_distribution_stack({"interpreters": [], "gaps": []}, api_rows=[straggler]):
        result = distribution.distribute_fleet()
    assert result["exit_code"] == 1, result["summary"]
    assert result["summary"]["stragglers"] == ["prune-fixture-straggler"], result["summary"]
    assert result["summary"]["absent_registrations_pruned"] == 1, result["summary"]
    registered = {row["python_executable"] for row in fleet.registered_interpreters()}
    assert str(present / "bin" / "python") in registered, registered
    assert str(absent / "bin" / "python") not in registered, registered
    print("OK an apply with a straggler still prunes proven-absent registrations only")


def test_rollout_non_failing_classes_carry_move_paths():
    """Every class that is neither converged nor straggler nor unreviewed names its move path."""
    probe = {"confirmed": True, "version": PRUNE_TARGET["version"],
             "metadata_version": PRUNE_TARGET["version"], "sha": PRUNE_TARGET["sha"],
             "dirty": False, "gate_enforcing": True}
    rows = []
    for kind in consumer_audit.CONSUMER_AUDIT_ROLL_OUT_DELIBERATE_SKIP_KINDS:
        row = distribution.distribution_skipped_interpreter_row(
            f"prune-fixture-{kind}", kind, {}, {}, PRUNE_TARGET, action=f"{kind} skipped",
            exempt_gate=kind in ("hook_free_declared", "superseded_service_venv"),
            observed_probe=probe)
        assert row["straggler_reason"] == consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS[kind], row
        assert distribution.distribution_rollout_row_verdict(row) == (
            distribution.DISTRIBUTION_ROLL_OUT_VERDICT_DELIBERATE_SKIP), row
        rows.append(row)
    unarmed = distribution.distribution_skipped_interpreter_row(
        "prune-fixture-unarmed", "scratchpad", {}, {}, PRUNE_TARGET, action="scratchpad skipped",
        observed_probe={**probe, "gate_enforcing": False})
    assert unarmed["already_unarmed"] is True, unarmed
    assert unarmed["straggler_reason"] == (
        "was already unarmed; " + consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS["scratchpad"]), unarmed
    rows.append(unarmed)
    summary, exit_code = distribution.summarize_distribution_rollout(rows, [], 0)
    assert exit_code == 0, summary
    assert summary["already_unarmed_skipped"] == ["prune-fixture-unarmed"], summary
    for kind in consumer_audit.CONSUMER_AUDIT_ROLL_OUT_DELIBERATE_SKIP_KINDS:
        assert summary["class_paths"][kind] == (
            consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS[kind])
    assert "retired_gone" in summary["class_paths"]
    print("OK every non-failing class names the path that moves it to the new version")


if __name__ == "__main__":
    test_rollout_pending_processes_listed_without_arguments()
    test_rollout_successful_apply_prunes_absent_registrations()
    test_rollout_apply_with_straggler_still_prunes_absent_registrations()
    test_rollout_non_failing_classes_carry_move_paths()
    print("OK rollout pending verdict and absent registration prune")
