"""Rollout restart outcome: one verdict per observed process, judged after its restart.

Fails on origin/main, where distribute decided an api row from whether a restart could be
requested (so --check and apply disagreed on the same process), the post-restart confirmation
key was never filled, and no successful rollout refreshed the surface manifest cache.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-rollout-restart-outcome-", enabled=__name__ == "__main__")

import contextlib
import copy
from unittest.mock import patch

from spendguard.analyze.assurance import consumer_audit
from spendguard.platform import distribution, fleet, manifest

OUTCOME_PID = 731
OUTCOME_CREATED = 731.0
OUTCOME_VERSION = "outcome-fixture-current"
OUTCOME_SHA = "outcome-fixture-sha"
OUTCOME_OLD_SHA = "outcome-fixture-old-sha"
OUTCOME_PYTHON = "/fixture/outcome/python"
OUTCOME_LABEL = "com.fixture.outcome"
OUTCOME_TARGET = {"version": OUTCOME_VERSION, "sha": OUTCOME_SHA}


def outcome_fixture_probe():
    return {"confirmed": True, "version": OUTCOME_VERSION, "metadata_version": OUTCOME_VERSION,
            "sha": OUTCOME_SHA, "dirty": False, "gate_enforcing": True}


def outcome_fixture_consumer(*, supervised, served_sha=OUTCOME_SHA, pid=OUTCOME_PID):
    consumer = {"pid": pid, "pid_create_time": OUTCOME_CREATED, "pid_psutil_version": None,
                "served_sha": served_sha, "version": OUTCOME_VERSION, "cmdline": "outcome-fixture",
                "dirty": False, "gate_enforcing": True, "identity_verified": True,
                "liveness": fleet._FLEET_PID_VERIFIED_LIVE,
                "python_executable": OUTCOME_PYTHON}
    if supervised:
        consumer.update(supervision_mode=fleet.SUPERVISION_LAUNCHD,
                        supervision_ref=OUTCOME_LABEL, supervised=True,
                        classification="supervised")
    else:
        consumer.update(supervision_mode=None, supervision_ref=None, supervised=False,
                        classification="unsupervised")
    return consumer


def outcome_api_attestation_stack(consumer, probe, restart_result):
    """Patch every external seam of attest_distribution_api_consumers for one consumer."""
    stack = contextlib.ExitStack()
    stack.enter_context(patch.object(fleet, "running_consumers", return_value=[consumer]))
    stack.enter_context(patch.object(fleet, "_classify_fleet_pid_identity",
                                     return_value=fleet._FLEET_PID_VERIFIED_LIVE))
    restart = stack.enter_context(patch.object(fleet, "restart_stale", return_value=restart_result))
    stack.enter_context(patch.object(distribution, "probe_distribution_interpreter",
                                     return_value=probe))
    return stack, restart


def test_rollout_verdict_running_process_same_facts_check_and_apply():
    """A converged process is converged in both commands, and no restart is requested."""
    consumer = outcome_fixture_consumer(supervised=True)
    stack, restart = outcome_api_attestation_stack(consumer, outcome_fixture_probe(), {})
    with stack:
        apply_rows = distribution.attest_distribution_api_consumers(OUTCOME_TARGET, settings={})
        check_rows = distribution.attest_distribution_api_consumers(OUTCOME_TARGET, check=True, settings={})
    restart.assert_not_called()
    for rows in (apply_rows, check_rows):
        assert len(rows) == 1 and rows[0]["straggler_reason"] is None, rows
        assert rows[0]["on_version"] and rows[0]["healthy"], rows
        verdict = distribution.distribution_rollout_row_verdict(rows[0])
        assert verdict == distribution.DISTRIBUTION_ROLL_OUT_VERDICT_CONVERGED, verdict
    print("OK same verdict from same facts in check and apply")


def test_rollout_converged_process_requests_no_restart():
    """Restart is requested only for a process that has not converged."""
    consumer = outcome_fixture_consumer(supervised=True)
    stack, restart = outcome_api_attestation_stack(consumer, outcome_fixture_probe(), {})
    with stack:
        distribution.attest_distribution_api_consumers(OUTCOME_TARGET, settings={})
        restart.assert_not_called()
    stale = outcome_fixture_consumer(supervised=True, served_sha=OUTCOME_OLD_SHA)
    stack, restart = outcome_api_attestation_stack(
        stale, outcome_fixture_probe(),
        {fleet.FLEET_RESTART_REQUESTED_KEY: [{"pid": OUTCOME_PID, "launchd_label": OUTCOME_LABEL}]})
    with stack:
        rows = distribution.attest_distribution_api_consumers(OUTCOME_TARGET, settings={})
        restart.assert_called_once_with(apply=True, consumer_id=str(OUTCOME_PID),
                                        all_supervised=True, confirm=True)
    assert rows[0]["action_taken"] == "restart-requested", rows
    print("OK restart requested only for a non-converged process")


def test_rollout_supervised_service_judged_after_restart():
    """The confirmed post-restart registration, not the pre-restart snapshot, decides the row."""
    stale = outcome_fixture_consumer(supervised=True, served_sha=OUTCOME_OLD_SHA)
    successor = outcome_fixture_consumer(supervised=True, pid=OUTCOME_PID + 1)
    restart_result = {fleet.FLEET_RESTART_REQUESTED_KEY: [{"pid": OUTCOME_PID, "launchd_label": OUTCOME_LABEL}],
                      fleet.FLEET_RESTART_CONFIRMED_KEY: [
                          {"pid": OUTCOME_PID + 1, "launchd_label": OUTCOME_LABEL,
                           "target_sha": OUTCOME_SHA, "registration": successor}]}
    stack, _restart = outcome_api_attestation_stack(stale, outcome_fixture_probe(), restart_result)
    with stack:
        rows = distribution.attest_distribution_api_consumers(OUTCOME_TARGET, settings={})
    row = rows[0]
    assert row["action_taken"] == "restart-requested", row
    assert row["on_version"] and row["healthy"] and row["straggler_reason"] is None, row
    assert row["registration"]["pid"] == OUTCOME_PID + 1, row
    assert distribution.distribution_rollout_row_verdict(row) == (
        distribution.DISTRIBUTION_ROLL_OUT_VERDICT_CONVERGED)
    print("OK supervised service judged on the post-restart registration")


def test_rollout_restart_not_observed_is_named_straggler():
    """A requested restart that never reaches the target is a straggler with a named reason."""
    stale = outcome_fixture_consumer(supervised=True, served_sha=OUTCOME_OLD_SHA)
    requested_only = {fleet.FLEET_RESTART_REQUESTED_KEY: [{"pid": OUTCOME_PID, "launchd_label": OUTCOME_LABEL}]}
    stack, _restart = outcome_api_attestation_stack(copy.deepcopy(stale), outcome_fixture_probe(), requested_only)
    with stack:
        rows = distribution.attest_distribution_api_consumers(OUTCOME_TARGET, settings={})
    assert rows[0]["straggler_reason"] == (
        "supervised restart was not observed on the target version within the declared confirmation wait"), rows
    assert distribution.distribution_rollout_row_verdict(rows[0]) == (
        distribution.DISTRIBUTION_ROLL_OUT_VERDICT_STRAGGLER)
    stack, _restart = outcome_api_attestation_stack(copy.deepcopy(stale), outcome_fixture_probe(), {})
    with stack:
        rows = distribution.attest_distribution_api_consumers(OUTCOME_TARGET, settings={})
    assert rows[0]["straggler_reason"] == "required API consumer restart could not be requested", rows
    print("OK unobserved supervised restart is a named straggler")


def test_rollout_unsupervised_stale_process_named_reason_and_count():
    """One named reason and one pending listing for the process nothing supervises."""
    stale = outcome_fixture_consumer(supervised=False, served_sha=OUTCOME_OLD_SHA)
    rows_by_mode = {}
    for label, kwargs in (("apply", {}), ("check", {"check": True})):
        stack, _restart = outcome_api_attestation_stack(copy.deepcopy(stale), outcome_fixture_probe(),
                                                        {fleet.FLEET_RESTART_REQUESTED_KEY: []})
        with stack:
            rows_by_mode[label] = distribution.attest_distribution_api_consumers(
                OUTCOME_TARGET, settings={}, **kwargs)
    for rows in rows_by_mode.values():
        row = rows[0]
        assert row["straggler_reason"] == consumer_audit.CONSUMER_AUDIT_ROLL_OUT_UNSUPERVISED_STALE_REASON, row
        assert row["unsupervised_stale"] is True, row
        assert distribution.distribution_rollout_row_verdict(row) == (
            distribution.DISTRIBUTION_ROLL_OUT_VERDICT_PENDING)
    assert (distribution.distribution_rollout_row_verdict(rows_by_mode["apply"][0])
            == distribution.distribution_rollout_row_verdict(rows_by_mode["check"][0]))
    summary, exit_code = distribution.summarize_distribution_rollout(rows_by_mode["apply"], [], 0)
    assert exit_code == 0 and summary["pending"] == [
        {"pid": OUTCOME_PID, "command": "outcome-fixture"}], summary
    straggler = [distribution.distribution_surface_row("outcome-straggler", "api")]
    failed_summary, failed_exit = distribution.summarize_distribution_rollout(
        [*rows_by_mode["apply"], *straggler], [], 0)
    assert failed_exit == 1 and len(failed_summary["pending"]) == 1, failed_summary
    clean = [distribution.distribution_surface_row("outcome-clean", "api", True, True)]
    clean_summary, clean_exit = distribution.summarize_distribution_rollout(clean, [], 0)
    assert clean_exit == 0 and clean_summary["pending"] == [], clean_summary
    print("OK unsupervised stale process is pending until it ends, listed by pid and command")


def outcome_distribution_stack(*, api_rows=()):
    """Patch distribute_fleet's external seams so only the manifest refresh is observable."""
    from spendguard.platform import host_scheduler_boundary
    stack = contextlib.ExitStack()
    for owner, attribute, value in (
        (distribution, "distribution_host_pip_capability", ([distribution.sys.executable, "-m", "pip"], None)),
        (distribution, "resolve_distribution_target", OUTCOME_TARGET),
        (distribution, "distribution_policy", {}),
        (distribution.config, "consumer_audit_settings", {}),
        (distribution.consumer_audit, "audit_consumer_workspaces", {"consumers": [], "pruned_at_depth": []}),
        (distribution.setup, "discover_distribution_interpreters", {"interpreters": [], "gaps": []}),
        (distribution, "review_distribution_pending_restores", []),
        (distribution, "sweep_distribution_interpreter_retirements", []),
        (distribution.fleet, "running_consumers", []),
        (distribution, "prepare_distribution_checkout", "outcome-fixture-checkout"),
        (distribution, "ensure_distribution_wheel", "outcome-fixture-wheel"),
        (distribution, "attest_distribution_api_consumers", list(api_rows)),
        (distribution, "attest_distribution_daemons", []),
        (distribution, "attest_distribution_host",
         distribution.distribution_surface_row("host", "host", True, True)),
        (distribution.fleet, "fleet_retired_identity_count", 0),
        (host_scheduler_boundary, "require_host_installation_consistency", None),
    ):
        stack.enter_context(patch.object(owner, attribute, return_value=value))
    return stack


