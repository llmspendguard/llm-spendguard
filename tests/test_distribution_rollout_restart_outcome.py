"""Rollout restart outcome: one verdict per observed process, judged after its restart.

Fails on origin/main, where distribute decided an api row from whether a restart could be
requested (so --check and apply disagreed on the same process), the post-restart confirmation
key was never filled, and no successful rollout refreshed the surface manifest cache.

The fake-estate cases drive the real restart, confirmation and attestation code over a fake
clock and a fake registry. They fail on a build that confirms a restart by commit alone (a
wheel install registers none), waits once per service, or rebuilds the manifest only after a
run with no straggler.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-rollout-restart-outcome-", enabled=__name__ == "__main__")

import contextlib
import copy
import hashlib
import io
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from _private_module_time import private_module_time, run_on_unrelated_thread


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
OUTCOME_OLD_VERSION = "outcome-fixture-old"
OUTCOME_WHEEL = Path("/fixture/outcome/target.whl")
OUTCOME_WHEEL_RECORD = "fixture.py,sha256=fixture,1\nfixture.dist-info/RECORD,,\n"
OUTCOME_WINDOW_S = fleet.FLEET_RESTART_CONFIRM_TIMEOUT_DEFAULT_S
OUTCOME_POLL_S = fleet.FLEET_RESTART_CONFIRM_POLL_INTERVAL_S
OUTCOME_SLOW_RETURN_S = 25.0
OUTCOME_NOT_OBSERVED_REASON = (
    "supervised restart was not observed on the target version within the declared confirmation wait")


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


class OutcomeFakeEstate:
    """A fake clock and a fake process registry behind the real restart and attestation code.

    Each service has the rows registered under its label now and the rows that appear a given
    time after launchd is asked to restart it. A kickstart ends the current processes."""

    def __init__(self):
        self.now = 0.0
        self.registry = {}
        self.returning = {}
        self.kickstarts = []
        self.gone_pids = set()
        self.installed_record = OUTCOME_WHEEL_RECORD

    def add_service(self, label, current, successor=None, returns_after=None, returns_as=None):
        self.registry[label] = [{**row, "supervision_ref": label} for row in current]
        if successor is not None:
            self.returning[label] = (returns_after, {**successor, "supervision_ref": returns_as or label})

    def advance(self, seconds):
        self.now += seconds

    def kickstart(self, label):
        self.kickstarts.append(label)
        self.registry[label] = []
        if label in self.returning:
            delay, successor = self.returning.pop(label)
            self.registry[label] = [{**successor, "appears_at": self.now + delay}]
        return {"ok": True, "detail": "fixture kickstarted"}

    def running(self, **_arguments):
        return [{key: value for key, value in row.items() if key != "appears_at"}
                for rows in self.registry.values() for row in rows
                if row.get("appears_at", self.now) <= self.now]

    def classify(self, pid, *_recorded):
        return fleet._FLEET_PID_GONE if pid in self.gone_pids else fleet._FLEET_PID_VERIFIED_LIVE

    def probe(self, python, _policy):
        """The rollout already installed the target: a wheel environment has no commit."""
        wheel = python == OUTCOME_PYTHON
        return {**outcome_fixture_probe(), "sha": None if wheel else OUTCOME_SHA,
                "installed_record": self.installed_record if wheel else None}

    @staticmethod
    def inspect(python, _policy):
        return {"install_kind": manifest.MANIFEST_WHEEL_KIND if python == OUTCOME_PYTHON
                else manifest.MANIFEST_EDITABLE_KIND, "wheel_version": OUTCOME_VERSION}

    @staticmethod
    def prove_target_wheel(target):
        content = io.BytesIO()
        with zipfile.ZipFile(content, "w") as archive:
            archive.writestr("fixture.dist-info/RECORD", OUTCOME_WHEEL_RECORD)
        identity = (str(distribution.distribution_wheel_cache_path()), target["version"], target["sha"])
        target.wheel_proofs[identity] = {
            OUTCOME_WHEEL: (content.getvalue(), hashlib.sha256(content.getvalue()).hexdigest())}
        return [OUTCOME_WHEEL]

    def patched(self, stack=None):
        stack = contextlib.ExitStack() if stack is None else stack
        for owner, attribute, replacement in (
            (fleet, "running_consumers", self.running),
            (fleet, "_classify_fleet_pid_identity", self.classify),
            (fleet, "launchd_consumer_label_loaded", lambda _label: True),
            (fleet, "kickstart_declared_launchd_consumer", self.kickstart),
            (fleet, "fleet_control_restarts_enabled", lambda: True),
            (fleet, "fleet_restart_confirm_timeout_s", lambda: OUTCOME_WINDOW_S),
            (fleet.platform_accessors, "resolve_green_pointer", lambda: {"sha": OUTCOME_SHA}),
            (distribution, "probe_distribution_interpreter", self.probe),
            (distribution, "inspect_distribution_install", self.inspect),
            (distribution, "proven_distribution_target_wheels", self.prove_target_wheel),
            # The estate starts after the installs succeeded, so no install refuses a restart.
            (distribution, "distribution_consumer_restart_refusal", lambda *_arguments: None),
        ):
            stack.enter_context(patch.object(owner, attribute, replacement))
        stack.enter_context(patch.dict(fleet.confirm_fleet_restarts.__kwdefaults__,
                                       clock=lambda: self.now, sleep=self.advance))
        return stack

    def attest(self, **arguments):
        with self.patched():
            return distribution.attest_distribution_api_consumers(
                distribution.DistributionRunWheelTarget(OUTCOME_TARGET), settings={}, **arguments)


def outcome_wheel_process(pid, version, **changes):
    """A process running from a wheel install: it registers its version and, by design, no commit."""
    return {**outcome_fixture_consumer(supervised=True, served_sha=None, pid=pid), "version": version,
            "pid_create_time": float(pid), **changes}


def outcome_editable_process(pid, served_sha, **changes):
    return {**outcome_fixture_consumer(supervised=True, served_sha=served_sha, pid=pid),
            "python_executable": "/fixture/outcome-editable/python", "pid_create_time": float(pid), **changes}


def outcome_row_verdicts(rows):
    return [distribution.distribution_rollout_row_verdict(row) for row in rows]


def assert_outcome_not_confirmed(estate, case):
    rows = estate.attest()
    assert len(rows) == 1 and rows[0]["restart"][fleet.FLEET_RESTART_CONFIRMED_KEY] == [], (case, rows)
    assert outcome_row_verdicts(rows) == [distribution.DISTRIBUTION_ROLL_OUT_VERDICT_STRAGGLER], (case, rows)
    assert OUTCOME_WINDOW_S <= estate.now <= OUTCOME_WINDOW_S + OUTCOME_POLL_S, (case, estate.now)


def test_rollout_wheel_service_confirmed_when_it_registers():
    """A wheel service that registers late in the window converges, and the wait ends there."""
    estate = OutcomeFakeEstate()
    estate.add_service(OUTCOME_LABEL, [outcome_wheel_process(OUTCOME_PID, OUTCOME_OLD_VERSION)],
                       outcome_wheel_process(OUTCOME_PID + 1, OUTCOME_VERSION), OUTCOME_SLOW_RETURN_S)
    rows = estate.attest()
    assert outcome_row_verdicts(rows) == [distribution.DISTRIBUTION_ROLL_OUT_VERDICT_CONVERGED], rows
    assert rows[0]["registration"]["pid"] == OUTCOME_PID + 1 and rows[0]["straggler_reason"] is None, rows
    assert estate.kickstarts == [OUTCOME_LABEL], estate.kickstarts
    assert OUTCOME_SLOW_RETURN_S <= estate.now <= OUTCOME_SLOW_RETURN_S + OUTCOME_POLL_S, estate.now
    print("OK wheel service confirmed when its new process registers")


def test_rollout_wheel_restart_controls_never_confirm():
    """An old version, another label, or no new process at all proves nothing about the restart."""
    for case, successor, returns_as in (
        ("new process on the old version", outcome_wheel_process(OUTCOME_PID + 1, OUTCOME_OLD_VERSION), None),
        ("new process under another label", outcome_wheel_process(OUTCOME_PID + 1, OUTCOME_VERSION),
         f"{OUTCOME_LABEL}.other"),
        ("same process, no recorded create time",
         outcome_wheel_process(OUTCOME_PID, OUTCOME_VERSION, pid_create_time=None), None),
    ):
        estate = OutcomeFakeEstate()
        estate.add_service(OUTCOME_LABEL, [outcome_wheel_process(OUTCOME_PID, OUTCOME_OLD_VERSION)], successor, 1.0,
                           returns_as)
        assert_outcome_not_confirmed(estate, case)
    print("OK wheel restart controls never confirm")


def test_rollout_same_process_on_new_registration_never_confirms():
    """The restarted process itself, re-registered with the target identity, is not a restart."""
    for case, old, reregistered in (
        ("wheel", outcome_wheel_process(OUTCOME_PID, OUTCOME_OLD_VERSION),
         outcome_wheel_process(OUTCOME_PID, OUTCOME_VERSION)),
        ("editable", outcome_editable_process(OUTCOME_PID, OUTCOME_OLD_SHA),
         outcome_editable_process(OUTCOME_PID, OUTCOME_SHA)),
    ):
        estate = OutcomeFakeEstate()
        estate.add_service(OUTCOME_LABEL, [old], reregistered, 1.0)
        assert_outcome_not_confirmed(estate, case)
    estate = OutcomeFakeEstate()
    estate.add_service(OUTCOME_LABEL, [outcome_wheel_process(OUTCOME_PID, OUTCOME_OLD_VERSION)],
                       outcome_wheel_process(OUTCOME_PID, OUTCOME_VERSION, pid_create_time=OUTCOME_CREATED + 60), 1.0)
    rows = estate.attest()
    assert outcome_row_verdicts(rows) == [distribution.DISTRIBUTION_ROLL_OUT_VERDICT_CONVERGED], rows
    print("OK the restarted process never confirms its own restart; a reused pid is a new process")


def test_rollout_restarts_share_one_confirmation_window():
    """Every restart is requested first, so several services cost one wait, not one each."""
    labels = [f"{OUTCOME_LABEL}.{index}" for index in range(3)]
    for case, returns_after, expected_wait in (("all return", 20.0, 20.0), ("none returns", None, OUTCOME_WINDOW_S)):
        estate = OutcomeFakeEstate()
        for index, label in enumerate(labels):
            pid = OUTCOME_PID + 10 * index
            estate.add_service(label, [outcome_editable_process(pid, OUTCOME_OLD_SHA)],
                               None if returns_after is None else outcome_editable_process(pid + 1, OUTCOME_SHA),
                               returns_after)
        rows = estate.attest()
        assert estate.kickstarts == labels, (case, estate.kickstarts)
        assert expected_wait <= estate.now <= expected_wait + OUTCOME_POLL_S, (case, estate.now)
        expected = (distribution.DISTRIBUTION_ROLL_OUT_VERDICT_STRAGGLER if returns_after is None
                    else distribution.DISTRIBUTION_ROLL_OUT_VERDICT_CONVERGED)
        assert outcome_row_verdicts(rows) == [expected] * len(labels), (case, rows)
        for index, row in enumerate(rows):
            requested = row["restart"][fleet.FLEET_RESTART_REQUESTED_KEY]
            assert [entry["pid"] for entry in requested] == [OUTCOME_PID + 10 * index], (case, row)
    print("OK three restarted services use one confirmation window")


def test_rollout_one_kickstart_per_supervised_label():
    """Two registrations of one service cost one restart; a second would kill the new process."""
    estate = OutcomeFakeEstate()
    estate.add_service(OUTCOME_LABEL, [outcome_wheel_process(OUTCOME_PID, OUTCOME_OLD_VERSION),
                                       outcome_wheel_process(OUTCOME_PID + 1, OUTCOME_OLD_VERSION)],
                       outcome_wheel_process(OUTCOME_PID + 2, OUTCOME_VERSION), 1.0)
    rows = estate.attest()
    assert estate.kickstarts == [OUTCOME_LABEL], estate.kickstarts
    assert outcome_row_verdicts(rows) == [distribution.DISTRIBUTION_ROLL_OUT_VERDICT_CONVERGED] * 2, rows
    print("OK one kickstart per supervised label")


def test_rollout_editable_service_confirms_by_commit_only():
    """A registered commit alone decides an editable install, even when the version matches."""
    estate = OutcomeFakeEstate()
    estate.add_service(OUTCOME_LABEL, [outcome_editable_process(OUTCOME_PID, OUTCOME_OLD_SHA)],
                       outcome_editable_process(OUTCOME_PID + 1, OUTCOME_SHA), 1.0)
    rows = estate.attest()
    assert outcome_row_verdicts(rows) == [distribution.DISTRIBUTION_ROLL_OUT_VERDICT_CONVERGED], rows
    estate = OutcomeFakeEstate()
    estate.add_service(OUTCOME_LABEL, [outcome_editable_process(OUTCOME_PID, OUTCOME_OLD_SHA)],
                       outcome_editable_process(OUTCOME_PID + 1, OUTCOME_OLD_SHA, version=OUTCOME_VERSION), 1.0)
    assert_outcome_not_confirmed(estate, "editable on another commit, same version")
    print("OK editable service confirms by commit only")


def test_rollout_confirmed_wheel_service_still_needs_installation_proof():
    """Confirmation only observes the restart: the target wheel's own files still decide the row."""
    estate = OutcomeFakeEstate()
    estate.installed_record = OUTCOME_WHEEL_RECORD.replace("sha256=fixture", "sha256=different")
    estate.add_service(OUTCOME_LABEL, [outcome_wheel_process(OUTCOME_PID, OUTCOME_OLD_VERSION)],
                       outcome_wheel_process(OUTCOME_PID + 1, OUTCOME_VERSION), 1.0)
    rows = estate.attest()
    assert rows[0]["restart"][fleet.FLEET_RESTART_CONFIRMED_KEY], rows
    assert rows[0]["straggler_reason"] == "installed RECORD differs from target wheel", rows
    assert outcome_row_verdicts(rows) == [distribution.DISTRIBUTION_ROLL_OUT_VERDICT_STRAGGLER], rows
    print("OK a confirmed wheel service still needs the installation proof")


