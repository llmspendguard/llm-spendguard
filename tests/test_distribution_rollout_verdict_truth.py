"""Rollout verdict truth: skips, proven-gone retirements, stragglers and unreviewed rows.

Drives the real distribute/consumer-audit verdict code over synthetic rows of every
declared class. Fails on origin/main, where deliberate skips and proven-gone rows are
reported as stragglers/unreviewed and force a permanent non-zero exit code.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-rollout-verdict-truth-", enabled=__name__ == "__main__")

import shutil
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from spendguard.analyze.assurance import consumer_audit
from spendguard.platform import distribution, setup

VERDICT_FIXTURE_SHA = "verdict-fixture-sha"
VERDICT_FIXTURE_VERSION = "0.0.0"
VERDICT_OLD_VERSION = "0.0.0-previous"
VERDICT_TARGET = {"sha": VERDICT_FIXTURE_SHA, "version": VERDICT_FIXTURE_VERSION}


def verdict_fixture_probe(*, version=VERDICT_FIXTURE_VERSION, confirmed=True, enforcing=True):
    if not confirmed:
        return {"confirmed": False, "error": "verdict fixture probe unavailable"}
    return {"confirmed": True, "version": version, "metadata_version": version,
            "sha": VERDICT_FIXTURE_SHA, "dirty": False, "gate_enforcing": enforcing}


def verdict_fixture_skip_rows():
    """Rows built by the real skipped-interpreter row builder for every deliberate-skip class."""
    policy = {}
    target = VERDICT_TARGET
    rows = [
        distribution.distribution_skipped_interpreter_row(
            "fixture-skip-hook-free", "hook_free_declared", {}, policy, target,
            action="hook-free-declared", exempt_gate=True,
            observed_probe=verdict_fixture_probe(version=VERDICT_OLD_VERSION, enforcing=False)),
        distribution.distribution_skipped_interpreter_row(
            "fixture-skip-development", "development_checkout", {}, policy, target,
            action="development_checkout",
            observed_probe=verdict_fixture_probe(version=VERDICT_OLD_VERSION)),
        distribution.distribution_skipped_interpreter_row(
            "fixture-skip-superseded", "superseded_service_venv", {}, policy, target,
            action="superseded service venv skipped", exempt_gate=True,
            observed_probe=verdict_fixture_probe(version=VERDICT_OLD_VERSION, enforcing=False)),
        # Declared short-lived (OS temporary directory): probe attrition is expected.
        distribution.distribution_skipped_interpreter_row(
            "fixture-skip-temporary", "temporary_root", {}, policy, target,
            action="temporary_root skipped",
            observed_probe=verdict_fixture_probe(confirmed=False)),
    ]
    return rows


def verdict_fixture_fleet(extra_daemon_rows=(), gaps=(), api_rows=()):
    """Patch distribution's external seams so distribute_fleet aggregates only the fixture rows."""
    import contextlib
    stack = contextlib.ExitStack()
    for owner, attribute, value in (
        (distribution, "distribution_host_pip_capability", ([sys.executable, "-m", "pip"], None)),
        (distribution, "resolve_distribution_target", VERDICT_TARGET),
        (distribution, "distribution_policy", {}),
        (distribution.config, "consumer_audit_settings", {}),
        (distribution.consumer_audit, "audit_consumer_workspaces", {"consumers": [], "pruned_at_depth": []}),
        (distribution.setup, "discover_distribution_interpreters", {"interpreters": [], "gaps": list(gaps)}),
        (distribution, "attest_distribution_api_consumers", list(api_rows)),
        (distribution, "attest_distribution_daemons", list(extra_daemon_rows)),
        (distribution, "attest_distribution_host",
         distribution.distribution_surface_row("host", "host", True, True)),
        (distribution.fleet, "fleet_retired_identity_count", 0),
    ):
        stack.enter_context(patch.object(owner, attribute, return_value=value))
    return stack