def test_distribution_apply_refreshes_surface_manifest_cache():
    """A successful rollout rewrites the cache through its one writer; check and dry-run never do."""
    builds = []
    with patch.object(manifest, "build_surface_manifest",
                      side_effect=lambda **kwargs: builds.append(kwargs) or {"surfaces": [], "gaps": []}):
        with outcome_distribution_stack():
            result = distribution.distribute_fleet()
        assert result["exit_code"] == 0, result["summary"]
        assert len(builds) == 1, builds
        with outcome_distribution_stack():
            check_result = distribution.distribute_fleet(check=True)
        assert len(builds) == 1, builds
        assert check_result["exit_code"] == 0, check_result["summary"]
        with outcome_distribution_stack():
            dry_result = distribution.distribute_fleet(dry_run=True)
        assert len(builds) == 1, builds
        assert dry_result["exit_code"] == 0, dry_result["summary"]
        straggler = distribution.distribution_surface_row("outcome-straggler", "api")
        with outcome_distribution_stack(api_rows=[straggler]):
            failed = distribution.distribute_fleet()
        assert failed["exit_code"] == 1, failed["summary"]
        assert len(builds) == 1, builds
    print("OK apply rewrites the surface manifest cache; check and dry-run stay read-only")


def test_distribution_manifest_cache_reason_names_remedy():
    """A stale cache row stays unreviewed and its text names the remedy command."""
    persisted = {"schema_version": manifest.MANIFEST_SCHEMA_VERSION, "writer_version": "outcome-other-writer",
                 "last_verified_at": "2026-01-01T00:00:00+00:00", "surfaces": [], "gaps": []}
    with patch.object(distribution.config, "_cfg_get", side_effect=lambda section, key, default: default):
        status = distribution.distribution_manifest_cache_status(persisted, [], {})
    assert status["authoritative"] is False
    assert status["reason_code"] == distribution.DISTRIBUTION_MANIFEST_WRITER_MISMATCH_CODE
    assert "spendguard manifest build" in status["reason"], status
    rows = [distribution.distribution_surface_row("surface-manifest", "enumeration", reason=status["reason"])]
    assert distribution.distribution_rollout_row_verdict(rows[0]) == (
        distribution.DISTRIBUTION_ROLL_OUT_VERDICT_UNREVIEWED)
    print("OK stale cache row names the remedy command and stays unreviewed")


