"""External interpreters resolve runtime dependencies from compatible cached wheels."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-external-wheel-cache-")

from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch

from spendguard.platform import distribution


def test_external_preflight_resolves_cache_without_host_packages():
    python = str(Path(__file__).resolve())
    wheel = Path(__file__).resolve()
    candidate = (python, {"kind": "external"}, {})
    plan = {python: {"externally_managed": False, "site": str(wheel.parent)}}
    outcome = {"surface": python, "evaluated": True, "unprovidable_requirements": []}
    with patch.object(distribution, "distribution_preflight_requirements", return_value=[]), \
         patch.object(distribution, "probe_distribution_interpreter", return_value={}), \
         patch.object(distribution, "distribution_wheel_interpreter_on_target", return_value=True), \
         patch.object(distribution, "distribution_preflight_consumer", return_value=outcome) as resolver:
        distribution.evaluate_distribution_preflight(wheel, True, False, {"version": "fixture"}, {},
                                                     [candidate], user_site_plans=plan)
    arguments = resolver.call_args
    options = arguments.args[3]
    assert "--ignore-installed" in options
    assert "--find-links" in options
    assert "--target" in options
    assert "--break-system-packages" not in options
    assert arguments.kwargs["install_arguments"] == [str(wheel)]
    assert arguments.kwargs["require_consumer_pip"]


def test_external_preflight_downloads_for_target_and_proves_staged_runtime():
    with tempfile.TemporaryDirectory() as temporary:
        wheel = Path(temporary) / "fixture.whl"
        python = str(Path(temporary) / "python")
        candidate = (python, {"kind": "external"}, {})
        plan = {python: {"externally_managed": True, "site": temporary}}
        failure = {"surface": python, "evaluated": True, "unprovidable_requirements": ["fixture"],
                   "pip": {"returncode": 1}}
        success = {"surface": python, "evaluated": True, "unprovidable_requirements": [],
                   "pip": {"returncode": 0}}
        with patch.object(distribution, "distribution_preflight_requirements", return_value=[]), \
             patch.object(distribution, "probe_distribution_interpreter", return_value={}), \
             patch.object(distribution, "distribution_preflight_consumer", side_effect=[failure, success]), \
             patch.object(distribution, "distribution_wheel_cache_path", return_value=Path(temporary) / "cache"), \
             patch.object(distribution, "distribution_config_value", return_value=temporary), \
             patch.object(distribution.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as download, \
             patch.object(distribution.distribution_user_site, "prepare_selected_distribution_user_runtime") as stage:
            _, preflight = distribution.evaluate_distribution_preflight(
                wheel, False, False, {"version": "fixture"}, {"install_timeout_s": distribution.DISTRIBUTION_INSTALL_TIMEOUT_S},
                [candidate], user_site_plans=plan)
        assert preflight["passed"], preflight
        assert download.call_args.args[0][:2] == [python, "-I"]
        assert "--only-binary=:all:" in download.call_args.args[0]
        assert stage.call_args.kwargs["python"] == python
        assert stage.call_args.kwargs["wheel_cache"] == Path(temporary) / "cache"


def test_external_preflight_names_offline_missing_wheel():
    with tempfile.TemporaryDirectory() as temporary:
        wheel = Path(temporary) / "fixture.whl"
        python = str(Path(temporary) / "python")
        candidate = (python, {"kind": "external"}, {})
        plan = {python: {"externally_managed": True, "site": temporary}}
        failure = {"surface": python, "evaluated": True, "unprovidable_requirements": ["fixture"],
                   "pip": {"returncode": 1}}
        with patch.object(distribution, "distribution_preflight_requirements", return_value=[]), \
             patch.object(distribution, "probe_distribution_interpreter", return_value={}), \
             patch.object(distribution, "distribution_preflight_consumer", return_value=failure), \
             patch.object(distribution, "distribution_wheel_cache_path", return_value=Path(temporary) / "cache"), \
             patch.object(distribution.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "offline")):
            _, preflight = distribution.evaluate_distribution_preflight(
                wheel, False, False, {"version": "fixture"}, {"install_timeout_s": distribution.DISTRIBUTION_INSTALL_TIMEOUT_S},
                [candidate], user_site_plans=plan)
        assert not preflight["passed"]
        assert preflight["failures"][0]["unprovidable_requirements"] == ["fixture"]
        assert "wheel unavailable" in preflight["failures"][0]["error"]
        assert "fixture" in preflight["failures"][0]["error"]
        assert preflight["failures"][0]["download"]["stderr"] == "offline"


def test_external_wheel_candidate_uses_private_runtime():
    python = str(Path(__file__).resolve())
    site = str(Path(__file__).parent)
    candidate = (python, {"kind": "external"}, {})
    results = {}
    with patch.object(distribution.config, "_cfg_get", return_value=1), \
         patch.object(distribution, "install_distribution_wheel_after_live_probe") as host_install, \
         patch.object(distribution, "converge_editable_dev_venv_after_live_probe",
                      return_value=("user-hook-no-pip", None, None, [])) as private_install:
        distribution.install_distribution_target_groups(
            [candidate], [], None, {}, {}, {python: {"site": site, "externally_managed": False}},
            {}, {}, Path(__file__), site, results, {}, {})
    host_install.assert_not_called()
    private_install.assert_called_once()
    assert results[python] == ("user-hook-no-pip", None)


def test_shared_external_target_holds_successful_preflight():
    site = str(Path(__file__).parent)
    passing = str(Path(site) / "passing")
    failing = str(Path(site) / "failing")
    candidates = [(python, {"kind": "external"}, {}) for python in (passing, failing)]
    plans = {python: {"site": site} for python in (passing, failing)}
    failure = {"surface": failing, "unprovidable_requirements": ["fixture"]}
    blocked = distribution.prepare_distribution_preflight_refusal(
        {"failures": [failure]}, candidates, [], {}, {}, [], plans, {})
    assert blocked[passing][0] == "preflight-held"
    assert failing in blocked[passing][1]
    assert blocked[failing][0] == "preflight-refused"


if __name__ == "__main__":
    test_external_preflight_resolves_cache_without_host_packages()
    test_external_preflight_downloads_for_target_and_proves_staged_runtime()
    test_external_preflight_names_offline_missing_wheel()
    test_external_wheel_candidate_uses_private_runtime()
    test_shared_external_target_holds_successful_preflight()