def test_rollout_verdict_clean_skips_and_proven_gone_exit_zero():
    rows = verdict_fixture_skip_rows()
    converged = distribution.distribution_surface_row(
        "fixture-consumer", "venv", True, True, probe=verdict_fixture_probe())
    with verdict_fixture_fleet(
            extra_daemon_rows=[*rows, converged],
            gaps=[{"surface": "fixture-gone-venv", "reason": "interpreter missing",
                   "interpreter_absent": True}]) as _stack:
        result = distribution.distribute_fleet(check=True)
    summary = result["summary"]
    assert result["exit_code"] == 0, result["summary"]
    assert summary["stragglers"] == [] and summary["unreviewed"] == []
    assert summary["hook_free_declared"] == 1 and summary["development_checkouts"] == 1
    assert summary["superseded_service_venvs"] == 1 and summary["temporary_roots"] == 1
    assert summary["retired_gone"] == 1 and summary["converged"] == 2
    assert summary["coverage_denominator"] == summary["total"] == 7
    by_surface = {row["surface"]: row for row in result["surfaces"]}
    # Deliberate skips keep their recorded version evidence without becoming stragglers.
    assert by_surface["fixture-skip-hook-free"]["probe"]["version"] == VERDICT_OLD_VERSION
    assert by_surface["fixture-skip-development"]["probe"]["version"] == VERDICT_OLD_VERSION
    for surface in ("fixture-skip-hook-free", "fixture-skip-development", "fixture-skip-superseded",
                    "fixture-skip-temporary"):
        verdict = distribution.distribution_rollout_row_verdict(by_surface[surface])
        assert verdict == distribution.DISTRIBUTION_ROLL_OUT_VERDICT_DELIBERATE_SKIP, (surface, verdict)


def test_rollout_verdict_real_straggler_stays_red():
    straggler = distribution.distribution_surface_row("fixture-straggler", "api")
    assert straggler["straggler_reason"]
    with verdict_fixture_fleet(api_rows=[straggler]) as _stack:
        result = distribution.distribute_fleet(check=True)
    assert result["exit_code"] != 0
    assert result["summary"]["stragglers"] == ["fixture-straggler"]
    assert result["summary"]["unreviewed"] == []


def test_rollout_verdict_undeterminable_rows_stay_unreviewed():
    unreviewed_development = distribution.distribution_skipped_interpreter_row(
        "fixture-unreviewed-development", "development_checkout", {}, {}, VERDICT_TARGET,
        action="development_checkout", observed_probe=verdict_fixture_probe(confirmed=False))
    with verdict_fixture_fleet(
            extra_daemon_rows=[unreviewed_development],
            gaps=[{"surface": "fixture-scan", "reason": "enumeration failed: fixture denied"}]) as _stack:
        result = distribution.distribute_fleet(check=True)
    summary = result["summary"]
    assert result["exit_code"] != 0
    assert sorted(summary["unreviewed"]) == ["fixture-scan", "fixture-unreviewed-development"]
    assert summary["stragglers"] == [] and summary["retired_gone"] == 0


def test_rollout_verdict_discovery_records_interpreter_absence():
    missing = str(Path(tempfile.gettempdir()) / "verdict-fixture-missing-registered-interpreter")
    settings = {"workspace_roots": [], "workspace_extra_venv_dirs": (), "consumer_audit_exempt": ()}
    with patch.object(setup._platform_accessors, "resolve_registered_interpreters",
                      return_value=[{"python_executable": missing, "venv_root": None}]), \
            patch.object(setup._platform_accessors, "resolve_discover_host_spendguard_installations",
                         return_value=[]):
        discovery = setup.discover_distribution_interpreters(roots=[], settings=settings)
    gaps = [gap for gap in discovery["gaps"] if gap["surface"].endswith("verdict-fixture-missing-registered-interpreter")]
    assert gaps and gaps[0]["interpreter_absent"] is True, discovery["gaps"]


