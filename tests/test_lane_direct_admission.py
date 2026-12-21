"""Direct lane entry points must share the host-wide governor."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-direct-lane-admission-")

from types import SimpleNamespace
from unittest.mock import patch

from spendguard.manage.token_operations import delegate_router, token_operations_accessors
import spendguard.manage.token_operations as lane_surface
from spendguard.platform import lanes
from spendguard.analyze.measurement import lane_servability
from spendguard.store.reference_data import reference_data_accessors

DIRECT_LANE_TEST_NAME = "zai-coding"
DIRECT_LANE_TEST_TIMEOUT = 10


def test_direct_lane_probe_admission_and_release():
    events = []
    module = SimpleNamespace(run_prompt=lambda *args, **kwargs: events.append("call") or {"text": "ok"})
    with patch.object(lane_surface, "resolve_acquire_explicit_lane", create=True,
                      side_effect=lambda lane, timeout: events.append(("acquire", lane))), \
         patch.object(lane_surface, "resolve_release_explicit_lane", create=True,
                      side_effect=lambda lane: events.append(("release", lane))):
        lanes._run_lane_probe(DIRECT_LANE_TEST_NAME, module, DIRECT_LANE_TEST_TIMEOUT)
    assert events == [("acquire", DIRECT_LANE_TEST_NAME), "call", ("release", DIRECT_LANE_TEST_NAME)]


def test_agentic_lane_admission_and_release():
    events = []
    module = SimpleNamespace(run_prompt=lambda *args, **kwargs: events.append("call") or {"text": "ok"})
    with patch.object(token_operations_accessors, "resolve_acquire_explicit_lane", create=True,
                      side_effect=lambda lane, timeout: events.append(("acquire", lane))), \
         patch.object(token_operations_accessors, "resolve_release_explicit_lane", create=True,
                      side_effect=lambda lane: events.append(("release", lane))), \
         patch.object(delegate_router.importlib, "import_module", return_value=module), \
         patch.object(delegate_router, "_invoke_recoverable_delegate", side_effect=lambda fn, **kw: fn()), \
         patch.object(delegate_router, "_run_isolated_agentic_provider", side_effect=lambda fn, cwd: fn(cwd)):
        delegate_router._route_agentic(DIRECT_LANE_TEST_NAME, "fixture", None, DIRECT_LANE_TEST_TIMEOUT, "/tmp")
    assert events == [("acquire", DIRECT_LANE_TEST_NAME), "call", ("release", DIRECT_LANE_TEST_NAME)]


def test_reprobe_lane_admission_releases_on_failure():
    events = []
    def fail_probe(*args, **kwargs):
        events.append("call")
        raise RuntimeError("fixture failure")
    module = SimpleNamespace(run_prompt=fail_probe)
    with patch.object(lane_surface, "resolve_acquire_explicit_lane", create=True,
                      side_effect=lambda lane, timeout: events.append(("acquire", lane))), \
         patch.object(lane_surface, "resolve_release_explicit_lane", create=True,
                      side_effect=lambda lane: events.append(("release", lane))), \
         patch.object(reference_data_accessors, "resolve_lane_unserved_ids", return_value=["fixture-model"]), \
         patch.object(lane_servability, "_resolve_servability_lane_module", return_value=module):
        result = lane_servability.reprobe_rejected(DIRECT_LANE_TEST_NAME)
    assert result["still"] == ["fixture-model"]
    assert events == [("acquire", DIRECT_LANE_TEST_NAME), "call", ("release", DIRECT_LANE_TEST_NAME)]


if __name__ == "__main__":
    test_direct_lane_probe_admission_and_release()
    test_agentic_lane_admission_and_release()
    test_reprobe_lane_admission_releases_on_failure()
    print("PASS")