def test_rollout_restarted_service_that_died_again_keeps_its_row():
    """A successor that is gone before its proof is a named straggler, never a missing row."""
    estate = OutcomeFakeEstate()
    estate.gone_pids.add(OUTCOME_PID + 1)
    estate.add_service(OUTCOME_LABEL, [outcome_editable_process(OUTCOME_PID, OUTCOME_OLD_SHA)],
                       outcome_editable_process(OUTCOME_PID + 1, OUTCOME_SHA), 1.0)
    rows = estate.attest()
    assert outcome_row_verdicts(rows) == [distribution.DISTRIBUTION_ROLL_OUT_VERDICT_STRAGGLER], rows
    print("OK a restarted service that died again keeps its row")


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
        restart.assert_called_once_with(apply=True, consumer_id=[str(OUTCOME_PID)],
                                        all_supervised=True, confirm=True, target_version=OUTCOME_VERSION)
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
        OUTCOME_NOT_OBSERVED_REASON), rows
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


def outcome_distribution_stack(*, api_rows=(), estate=None):
    """Patch distribute_fleet's external seams; with an estate the api rows are really attested."""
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
        if estate is None or attribute != "attest_distribution_api_consumers":
            stack.enter_context(patch.object(owner, attribute, return_value=value))
    return stack if estate is None else estate.patched(stack)


