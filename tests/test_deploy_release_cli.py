"""GUARD — the deploy/release CLI wires the green pointer correctly. `deploy` REFUSES a dirty tree (the pointer
must name only COMMITTED code) and otherwise promotes through release.promote_release; `release` renders
served-vs-green + staleness. The load-bearing logic lives in release.py (unit-tested in
test_release_green_pointer); this pins the CLI GLUE so the deploy path cannot silently stop refusing a dirty tree
or stop promoting.

Hermetic: isolated home; release.{_tracked_dirty,promote_release,release_status} stubbed; --no-gate so the real
suite never runs; stdout/stderr captured. No network, no ledger, no git writes."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-deploy-release-cli-")
import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
from unittest.mock import patch

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-deploycli-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from _script_checks import record_script_check  # noqa: E402

from spendguard import cli, release, config, fleet, platform, gate   # noqa: E402
from spendguard.interface import cli as deploy_cli_module  # noqa: E402
from spendguard.platform import distribution_daemon  # noqa: E402
from spendguard.platform import mcp_http_launchd  # noqa: E402
from spendguard.analyze.assurance.architectural_fitness import run_architectural_fitness_gate  # noqa: E402
from spendguard.manage.admission import gate as admission_gate_module  # noqa: E402

_fitness_repository = pathlib.Path(__file__).resolve().parents[1]
_fitness_result = run_architectural_fitness_gate(context={"repo_root": _fitness_repository}, invariant="complexity")
_fitness_paths = (deploy_cli_module.__file__, admission_gate_module.__file__)
_fitness_regressions = [item for item in _fitness_result.evidence
                        if any(str(pathlib.Path(path).relative_to(_fitness_repository)) in item for path in _fitness_paths)]
assert not _fitness_regressions, _fitness_regressions

_mcp_fixture = {"verified": True, "loaded_sha": "abc1234", "intended_sha": "abc1234",
                "package_owned": True, "reason": "verified"}
distribution_daemon.restart_and_verify_live_mcp = lambda **kwargs: _mcp_fixture
_mcp_service_fixture = {"package_owned": True, "listener_present": True, "label_used": "fixture"}
platform.inspect_live_mcp_service = lambda: _mcp_service_fixture
platform.restart_and_verify_live_mcp = lambda **kwargs: _mcp_fixture
_mcp_install_calls = []
mcp_http_launchd.install_mcp_http_launchd_daemon = lambda: (
    _mcp_install_calls.append(True) or {"status": "unchanged", "reason": "fixture"})

config.HOME = pathlib.Path(os.environ["SPENDGUARD_HOME"])

# The gated interpreter may import configuration before this script sets its isolated
# home. Never take the host-wide deploy lock or repair this interpreter in a CLI glue test.
@contextlib.contextmanager
def fixture_deploy_lock(_name):
    yield True


def fixture_deploy_install_alignment(_repo_root):
    return True, ""


def forbidden_deploy_installer(*_args, **_kwargs):
    raise AssertionError("CLI fixture attempted a real installer subprocess")


# All dispatches are hermetic, including those that pass the scheduler authority boundary.
from spendguard.manage.token_operations import codex_broker_owner  # noqa: E402
codex_broker_owner.install_codex_broker_owner_launchd = lambda **_kwargs: None
fleet.install_periodic_launchd_fleet_jobs = lambda **_kwargs: []
fleet.restart_stale = lambda **_kwargs: {}

config.single_instance_lock = fixture_deploy_lock
gate._stale_editable_install = lambda: (True, "fixture-code", "fixture-metadata")
deploy_cli_module._deploy_execute_subprocess = forbidden_deploy_installer
deploy_cli_module._deploy_align_active_editable_install = fixture_deploy_install_alignment
fleet.verify_and_refresh_registered_interpreters = lambda apply=True: {
    "N_total": 0, "N_updated": 0, "N_verified_fresh": 0, "failed": [], "complete": True}

distribution_invocations = []
distribution_fixture_exit_code = 0


def record_fixture_release_distribution(**options):
    """No real daemon, install or interpreter discovery may escape the CLI fixture."""
    distribution_invocations.append(options)
    stragglers = ["fixture-daemon"] if distribution_fixture_exit_code else []
    return {"surfaces": [], "summary": {"converged": 0, "total": len(stragglers),
                                           "stragglers": stragglers},
            "dry_run": options.get("dry_run", False), "exit_code": distribution_fixture_exit_code}


release.converge_deployed_release = record_fixture_release_distribution

fails = []
DIRTY_TREE_MESSAGE = (
    "deploy: the working tree has uncommitted changes to tracked files — commit first (the green pointer must name "
    "committed code), or pass --allow-dirty deliberately."
)
PROMOTED_COMMIT_MESSAGE = (
    "deploy: 🟢 promoted abc1234 (v0.10.0-1-gabc1234) → green pointer  [skipped (--no-gate)]"
)
EXPECTED_PROMOTED_GAPS_EXIT = 3
CONSUMER_GAP_MESSAGE = "deploy: promoted; armed 0; 1 consumers STILL not on latest/gated"
deploy_dispatch_transcript = []


def _run(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        rc = cli._dispatch(argv)
    output = buf.getvalue()
    deploy_dispatch_transcript.append((argv, rc, output))
    return rc, output


class PromotionRecorder:
    def __init__(self):
        self.count = 0
        self.gate = None

    def promote_release(self, **keywords):
        self.count += 1
        self.gate = keywords.get("gate")
        return {"sha": "abc1234", "short": "abc1234", "describe": "v0.10.0-1-gabc1234",
                "gate": keywords.get("gate", "")}


promotion_recorder = PromotionRecorder()

release.promote_release = promotion_recorder.promote_release

print("-- stale upstream refusal reaches the operator --")
with patch.object(release, "promote_release", side_effect=ValueError("HEAD is behind upstream fixture/main")):
    release._tracked_dirty = lambda: False
    stale_rc, stale_out = _run(["deploy", "--no-gate", "--skip-consumer-verify"])
record_script_check(fails, "deploy reports upstream refusal and exits nonzero",
                    stale_rc != 0 and "HEAD is behind upstream" in stale_out)

print("-- deploy REFUSES a dirty tree and does not promote --")
release._tracked_dirty = lambda: True
rc, out = _run(["deploy", "--no-gate", "--skip-consumer-verify"])
record_script_check(fails, "deploy on a DIRTY tree exits non-zero (refuses)", rc == 2)
record_script_check(fails, "... and does NOT promote", promotion_recorder.count == 0)
record_script_check(fails, "... telling the user to commit first", out.splitlines()[0] == DIRTY_TREE_MESSAGE)

print("\n-- deploy --no-gate on a CLEAN tree promotes exactly once --")
release._tracked_dirty = lambda: False
rc, out = _run(["deploy", "--no-gate", "--skip-consumer-verify"])
record_script_check(fails, "deploy --no-gate on a clean tree exits 0", rc == 0)
record_script_check(fails, "... promotes exactly once, through release.promote_release", promotion_recorder.count == 1)
record_script_check(fails, "... and records that the gate was skipped (--no-gate), not faked as green", "no-gate" in (promotion_recorder.gate or ""))
record_script_check(fails, "... reporting the promoted commit", PROMOTED_COMMIT_MESSAGE in out.splitlines())
record_script_check(fails, "deploy ends with force distribution attestation",
                    distribution_invocations == [{"dry_run": False}])

print("\n-- distribution attestation is the final fail-closed deployment bar --")
_mcp_fixture.update(verified=False, loaded_sha="old", reason="not reloaded")
rc, out = _run(["deploy", "--no-gate", "--skip-consumer-verify", "--no-restart", "--no-refresh"])
record_script_check(fails, "deploy rejects an MCP server still serving the old commit",
                    rc != 0 and "old" in out and "abc1234" in out)
_mcp_fixture.update(verified=True, loaded_sha="abc1234", reason="verified")
_mcp_service_fixture.update(package_owned=None, listener_present=False, label_used=None)
_mcp_fixture.update(verified=False, loaded_sha=None, reason="no listener", package_owned=None)
rc, out = _run(["deploy", "--no-gate", "--skip-consumer-verify", "--no-restart", "--no-refresh"])
record_script_check(fails, "deploy ensures an absent daemon and does not fail if no listener is present",
                    rc == 0 and "live verification skipped" in out and bool(_mcp_install_calls))
_mcp_service_fixture.update(package_owned=False, listener_present=True, label_used="foreign")
_mcp_fixture.update(verified=True, loaded_sha="abc1234", reason="verified", package_owned=False)
_before_foreign_install = len(_mcp_install_calls)
rc, out = _run(["deploy", "--no-gate", "--skip-consumer-verify", "--no-restart", "--no-refresh"])
record_script_check(fails, "deploy leaves foreign service alone and prints migration command",
                    rc == 0 and len(_mcp_install_calls) == _before_foreign_install
                    and "spendguard mcp --migrate-http --apply" in out)
_mcp_service_fixture.update(package_owned=True, listener_present=True, label_used="fixture")
_mcp_fixture.update(package_owned=True)
distribution_fixture_exit_code = 1
rc, out = _run(["deploy", "--no-gate", "--skip-consumer-verify", "--no-restart", "--no-refresh"])
record_script_check(fails, "deploy propagates a named distribution straggler",
                    rc == EXPECTED_PROMOTED_GAPS_EXIT and "fixture-daemon" in out)
distribution_fixture_exit_code = 0
rc, out = _run(["deploy", "--no-gate", "--skip-consumer-verify", "--no-restart", "--no-refresh", "--dry-run"])
record_script_check(fails, "deploy passes dry-run through to final distribution proof",
                    rc == 0 and distribution_invocations[-1] == {"dry_run": True})

print("\n-- fleet installer failures preserve completed jobs --")
_fleet_declarations = fleet.periodic_launchd_job_registry()
_fleet_labels = [job["Label"] for job in _fleet_declarations]
def fixture_partial_fleet_install(*, installed=None, **_kwargs):
    installed.append({"label": _fleet_labels[0], "kickstart_rc": 0, "path": "fixture"})
    raise RuntimeError("fixture installer failure")
with patch.object(fleet, "install_periodic_launchd_fleet_jobs", fixture_partial_fleet_install):
    _partial_stdout, _partial_stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(_partial_stdout), contextlib.redirect_stderr(_partial_stderr):
        rc = cli._dispatch(["deploy", "--no-gate", "--skip-consumer-verify", "--no-restart", "--no-refresh"])
_partial_error = _partial_stderr.getvalue()
record_script_check(fails, "partial fleet failure names only uninstalled labels and exits promoted-gap",
                    rc == EXPECTED_PROMOTED_GAPS_EXIT and "fixture installer failure" in _partial_error
                    and all(label in _partial_error for label in _fleet_labels[1:])
                    and _fleet_labels[0] not in _partial_error)
with patch.object(fleet, "install_periodic_launchd_fleet_jobs", side_effect=RuntimeError("fixture installer failure")), \
        patch.object(fleet, "periodic_launchd_job_registry", side_effect=RuntimeError("fixture registry failure")):
    try:
        rc, out = _run(["deploy", "--no-gate", "--skip-consumer-verify", "--no-restart", "--no-refresh"])
        registry_failure_reported = (rc == EXPECTED_PROMOTED_GAPS_EXIT and "unavailable" in out
                                     and "fixture registry failure" in out)
    except Exception:
        registry_failure_reported = False
record_script_check(fails, "registry failure is reported without escaping deploy", registry_failure_reported)

print("\n-- failed gate does not promote --")
_before_gate = promotion_recorder.count
with patch.object(deploy_cli_module, "_deploy_run_hermetic_gate", return_value=1):
    rc, out = _run(["deploy", "--skip-consumer-verify"])
record_script_check(fails, "failed gate exits 1 without promotion",
                    rc == 1 and promotion_recorder.count == _before_gate and "NOT promoting" in out)

print("\n-- deploy consumer verification fails closed after promotion --")
from spendguard import consumer_audit as _consumer_audit  # noqa: E402

_original_consumer_audit = _consumer_audit.audit_consumer_workspaces
_original_consumer_render = _consumer_audit.render_consumer_audit_table
_consumer_audit.audit_consumer_workspaces = lambda deployed_sha, auto_arm, dry_run: {
    "deployed_sha": deployed_sha, "armed": 0, "remaining_gaps": 1, "exit_code": 1,
    "dry_run": dry_run, "consumers": [],
}
_consumer_audit.render_consumer_audit_table = lambda _result: "fixture consumer audit"
fleet_gap_install_calls = []
def fixture_gap_fleet_install(*, installed=None, **_kwargs):
    fleet_gap_install_calls.append(True)
    jobs = [{"label": label, "kickstart_rc": 0, "path": "fixture"} for label in _fleet_labels]
    installed.extend(jobs)
    return jobs

def fixture_gap_partial_fleet_install(*, installed=None, **_kwargs):
    installed.extend({"label": label, "kickstart_rc": 0, "path": "fixture"} for label in _fleet_labels[:-1])
    raise RuntimeError("fixture installer failure")

with patch.object(fleet, "install_periodic_launchd_fleet_jobs", fixture_gap_fleet_install), \
        patch("spendguard.manage.token_operations.codex_broker_owner.install_codex_broker_owner_launchd"):
    gap_rc, gap_out = _run(["deploy", "--no-gate", "--no-restart", "--no-refresh"])
record_script_check(fails, "consumer gaps still install and report fleet jobs", fleet_gap_install_calls
                    and gap_rc == EXPECTED_PROMOTED_GAPS_EXIT and CONSUMER_GAP_MESSAGE in gap_out
                    and all(label in gap_out for label in _fleet_labels) and "fleet job — installed" in gap_out)
with patch.object(fleet, "install_periodic_launchd_fleet_jobs", fixture_gap_partial_fleet_install), \
        patch("spendguard.manage.token_operations.codex_broker_owner.install_codex_broker_owner_launchd"):
    gap_failure_rc, gap_failure_out = _run(["deploy", "--no-gate", "--no-restart", "--no-refresh"])
record_script_check(fails, "consumer gaps and partial fleet failure both reported", gap_failure_rc == EXPECTED_PROMOTED_GAPS_EXIT
                    and CONSUMER_GAP_MESSAGE in gap_failure_out and "fixture installer failure" in gap_failure_out
                    and _fleet_labels[-1] in gap_failure_out and all(label not in gap_failure_out for label in _fleet_labels[:-1]))
with patch.object(fleet, "install_periodic_launchd_fleet_jobs", side_effect=AssertionError("plist installation attempted")) as dry_installer, \
        patch("spendguard.manage.token_operations.codex_broker_owner.install_codex_broker_owner_launchd") as dry_broker:
    dry_gap_rc, dry_gap_out = _run(["deploy", "--no-gate", "--no-restart", "--no-refresh", "--dry-run"])
record_script_check(fails, "dry-run with consumer gaps previews fleet without installing plists", dry_gap_rc == EXPECTED_PROMOTED_GAPS_EXIT
                    and not dry_installer.called and not dry_broker.called and CONSUMER_GAP_MESSAGE in dry_gap_out
                    and all(label in dry_gap_out for label in _fleet_labels) and "would install" in dry_gap_out)
rc, out = _run(["deploy", "--no-gate", "--no-restart", "--no-refresh"])
record_script_check(fails, "deploy promotes but exits non-zero when consumer verification retains a gap",
   rc == EXPECTED_PROMOTED_GAPS_EXIT and PROMOTED_COMMIT_MESSAGE in out.splitlines() and CONSUMER_GAP_MESSAGE in out.splitlines())
_consumer_audit.audit_consumer_workspaces = lambda deployed_sha, auto_arm, dry_run: {
    "deployed_sha": deployed_sha, "armed": 1, "remaining_gaps": 0, "exit_code": 0,
    "dry_run": dry_run, "consumers": [],
}
rc, out = _run(["deploy", "--no-gate", "--no-restart", "--no-refresh"])
record_script_check(fails, "deploy continues after a complete consumer proof", rc == 0 and "fixture consumer audit" in out)
_consumer_audit.audit_consumer_workspaces = _original_consumer_audit
_consumer_audit.render_consumer_audit_table = _original_consumer_render

print("\n-- deploy discovers, registers, then fails closed on a stale registry escape --")
from spendguard import setup as _setup  # noqa: E402

_escape_root = pathlib.Path(tempfile.mkdtemp(prefix="spendguard-deploy-escape-"))
_registered_python = _escape_root / "registered-python"
_escaped_python = _escape_root / "escaped-python"
_registered_python.write_text("")
_escaped_python.write_text("")
with fleet._fleet_db() as _fleet_connection:
    _fleet_connection.execute(
        "INSERT OR REPLACE INTO registered_interpreters"
        "(python_executable,venv_root,first_seen,last_seen) VALUES(?,?,?,?)",
        (str(_registered_python.resolve()), str(_escape_root), "first", "last"),
    )
    _fleet_connection.commit()
_original_host_discovery = fleet.discover_host_spendguard_installations
_original_host_install = _setup.install_hook
_original_deployment_verify = fleet.verify_and_refresh_registered_interpreters
fleet.discover_host_spendguard_installations = lambda: [
    {"source": "test-host", "python_executable": str(_escaped_python.resolve())}
]


def _register_discovered_escape(user, python):
    with fleet._fleet_db() as _fleet_connection:
        _fleet_connection.execute(
            "INSERT OR REPLACE INTO registered_interpreters"
            "(python_executable,venv_root,first_seen,last_seen) VALUES(?,?,?,?)",
            (str(pathlib.Path(python).resolve()), str(_escape_root), "first", "last"),
        )
        _fleet_connection.commit()
    return 0


def _fail_stale_discovered_escape(apply):
    registered = {row["python_executable"] for row in fleet.registered_interpreters()}
    escaped = str(_escaped_python.resolve())
    failed = ([{"python_executable": escaped, "state": "editable_stale"}]
              if escaped in registered else [])
    return {"N_total": len(registered), "N_updated": 0,
            "N_verified_fresh": len(registered) - len(failed), "updated": [],
            "verified_fresh": list(registered - {escaped}), "failed": failed, "complete": not failed}


_setup.install_hook = _register_discovered_escape
fleet.verify_and_refresh_registered_interpreters = _fail_stale_discovered_escape
refused_rc, refused_out = _run(["deploy", "--no-gate", "--skip-consumer-verify", "--no-restart"])
record_script_check(fails, "deploy refuses foreign-home automatic host gate installation",
                    refused_rc == EXPECTED_PROMOTED_GAPS_EXIT and "non-canonical spendguard home" in refused_out
                    and str(_escaped_python.resolve()) not in {row["python_executable"] for row in fleet.registered_interpreters()})
with patch("spendguard.platform.host_scheduler_boundary.require_host_installation_consistency"):
    rc, out = _run(["deploy", "--no-gate", "--skip-consumer-verify", "--no-restart"])
registered_after_deploy = {row["python_executable"] for row in fleet.registered_interpreters()}
record_script_check(fails, "deploy registers a structurally discovered host escape before registered-interpreter verification",
   str(_escaped_python.resolve()) in registered_after_deploy
   and "deploy: registry — discovered=1 reconciled=1 remaining=0" in out)
record_script_check(fails, "a newly registered stale escape fails deploy closed at the registered-interpreter bar",
   rc == EXPECTED_PROMOTED_GAPS_EXIT and f"registered deployment FAILED {_escaped_python.resolve()}" in out)
# Mutation bite: removing the reconcile/install wire-in leaves the escape absent from the registry; this verifier then
# sees only the pre-registered fresh interpreter, returns complete, and both assertions above fail (deploy exits 0).
fleet.discover_host_spendguard_installations = _original_host_discovery
_setup.install_hook = _original_host_install
fleet.verify_and_refresh_registered_interpreters = _original_deployment_verify

print("\n-- release renders served / green / staleness --")
release.release_status = lambda: {"served": {"short": "aaaaaaa", "describe": "v0.10.0-9-gaaaaaaa"},
                                  "green": {"short": "bbbbbbb", "describe": "v0.10.0-9-gbbbbbbb"},
                                  "stale": True, "served_dirty": False,
                                  "pointer_path": "/x/current_release.json", "note": "STALE: a… behind b…"}
rc, out = _run(["release"])
record_script_check(fails, "release exits 0", rc == 0)
record_script_check(fails, "release shows served, green, and a STALE status", "aaaaaaa" in out and "bbbbbbb" in out and "STALE" in out)
record_script_check(fails, "release defaults to force distribution",
                    distribution_invocations[-1] == {"check": False, "dry_run": False})
distribution_fixture_exit_code = 1
rc, out = _run(["release", "--json", "--check", "--dry-run"])
release_json = json.loads(out)
record_script_check(fails, "release --check propagates nonzero final attestation in JSON",
                    rc == distribution_fixture_exit_code
                    and release_json["distribution"]["summary"]["stragglers"] == ["fixture-daemon"])
record_script_check(fails, "release --check --dry-run preserve verify-only options",
                    distribution_invocations[-1] == {"check": True, "dry_run": True})
distribution_fixture_exit_code = 0

print("\n-- deploy --help prints usage WITHOUT acquiring the lock or running the gate --")
# Regression (2026-10-10): `deploy --help` fell through the manual arg handling, took the single-instance lock, and
# ran the full gate/promote; a hung --help then held the lock and blocked real deploys. Help must short-circuit first.
from spendguard import config as _config   # noqa: E402


def _lock_must_not_be_taken(_name):
    raise AssertionError("deploy --help acquired the single-instance deploy lock — it must not")


_config.single_instance_lock = _lock_must_not_be_taken
release._tracked_dirty = lambda: True       # even a DIRTY tree must still give help (help is before the dirty check)
_before = promotion_recorder.count
try:
    rc, out = _run(["deploy", "--help"])
    _lock_ok = True
except AssertionError:
    rc, out, _lock_ok = 1, "", False
record_script_check(fails, "deploy --help never acquires the deploy lock", _lock_ok)
record_script_check(fails, "deploy --help exits 0", rc == 0)
record_script_check(fails, "deploy --help prints usage (flags shown)", "usage: spendguard deploy" in out and "--no-gate" in out and "--no-restart" in out)
record_script_check(fails, "deploy --help does NOT promote / run the gate", promotion_recorder.count == _before)

if fails:
    for arguments, exit_code, output in deploy_dispatch_transcript:
        print(f"\nCaptured dispatch {arguments!r}: exit {exit_code}\n{output}")
print(f"\n{'[FAIL]' if fails else 'OK'} test_deploy_release_cli: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
