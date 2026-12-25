"""Offline API consumer attestation: red before repaired green, with check removal."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-distribution-api-")
import ast
import copy
import hashlib
import inspect
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

from spendguard import distribution as distribution_api
from spendguard import fleet

API_FIXTURE_PID = 321
API_FIXTURE_CREATED = 123.0
API_FIXTURE_VERSION = "api-fixture-current"
API_FIXTURE_SHA = "api-fixture-current-sha"
API_FIXTURE_OLD = "api-fixture-old"
API_FIXTURE_PYTHON = "/fixture/api/python"
API_FIXTURE_OWNER = "fixture.api.owner"
API_FIXTURE_RECORD_PATH = "fixture.dist-info/RECORD"
API_FIXTURE_RECORD = "fixture.py,sha256=fixture,1\nfixture.dist-info/RECORD,,\n"


def exercise_distribution_api_red_green():
    target = {"version": API_FIXTURE_VERSION, "sha": API_FIXTURE_SHA}
    clean = {"pid": API_FIXTURE_PID, "pid_create_time": API_FIXTURE_CREATED,
             "served_sha": API_FIXTURE_SHA, "version": API_FIXTURE_VERSION,
             "dirty": False, "gate_enforcing": True, "identity_verified": True, "liveness": fleet._FLEET_PID_VERIFIED_LIVE,
             "python_executable": API_FIXTURE_PYTHON, "supervision_ref": API_FIXTURE_OWNER}
    clean_probe = {"confirmed": True, "version": API_FIXTURE_VERSION, "metadata_version": API_FIXTURE_VERSION,
                   "sha": API_FIXTURE_SHA, "dirty": False, "gate_enforcing": True}
    state = {"consumer": copy.deepcopy(clean), "probe": copy.deepcopy(clean_probe),
             "identity": fleet._FLEET_PID_VERIFIED_LIVE}

    def repair_api_fixture_registration(**arguments):
        # distribute asks restart_stale to observe the outcome within the declared confirmation
        # wait; the mock confirms nothing, so the row is judged on the pre-restart observation.
        assert arguments == {"apply": True, "consumer_id": [str(API_FIXTURE_PID)],
                             "all_supervised": True, "confirm": True, "target_version": API_FIXTURE_VERSION}
        state.update(consumer=copy.deepcopy(clean), probe=copy.deepcopy(clean_probe), identity=fleet._FLEET_PID_VERIFIED_LIVE)
        return {fleet.FLEET_RESTART_REQUESTED_KEY: [{"pid": API_FIXTURE_PID}]}

    mutations = (
        ("on_version", lambda: state["consumer"].update(served_sha=API_FIXTURE_OLD)),
        ("on_version", lambda: state["probe"].update(metadata_version=API_FIXTURE_OLD)),
        ("healthy", lambda: state.update(identity=fleet._FLEET_PID_UNVERIFIABLE)),
        ("healthy", lambda: state["consumer"].update(dirty=True)),
    )
    with patch.object(fleet, "running_consumers", side_effect=lambda **kwargs: [state["consumer"]]), \
         patch.object(fleet, "_classify_fleet_pid_identity", side_effect=lambda *args: state["identity"]), \
         patch.object(fleet, "restart_stale", side_effect=repair_api_fixture_registration) as restart, \
         patch.object(distribution_api, "probe_distribution_interpreter", side_effect=lambda *args: state["probe"]):
        for axis, mutate in mutations:
            mutate()
            red = distribution_api.attest_distribution_api_consumers(target, check=True, settings={})
            assert red[0]["surface"] == f"api:{API_FIXTURE_PID}" and red[0]["straggler_reason"]
            restart.assert_not_called()
            requested = distribution_api.attest_distribution_api_consumers(target, settings={})
            assert requested[0]["action_taken"] == "restart-requested"
            green = distribution_api.attest_distribution_api_consumers(target, check=True, settings={})
            assert not green[0]["straggler_reason"]
            restart.reset_mock()
            mutate()
            tree = ast.parse(inspect.getsource(distribution_api.observe_distribution_api_consumer))
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign) and any(isinstance(name, ast.Name) and name.id == axis for name in node.targets):
                    node.value = ast.Constant(True)
            namespace = dict(vars(distribution_api))
            namespace["__name__"] = distribution_api.__name__
            exec(compile(ast.fix_missing_locations(tree), __file__, "exec"), namespace)
            with patch.object(distribution_api, "observe_distribution_api_consumer",
                              namespace["observe_distribution_api_consumer"]):
                mutant_rows = distribution_api.attest_distribution_api_consumers(target, check=True, settings={})
            assert not mutant_rows[0]["straggler_reason"], "removed check must break the red assertion"
            repair_api_fixture_registration(apply=True, consumer_id=[str(API_FIXTURE_PID)],
                                            all_supervised=True, confirm=True, target_version=API_FIXTURE_VERSION)
        with patch.object(fleet, "restart_stale", return_value={}):
            # A restart is required only for a non-converged process; an empty restart result
            # then names the refusal instead of the pre-restart verdict silently converging.
            state["consumer"]["served_sha"] = API_FIXTURE_OLD
            assert distribution_api.attest_distribution_api_consumers(target, settings={})[0]["straggler_reason"]
        state["consumer"]["liveness"] = fleet._FLEET_PID_GONE
        assert distribution_api.attest_distribution_api_consumers(target, check=True, settings={}) == []
        state["consumer"] = {**clean, "cmdline": "spendguard mcp"}
        assert distribution_api.attest_distribution_api_consumers(target, check=True, settings={}) == []
    print("[OK] API frozen SHA, metadata, identity and dirty red→restart→green; removed checks break red; dead/MCP excluded")


def exercise_distribution_wheel_consumer_identity():
    """A wheel-backed importer has a frozen version, but intentionally no Git SHA."""
    from spendguard.platform import manifest
    target = distribution_api.DistributionRunWheelTarget({"version": API_FIXTURE_VERSION, "sha": API_FIXTURE_SHA})
    consumer = {"pid": API_FIXTURE_PID, "pid_create_time": API_FIXTURE_CREATED,
                "served_sha": None, "version": API_FIXTURE_VERSION, "dirty": False,
                "gate_enforcing": True, "identity_verified": True,
                "liveness": fleet._FLEET_PID_VERIFIED_LIVE, "python_executable": API_FIXTURE_PYTHON}
    probe = {"confirmed": True, "version": API_FIXTURE_VERSION, "metadata_version": API_FIXTURE_VERSION,
             "sha": None, "dirty": True, "gate_enforcing": True}
    install = {"install_kind": manifest.MANIFEST_WHEEL_KIND, "wheel_version": API_FIXTURE_VERSION}
    with tempfile.TemporaryDirectory() as root, \
         patch.object(fleet, "running_consumers", return_value=[consumer]), \
         patch.object(fleet, "_classify_fleet_pid_identity", return_value=fleet._FLEET_PID_VERIFIED_LIVE), \
         patch.object(distribution_api, "probe_distribution_interpreter", return_value=probe), \
         patch.object(distribution_api, "inspect_distribution_install", return_value=install):
        wheel = Path(root) / "fixture.whl"
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr(API_FIXTURE_RECORD_PATH, API_FIXTURE_RECORD)
        identity = (str(distribution_api.distribution_wheel_cache_path()), target["version"], target["sha"])
        wheel_content = wheel.read_bytes()
        target.wheel_proofs[identity] = {wheel: (wheel_content, hashlib.sha256(wheel_content).hexdigest())}
        probe["installed_record"] = API_FIXTURE_RECORD + "fixture.dist-info/INSTALLER,sha256=installer,1\n"
        with patch.object(distribution_api, "proven_distribution_target_wheels", return_value=[wheel]):
            assert not distribution_api.attest_distribution_api_consumers(target, check=True, settings={})[0]["straggler_reason"]
            probe["installed_record"] = API_FIXTURE_RECORD.replace("sha256=fixture", "sha256=different")
            assert distribution_api.attest_distribution_api_consumers(target, check=True, settings={})[0]["straggler_reason"] == "installed RECORD differs from target wheel"
            probe["installed_record"] = None
            assert "UNREVIEWED" in distribution_api.attest_distribution_api_consumers(target, check=True, settings={})[0]["straggler_reason"]
            probe["installed_record"] = API_FIXTURE_RECORD
        consumer["version"] = API_FIXTURE_OLD
        assert distribution_api.attest_distribution_api_consumers(target, check=True, settings={})[0]["straggler_reason"]
        consumer["version"] = API_FIXTURE_VERSION
        install["install_kind"] = manifest.MANIFEST_EDITABLE_KIND
        assert distribution_api.attest_distribution_api_consumers(target, check=True, settings={})[0]["straggler_reason"]
        install["install_kind"] = manifest.MANIFEST_WHEEL_KIND
        probe["metadata_version"] = API_FIXTURE_OLD
        assert distribution_api.attest_distribution_api_consumers(target, check=True, settings={})[0]["straggler_reason"]
    print("[OK] wheel consumer version and installed wheel identity required")


if __name__ == "__main__":
    exercise_distribution_api_red_green()
    exercise_distribution_wheel_consumer_identity()