def test_rollout_apply_and_check_agree_on_restarted_wheel_services():
    """The same fake estate gets one verdict per service and one exit code from both commands."""
    estate = OutcomeFakeEstate()
    returned, left_behind = f"{OUTCOME_LABEL}.returned", f"{OUTCOME_LABEL}.left-behind"
    estate.add_service(returned, [outcome_wheel_process(OUTCOME_PID, OUTCOME_OLD_VERSION)],
                       outcome_wheel_process(OUTCOME_PID + 1, OUTCOME_VERSION), 1.0)

    def run_both_commands():
        outcomes = []
        for arguments in ({}, {"check": True}):
            with outcome_distribution_stack(estate=estate):
                result = distribution.distribute_fleet(**arguments)
            outcomes.append((result["exit_code"], {
                row["registration"]["supervision_ref"]: distribution.distribution_rollout_row_verdict(row)
                for row in result["surfaces"] if row["kind"] == "api"}))
        return outcomes

    applied, checked = run_both_commands()
    assert applied == checked == (0, {returned: distribution.DISTRIBUTION_ROLL_OUT_VERDICT_CONVERGED}), (
        applied, checked)
    estate.add_service(left_behind, [outcome_wheel_process(OUTCOME_PID + 10, OUTCOME_OLD_VERSION)],
                       outcome_wheel_process(OUTCOME_PID + 11, OUTCOME_OLD_VERSION), 1.0)
    applied, checked = run_both_commands()
    assert applied == checked == (1, {
        returned: distribution.DISTRIBUTION_ROLL_OUT_VERDICT_CONVERGED,
        left_behind: distribution.DISTRIBUTION_ROLL_OUT_VERDICT_STRAGGLER}), (applied, checked)
    assert estate.kickstarts == [returned, left_behind], estate.kickstarts
    print("OK apply and check agree on restarted wheel services")


