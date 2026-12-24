"""Every failed surface survives both capstone output formats, without sampling."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-summary-completeness-")
import contextlib
import io
import json
from unittest.mock import patch

from spendguard import distribution

SUMMARY_COMPLETENESS_SURFACE_COUNT = 2048
SUMMARY_COMPLETENESS_TARGET = {"sha": "summary-fixture-sha", "version": "summary-fixture-version"}


def exercise_distribution_complete_summary_outputs():
    failed = [distribution.distribution_surface_row(f"summary-fixture:{index}", "api")
              for index in range(SUMMARY_COMPLETENESS_SURFACE_COUNT)]
    host = distribution.distribution_surface_row("host", "host", True, True)
    unprobeable = {"surface": "stdio-fixture", "kind": "declared-non-probeable", "straggler_reason": None,
                   "on_version": None, "healthy": None, "fd_ok": None, "action_taken": "none"}
    with contextlib.ExitStack() as stack:
        for owner, name, value in (
            (distribution, "resolve_distribution_target", SUMMARY_COMPLETENESS_TARGET),
            (distribution, "distribution_policy", {}),
            (distribution.config, "consumer_audit_settings", {}),
            (distribution.consumer_audit, "audit_consumer_workspaces", {"consumers": [], "pruned_at_depth": []}),
            (distribution.setup, "discover_distribution_interpreters", {"interpreters": [], "gaps": []}),
            (distribution, "attest_distribution_api_consumers", failed),
            (distribution, "attest_distribution_daemons", [unprobeable]),
            (distribution, "attest_distribution_host", host),
            (distribution.fleet, "fleet_retired_identity_count", 0),
        ):
            stack.enter_context(patch.object(owner, name, return_value=value))
        result = distribution.distribute_fleet(check=True)
        expected = [row["surface"] for row in failed]
        assert result["exit_code"] != 0
        assert result["summary"] == {"converged": 1, "total": SUMMARY_COMPLETENESS_SURFACE_COUNT + 2,
                                     "coverage_denominator": SUMMARY_COMPLETENESS_SURFACE_COUNT + 2,
                                     "stragglers": expected, "retired_dead": 0, "retired_gone": 0,
                                     "pending": [], "absent_registrations_pruned": 0,
                                     "unreviewed": [], "already_unarmed_skipped": [],
                                     "declared_non_probeable": 1, "development_checkouts": 0, "hook_free_declared": 0,
                                     "superseded_service_venvs": 0, "temporary_roots": 0,
                                     "class_paths": dict(distribution.consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS),
                                     "classification_counts": {"api": SUMMARY_COMPLETENESS_SURFACE_COUNT,
                                                               "host": 1, "declared-non-probeable": 1}}
        for arguments in (["--check", "--json"], ["--check"]):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                assert distribution.distribute_command(arguments) != 0
            rendered = output.getvalue()
            payload = json.loads(rendered) if "--json" in arguments else json.loads(rendered.splitlines()[-1])
            assert payload["summary"] == result["summary"]
            if "--json" not in arguments:
                assert len(rendered.splitlines()) == len(failed) + 5 + (2 if result["running_source_drift"] else 0)
        with patch.object(distribution, "attest_distribution_api_consumers", return_value=[]):
            declared_only = distribution.distribute_fleet(check=True)
            assert declared_only["summary"] == {
                "converged": 1, "total": 2, "coverage_denominator": 2, "stragglers": [],
                "retired_dead": 0, "retired_gone": 0, "pending": [], "absent_registrations_pruned": 0,
                "unreviewed": [], "already_unarmed_skipped": [],
                "declared_non_probeable": 1, "development_checkouts": 0,
                "hook_free_declared": 0, "superseded_service_venvs": 0, "temporary_roots": 0,
                "class_paths": dict(distribution.consumer_audit.CONSUMER_AUDIT_ROLL_OUT_CLASS_MOVE_PATHS),
                "classification_counts": {"host": 1, "declared-non-probeable": 1}}
            assert declared_only["exit_code"] == 0
        development = distribution.distribution_surface_row("development-fixture", "development_checkout", True, True)
        with patch.object(distribution, "attest_distribution_api_consumers", return_value=[development]):
            summary = distribution.distribute_fleet(check=True)["summary"]
            assert summary["development_checkouts"] == 1 and summary["converged"] == 1
            assert summary["coverage_denominator"] == 3 and not summary["stragglers"]
        with patch.object(distribution, "attest_distribution_daemons", return_value=[{**unprobeable, "straggler_reason": "stale"}]):
            stale_summary = distribution.distribute_fleet(check=True)["summary"]
            assert stale_summary["declared_non_probeable"] == 0
            assert unprobeable["surface"] in stale_summary["stragglers"]
        for missing_axis in ("on_version", "healthy", "fd_ok"):
            options = {"on_version": True, "healthy": True, "fd_ok": True}
            options[missing_axis] = False
            assert distribution.distribution_surface_row("missing-proof", "fixture", **options)["straggler_reason"]
    print("OK complete summary, both CLI formats, positive identity/health/fd proof required")


if __name__ == "__main__":
    exercise_distribution_complete_summary_outputs()


def exercise_stdio_registry_staleness():
    from spendguard import distribution_daemon as daemon

    target = {"sha": SUMMARY_COMPLETENESS_TARGET["sha"]}
    consumer = {"pid": 1, "supervision_ref": daemon.MCP_STDIO_LAUNCHD_LABEL,
                "served_sha": "obsolete-fixture-sha", "stale": True}
    with patch.object(daemon.fleet, "running_consumers", return_value=[consumer]), \
         patch.object(daemon, "prove_distribution_mcp_daemon", return_value={"straggler_reason": None}):
        rows = daemon.attest_distribution_daemons(target, check=True, settings={})
        assert rows[0]["straggler_reason"]
        consumer.update(served_sha=target["sha"], dirty=True)
        rows = daemon.attest_distribution_daemons(target, check=True, settings={})
        assert rows[0]["straggler_reason"]
        consumer.update(served_sha=None, stale=None)
        rows = daemon.attest_distribution_daemons(target, check=True, settings={})
        assert rows[0]["kind"] == "attestation" and rows[0]["straggler_reason"]


exercise_stdio_registry_staleness()
