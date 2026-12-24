"""A live supervised consumer can use the attested promoted checkout."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-consumer-runtime-target-identity-")
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tempfile
from unittest.mock import patch

from spendguard import distribution, fleet

# The promoted checkout is the one the running interpreter's venv actually lives in. A worktree whose venv is a
# symlink to another checkout's venv runs from that other checkout, so the test file's own tree is not it.
RUNTIME_IDENTITY_TARGET = {"version": "runtime-identity-fixture", "sha": "runtime-identity-sha",
                           "checkout": str(Path(sys.prefix).resolve().parent)}
RUNTIME_IDENTITY_CHILD = '''import json, os, sys
from unittest.mock import patch
from spendguard import fleet, _version
from spendguard.manage.admission import admission_accessors
from spendguard.platform import platform_accessors
target = json.loads(sys.argv[1])
with patch.object(platform_accessors, "resolve_served_sha", return_value=dict(target, dirty=False)), patch.object(_version, "__version__", target["version"]), patch.object(admission_accessors, "resolve__disabled", return_value=False), patch.object(admission_accessors, "resolve__enforcement_armed", return_value=True):
    fleet.register_consumer(supervision_mode=fleet.SUPERVISION_LAUNCHD, supervision_ref="fixture")
print(json.dumps({"pid": os.getpid()}), flush=True)
sys.stdin.readline()
'''


def test_distribution_promoted_checkout_registered_consumer():
    with tempfile.TemporaryDirectory() as temporary:
        env = dict(os.environ, HOME=temporary, SPENDGUARD_HOME=temporary,
                   SPENDGUARD_NO_AUTOINSTALL="1", **{fleet.LAUNCHD_SERVICE_NAME_ENV: "fixture"})
        with subprocess.Popen([sys.executable, "-c", RUNTIME_IDENTITY_CHILD, json.dumps(RUNTIME_IDENTITY_TARGET)],
                              env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as child:
            try:
                pid = json.loads(child.stdout.readline())["pid"]
                python = str(Path(sys.executable).absolute())
                item = {"python": python, "venv": sys.prefix, "kind": "venv"}
                probe = dict(RUNTIME_IDENTITY_TARGET, confirmed=True, gate_enforcing=True, dirty=False,
                             metadata_version=RUNTIME_IDENTITY_TARGET["version"],
                             site_packages=[sysconfig.get_path("purelib")])
                with contextlib.ExitStack() as stack:
                    stack.enter_context(patch.object(fleet.config, "HOME", Path(temporary)))
                    stack.enter_context(patch("spendguard.platform.host_scheduler_boundary.require_host_installation_consistency"))
                    stack.enter_context(patch.object(distribution, "review_distribution_pending_restores", return_value=[]))
                    stack.enter_context(patch.object(distribution, "sweep_distribution_interpreter_retirements", return_value=[]))
                    stack.enter_context(patch.object(distribution, "resolve_distribution_target", return_value=RUNTIME_IDENTITY_TARGET))
                    stack.enter_context(patch.object(distribution, "discover_distribution_inventory", return_value=({"interpreters": [item], "gaps": []}, None)))
                    stack.enter_context(patch.object(distribution.consumer_audit, "audit_consumer_workspaces", return_value={"consumers": [], "pruned_at_depth": []}))
                    stack.enter_context(patch.object(distribution, "prepare_distribution_checkout", return_value=RUNTIME_IDENTITY_TARGET["checkout"]))
                    stack.enter_context(patch.object(distribution, "ensure_distribution_wheel"))
                    stack.enter_context(patch.object(distribution, "plan_distribution_interpreter_sources", return_value=[(python, item, {}, "development_checkout", None)]))
                    stack.enter_context(patch.object(distribution, "evaluate_distribution_preflight", return_value=(None, {"evaluated": True, "passed": True, "failures": [], "surfaces": []})))
                    stack.enter_context(patch.object(distribution, "probe_distribution_interpreter", return_value=probe))
                    stack.enter_context(patch.object(distribution, "attest_distribution_daemons", return_value=[]))
                    stack.enter_context(patch.object(distribution, "attest_distribution_host", return_value=distribution.distribution_surface_row("host", "host", True, True, probe=probe)))
                    restart = stack.enter_context(patch.object(fleet, "restart_stale", return_value={fleet.FLEET_RESTART_REQUESTED_KEY: True}))
                    result = distribution.distribute_fleet()
                row = next(row for row in result["surfaces"] if row["surface"] == f"api:{pid}")
                assert row["on_version"], row
                assert result["summary"]["converged"] and result["exit_code"] == 0, result
                # A consumer already running the target code has not converged on nothing:
                # restart is requested only for a process that has not converged.
                restart.assert_not_called()
            finally:
                child.communicate(input="\n", timeout=distribution.DISTRIBUTION_PROBE_TIMEOUT_S)

RUNTIME_IDENTITY_REFUSAL = "fixture dependency unavailable"
RUNTIME_IDENTITY_GIT_AUTHOR = "runtime identity fixture"
RUNTIME_IDENTITY_GIT_EMAIL = "runtime-identity@example.invalid"


def runtime_identity_scenario(root, scenario):
    paths = []
    for name in ("installed", "refused"):
        binary = root / name / "bin"
        binary.mkdir(parents=True)
        (binary / "python").symlink_to(Path(sys.executable).resolve())
        (binary / f"python{sys.version_info.major}.{sys.version_info.minor}").symlink_to("python")
        paths.append(binary / "python")
    alias = root / "alias"
    alias.symlink_to(root / "installed", target_is_directory=True)
    assert paths[0].resolve() == paths[1].resolve()
    installed, refused = map(str, paths)
    items = [{"python": p, "venv": str(Path(p).parent.parent), "kind": "venv"} for p in (installed, refused)]
    planned = [(p, item, {}, False, None) for p, item in zip((installed, refused), items)]
    if scenario == "checkout":
        planned[1] = (refused, items[1], {}, "development_checkout", None)
    registrations = {
        "mixed": [sys.executable, refused],
        "alias": [str(paths[0].with_name(f"python{sys.version_info.major}.{sys.version_info.minor}")), str(alias / "bin" / "python")],
        "shared": [installed, refused],
        "checkout": [refused],
    }[scenario]
    consumers = [dict(pid=os.getpid() + index, python_executable=path, classification="API",
                      liveness=fleet._FLEET_PID_VERIFIED_LIVE, identity_verified=True,
                      version=RUNTIME_IDENTITY_TARGET["version"], served_sha=RUNTIME_IDENTITY_TARGET["sha"],
                      dirty=False, gate_enforcing=True, supervision_mode=fleet.SUPERVISION_LAUNCHD,
                      supervision_ref="fixture") for index, path in enumerate(registrations)]
    if scenario == "checkout":
        checkout = paths[1].parent.parent
        (checkout / "fixture").write_text(RUNTIME_IDENTITY_GIT_AUTHOR)
        git_env = dict(os.environ, HOME=str(root), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        def checkout_git(*args):
            return subprocess.run(["git", "-C", str(checkout), *args], env=git_env,
                                  check=True, capture_output=True, text=True).stdout.strip()
        checkout_git("init", "-q")
        checkout_git("add", "fixture")
        checkout_git("-c", f"user.name={RUNTIME_IDENTITY_GIT_AUTHOR}", "-c",
                     f"user.email={RUNTIME_IDENTITY_GIT_EMAIL}", "commit", "-qm", "fixture")
        consumers[0]["served_sha"] = checkout_git("rev-parse", "HEAD")
        assert consumers[0]["served_sha"] != RUNTIME_IDENTITY_TARGET["sha"]
    probe = dict(RUNTIME_IDENTITY_TARGET, confirmed=True, gate_enforcing=True, dirty=False,
                 metadata_version=RUNTIME_IDENTITY_TARGET["version"], site_packages=[str(root / "refused-site")])
    failures = [] if scenario in ("alias", "checkout") else [{"surface": refused,
                "unprovidable_requirements": [RUNTIME_IDENTITY_REFUSAL]}]
    def preflight(_wheel, _check, _dry, _target, _policy, _wheels, _editables, _checkout, _user, _pip, sites):
        sites.update({installed: str(root / "installed-site"), refused: str(root / "refused-site")})
        return None, {"evaluated": True, "passed": not failures, "failures": failures, "surfaces": []}
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(fleet.config, "HOME", root))
        stack.enter_context(patch("spendguard.platform.host_scheduler_boundary.require_host_installation_consistency"))
        stack.enter_context(patch.object(distribution, "review_distribution_pending_restores", return_value=[]))
        stack.enter_context(patch.object(distribution, "sweep_distribution_interpreter_retirements", return_value=[]))
        stack.enter_context(patch.object(distribution, "resolve_distribution_target", return_value=RUNTIME_IDENTITY_TARGET))
        stack.enter_context(patch.object(distribution, "discover_distribution_inventory", return_value=({"interpreters": items, "gaps": []}, None)))
        stack.enter_context(patch.object(distribution.consumer_audit, "audit_consumer_workspaces", return_value={"consumers": [], "pruned_at_depth": []}))
        stack.enter_context(patch.object(distribution, "prepare_distribution_checkout", return_value=RUNTIME_IDENTITY_TARGET["checkout"]))
        stack.enter_context(patch.object(distribution, "ensure_distribution_wheel"))
        stack.enter_context(patch.object(distribution, "plan_distribution_interpreter_sources", return_value=planned))
        stack.enter_context(patch.object(distribution, "evaluate_distribution_preflight", side_effect=preflight))
        stack.enter_context(patch.object(distribution, "install_distribution_wheel_after_live_probe", return_value=("wheel-installed", 0)))
        stack.enter_context(patch.object(distribution, "probe_distribution_interpreter", return_value=probe))
        stack.enter_context(patch.object(distribution, "inspect_distribution_install", return_value={}))
        stack.enter_context(patch.object(distribution, "distribution_install_attestation", return_value=(True, None)))
        stack.enter_context(patch.object(distribution, "attest_distribution_daemons", return_value=[]))
        stack.enter_context(patch.object(distribution, "attest_distribution_host", return_value=distribution.distribution_surface_row("host", "host", True, True, probe=probe)))
        stack.enter_context(patch.object(fleet, "running_consumers", return_value=consumers))
        stack.enter_context(patch.object(fleet, "_classify_fleet_pid_identity", return_value=fleet._FLEET_PID_VERIFIED_LIVE))
        restart = stack.enter_context(patch.object(fleet, "restart_stale", return_value={fleet.FLEET_RESTART_REQUESTED_KEY: True}))
        result = distribution.distribute_fleet()
    return result, {row["surface"]: row for row in result["surfaces"]}, restart.call_args_list, [str(consumer["pid"]) for consumer in consumers]


def test_distribution_mixed_promoted_consumer_and_refusal():
    with tempfile.TemporaryDirectory() as temporary:
        result, rows, calls, consumer_ids = runtime_identity_scenario(Path(temporary), "mixed")
        assert rows[f"api:{consumer_ids[0]}"]["on_version"], result
        assert rows[str(Path(temporary) / "installed" / "bin" / "python")]["action_taken"] == "wheel-installed", result
        assert not rows[f"api:{consumer_ids[1]}"]["on_version"] and RUNTIME_IDENTITY_REFUSAL in rows[f"api:{consumer_ids[1]}"]["straggler_reason"], result
        # The converged consumer needs no restart and the refused one may not be restarted.
        assert not calls and result["exit_code"] != 0, result


def test_distribution_consumer_interpreter_aliases():
    with tempfile.TemporaryDirectory() as temporary:
        result, rows, calls, consumer_ids = runtime_identity_scenario(Path(temporary), "alias")
        assert all(rows[f"api:{pid}"]["on_version"] for pid in consumer_ids), result
        # Both aliases already run the target code, so neither is restarted.
        assert not calls, result


def test_distribution_distinct_targets_share_base_executable():
    with tempfile.TemporaryDirectory() as temporary:
        result, rows, calls, consumer_ids = runtime_identity_scenario(Path(temporary), "shared")
        assert rows[f"api:{consumer_ids[0]}"]["on_version"] and not rows[f"api:{consumer_ids[1]}"]["on_version"], result
        assert RUNTIME_IDENTITY_REFUSAL in rows[f"api:{consumer_ids[1]}"]["straggler_reason"], result
        # The converged consumer needs no restart and the refused one may not be restarted.
        assert not calls and result["exit_code"] != 0, result


def test_distribution_foreign_development_checkout_is_unproved():
    with tempfile.TemporaryDirectory() as temporary:
        result, rows, calls, consumer_ids = runtime_identity_scenario(Path(temporary), "checkout")
        assert not rows[f"api:{consumer_ids[0]}"]["on_version"] and "development checkout" in rows[f"api:{consumer_ids[0]}"]["straggler_reason"], result
        assert "target sha" in rows[f"api:{consumer_ids[0]}"]["straggler_reason"] and not calls, result


if __name__ == "__main__":
    test_distribution_promoted_checkout_registered_consumer()
    print("PASS promoted checkout registered consumer")
    test_distribution_mixed_promoted_consumer_and_refusal()
    test_distribution_consumer_interpreter_aliases()
    test_distribution_distinct_targets_share_base_executable()
    test_distribution_foreign_development_checkout_is_unproved()