def test_distribution_apply_refreshes_surface_manifest_cache():
    """Every apply that reached attestation rewrites the cache once; check and dry-run never do."""
    straggler = distribution.distribution_surface_row("outcome-straggler", "api")
    for case, api_rows, arguments, exit_code, expected_builds in (
        ("apply with a straggler", [straggler], {}, 1, 1),
        ("clean apply", [], {}, 0, 1),
        ("check", [], {"check": True}, 0, 0),
        ("dry run", [], {"dry_run": True}, 0, 0),
    ):
        manifest.manifest_path().unlink(missing_ok=True)
        with patch.object(manifest, "build_surface_manifest", wraps=manifest.build_surface_manifest) as build, \
                outcome_distribution_stack(api_rows=api_rows):
            result = distribution.distribute_fleet(**arguments)
        assert result["exit_code"] == exit_code, (case, result["summary"])
        assert build.call_count == expected_builds, (case, build.call_args_list)
        assert manifest.manifest_path().is_file() is bool(expected_builds), case
        if expected_builds:
            assert result["manifest_cache"]["outcome"] == "rebuilt", (case, result["manifest_cache"])
            assert result["manifest_cache"]["authoritative"] is True, (case, result["manifest_cache"])
            assert (result["manifest_cache"]["writer_version"] == distribution.SPENDGUARD_WRITER_VERSION
                    == manifest.read_surface_manifest()["writer_version"]), (case, result["manifest_cache"])
            assert "manifest/cache rebuilt writer-version=" in distribution.render_distribution_table(result), case
        else:
            assert result["manifest_cache"] is None, (case, result["manifest_cache"])
    print("OK apply rewrites the surface manifest cache whatever its verdict; check and dry-run stay read-only")