def test_rollout_verdict_dead_api_consumer_mid_run_is_retired_not_red():
    registration = {
        "pid": 424242, "pid_create_time": 1.0, "pid_psutil_version": None,
        "version": VERDICT_OLD_VERSION, "served_sha": "verdict-stale-sha", "served_short": "stale",
        "dirty": False, "cmdline": "verdict-fixture-api", "launchd_label": None,
        "registered_ts": "fixture", "identity_verified": True,
        "liveness": distribution.fleet._FLEET_PID_VERIFIED_LIVE,
        "role": "daemon", "stale": True, "supervision_mode": None, "supervision_ref": None,
        "supervised": False, "classification": "unsupervised", "python_executable": None,
        "gate_enforcing": True, "pinned_version": None, "pin_error": None,
    }
    # The process is alive in the inventory snapshot but proven gone at row time.
    with patch.object(distribution.fleet, "running_consumers", return_value=[registration]), \
            patch.object(distribution.fleet, "_classify_fleet_pid_identity",
                         return_value=distribution.fleet._FLEET_PID_GONE), \
            patch.object(distribution, "probe_distribution_interpreter",
                         return_value=verdict_fixture_probe(confirmed=False)):
        rows = distribution.attest_distribution_api_consumers(VERDICT_TARGET, check=True, settings={})
    assert rows == [], rows


def test_rollout_verdict_deploy_remaining_gaps_share_the_rule():
    with tempfile.TemporaryDirectory(prefix="verdict-fixture-workspace-") as temporary:
        root = Path(temporary)
        gone_repo = root / "gone-consumer"
        gone_repo.mkdir()
        (gone_repo / consumer_audit.CONSUMER_AUDIT_GIT_MARKER_NAME).mkdir()
        (gone_repo / "client.py").write_text("import openai\n")
        gone_venv = gone_repo / ".venv"
        gone_venv.mkdir()
        (gone_venv / consumer_audit.CONSUMER_AUDIT_VENV_CONFIGURATION_NAME).write_text("fixture = true\n")
        settings = {"workspace_roots": (root,), "workspace_extra_venv_dirs": (),
                    "workspace_scan_depth": 2, "consumer_audit_exempt": ()}
        with patch.object(consumer_audit._execution_accessors, "resolve_call",
                          side_effect=AssertionError("model calls are forbidden here")):
            gone_result = consumer_audit.audit_consumer_workspaces(
                VERDICT_FIXTURE_SHA, settings=settings, auto_arm=False)
        gone_row = next(row for row in gone_result["consumers"] if row["venv"] is not None)
        assert gone_row["interpreter_present"] is False
        assert gone_row["rollout_verdict"] == distribution.DISTRIBUTION_ROLL_OUT_VERDICT_RETIRED_GONE
        assert gone_result["remaining_gaps"] == 0 and gone_result["exit_code"] == 0, gone_result

        # A present interpreter that cannot be confirmed stays unreviewed and red.
        (gone_venv / "bin").mkdir()
        (gone_venv / "bin" / "python").touch()
        with patch.object(consumer_audit._execution_accessors, "resolve_call",
                          side_effect=AssertionError("model calls are forbidden here")):
            unreviewed_result = consumer_audit.audit_consumer_workspaces(
                VERDICT_FIXTURE_SHA, settings=settings, auto_arm=False)
        assert unreviewed_result["remaining_gaps"] == 1 and unreviewed_result["exit_code"] == 1
        assert unreviewed_result["consumers"][0]["rollout_verdict"] == (
            distribution.DISTRIBUTION_ROLL_OUT_VERDICT_UNREVIEWED)

        # A real straggler (LLM repository without any gated venv) stays red.
        shutil.rmtree(gone_venv)
        with patch.object(consumer_audit._execution_accessors, "resolve_call",
                          side_effect=AssertionError("model calls are forbidden here")):
            straggler_result = consumer_audit.audit_consumer_workspaces(
                VERDICT_FIXTURE_SHA, settings=settings, auto_arm=False)
        assert straggler_result["consumers"][0]["rollout_verdict"] == (
            distribution.DISTRIBUTION_ROLL_OUT_VERDICT_STRAGGLER)
        assert straggler_result["remaining_gaps"] == 1 and straggler_result["exit_code"] == 1


if __name__ == "__main__":
    test_rollout_verdict_clean_skips_and_proven_gone_exit_zero()
    test_rollout_verdict_real_straggler_stays_red()
    test_rollout_verdict_undeterminable_rows_stay_unreviewed()
    test_rollout_verdict_discovery_records_interpreter_absence()
    test_rollout_verdict_dead_api_consumer_mid_run_is_retired_not_red()
    test_rollout_verdict_deploy_remaining_gaps_share_the_rule()
    print("OK rollout verdict truth")