def test_fleet_restart_confirms_supervised_consumer_within_declared_wait():
    """restart_stale(confirm=True) fills FLEET_RESTART_CONFIRMED_KEY from the live registry."""
    stale = {**outcome_fixture_consumer(supervised=True, served_sha=OUTCOME_OLD_SHA), "stale": True}
    converged = {**outcome_fixture_consumer(supervised=True, pid=OUTCOME_PID + 1), "stale": False}
    inventories = [[stale], [converged]]

    def next_inventory(**_kwargs):
        return inventories.pop(0) if inventories else [converged]

    with patch.object(fleet.platform_accessors, "resolve_green_pointer", return_value={"sha": OUTCOME_SHA}), \
         patch.object(fleet, "running_consumers", side_effect=next_inventory), \
         patch.object(fleet, "launchd_consumer_label_loaded", return_value=True), \
         patch.object(fleet, "kickstart_declared_launchd_consumer",
                      return_value={"ok": True, "detail": "fixture kickstarted"}), \
         patch.object(fleet, "fleet_control_restarts_enabled", return_value=True), \
         patch.object(fleet, "fleet_restart_confirm_timeout_s", return_value=30.0), \
         patch.object(fleet.time, "sleep") as sleep_mock:
        result = fleet.restart_stale(apply=True, confirm=True)
    assert result[fleet.FLEET_RESTART_REQUESTED_KEY], result
    confirmed = result[fleet.FLEET_RESTART_CONFIRMED_KEY]
    assert len(confirmed) == 1 and confirmed[0]["registration"] is converged, result
    assert not sleep_mock.called

    inventories[:] = [[stale]]
    with patch.object(fleet.platform_accessors, "resolve_green_pointer", return_value={"sha": OUTCOME_SHA}), \
         patch.object(fleet, "running_consumers", return_value=[stale]), \
         patch.object(fleet, "launchd_consumer_label_loaded", return_value=True), \
         patch.object(fleet, "kickstart_declared_launchd_consumer",
                      return_value={"ok": True, "detail": "fixture kickstarted"}), \
         patch.object(fleet, "fleet_control_restarts_enabled", return_value=True), \
         patch.object(fleet, "fleet_restart_confirm_timeout_s", return_value=0.0), \
         patch.object(fleet.time, "sleep") as sleep_mock:
        expired = fleet.restart_stale(apply=True, confirm=True)
    assert expired[fleet.FLEET_RESTART_REQUESTED_KEY], expired
    assert expired[fleet.FLEET_RESTART_CONFIRMED_KEY] == [], expired
    assert not sleep_mock.called
    print("OK restart confirmation observes the registry within the declared wait")


if __name__ == "__main__":
    test_rollout_verdict_running_process_same_facts_check_and_apply()
    test_rollout_converged_process_requests_no_restart()
    test_rollout_supervised_service_judged_after_restart()
    test_rollout_restart_not_observed_is_named_straggler()
    test_rollout_unsupervised_stale_process_named_reason_and_count()
    test_distribution_apply_refreshes_surface_manifest_cache()
    test_distribution_manifest_cache_reason_names_remedy()
    test_fleet_restart_confirms_supervised_consumer_within_declared_wait()
    print("OK rollout restart outcome")