def test_distribution_manifest_rebuild_failure_is_unreviewed():
    """A failed rebuild is an unreviewed row and the report's manifest record names the reason."""
    straggler = distribution.distribution_surface_row("outcome-straggler", "api")
    for api_rows in ([straggler], []):
        with patch.object(manifest, "build_surface_manifest", side_effect=OSError("fixture disk full")) as build, \
                outcome_distribution_stack(api_rows=api_rows):
            result = distribution.distribute_fleet()
        assert build.call_count == 1 and result["exit_code"] == 1, result["summary"]
        assert result["summary"]["unreviewed"] == ["surface-manifest"], result["summary"]
        assert result["summary"]["stragglers"] == [row["surface"] for row in api_rows], result["summary"]
        assert result["manifest_cache"]["outcome"] == "failed", result["manifest_cache"]
        assert "fixture disk full" in result["manifest_cache"]["reason"], result["manifest_cache"]
    print("OK a failed manifest rebuild is unreviewed and named in the report")


def test_distribution_apply_that_never_attested_leaves_the_manifest():
    """With no target there is no attestation, so neither stored inventory is rewritten."""
    with patch.object(manifest, "build_surface_manifest") as build, outcome_distribution_stack(), \
            patch.object(distribution, "resolve_distribution_target", side_effect=ValueError("fixture no target")), \
            patch.object(distribution, "prune_distribution_absent_interpreter_registrations") as prune:
        result = distribution.distribute_fleet()
    assert result["exit_code"] == 1 and result["manifest_cache"] is None, result
    build.assert_not_called()
    prune.assert_not_called()
    print("OK an apply that never attested leaves the stored inventories alone")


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
    confirm_wait = Mock()

    def next_inventory(**_kwargs):
        run_on_unrelated_thread("sleep", 0)
        return inventories.pop(0) if inventories else [converged]

    with patch.object(fleet.platform_accessors, "resolve_green_pointer", return_value={"sha": OUTCOME_SHA}), \
         patch.object(fleet, "running_consumers", side_effect=next_inventory), \
         patch.object(fleet, "launchd_consumer_label_loaded", return_value=True), \
         patch.object(fleet, "kickstart_declared_launchd_consumer",
                      return_value={"ok": True, "detail": "fixture kickstarted"}), \
         patch.object(fleet, "fleet_control_restarts_enabled", return_value=True), \
         patch.object(fleet, "fleet_restart_confirm_timeout_s", return_value=30.0), \
         patch.object(fleet, "time", private_module_time(fleet, sleep=confirm_wait)):
        result = fleet.restart_stale(apply=True, confirm=True)
    assert result[fleet.FLEET_RESTART_REQUESTED_KEY], result
    confirmed = result[fleet.FLEET_RESTART_CONFIRMED_KEY]
    assert len(confirmed) == 1 and confirmed[0]["registration"] is converged, result
    confirm_wait.assert_not_called()

    inventories[:] = [[stale]]
    with patch.object(fleet.platform_accessors, "resolve_green_pointer", return_value={"sha": OUTCOME_SHA}), \
         patch.object(fleet, "running_consumers", return_value=[stale]), \
         patch.object(fleet, "launchd_consumer_label_loaded", return_value=True), \
         patch.object(fleet, "kickstart_declared_launchd_consumer",
                      return_value={"ok": True, "detail": "fixture kickstarted"}), \
         patch.object(fleet, "fleet_control_restarts_enabled", return_value=True), \
         patch.object(fleet, "fleet_restart_confirm_timeout_s", return_value=0.0), \
         patch.object(fleet, "time", private_module_time(fleet, sleep=confirm_wait)):
        expired = fleet.restart_stale(apply=True, confirm=True)
    assert expired[fleet.FLEET_RESTART_REQUESTED_KEY], expired
    assert expired[fleet.FLEET_RESTART_CONFIRMED_KEY] == [], expired
    confirm_wait.assert_not_called()
    print("OK restart confirmation observes the registry within the declared wait")


if __name__ == "__main__":
    test_rollout_wheel_service_confirmed_when_it_registers()
    test_rollout_wheel_restart_controls_never_confirm()
    test_rollout_same_process_on_new_registration_never_confirms()
    test_rollout_restarts_share_one_confirmation_window()
    test_rollout_one_kickstart_per_supervised_label()
    test_rollout_editable_service_confirms_by_commit_only()
    test_rollout_confirmed_wheel_service_still_needs_installation_proof()
    test_rollout_restarted_service_that_died_again_keeps_its_row()
    test_rollout_apply_and_check_agree_on_restarted_wheel_services()
    test_distribution_manifest_rebuild_failure_is_unreviewed()
    test_distribution_apply_that_never_attested_leaves_the_manifest()
    test_rollout_verdict_running_process_same_facts_check_and_apply()
    test_rollout_converged_process_requests_no_restart()
    test_rollout_supervised_service_judged_after_restart()
    test_rollout_restart_not_observed_is_named_straggler()
    test_rollout_unsupervised_stale_process_named_reason_and_count()
    test_distribution_apply_refreshes_surface_manifest_cache()
    test_distribution_manifest_cache_reason_names_remedy()
    test_fleet_restart_confirms_supervised_consumer_within_declared_wait()
    print("OK rollout restart outcome")
