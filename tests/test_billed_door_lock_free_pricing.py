"""Pricing cannot hold the billed registry lock across SDK admission."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-billed-door-lock-free-pricing-")

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.manage.admission import billed_ceiling_door, billed_ceiling_scope
from spendguard.store import reference_data

DOOR_TEST_CEILING = 4
DOOR_TEST_BOUND = 1
DOOR_TEST_MODEL = "offline-model"
DOOR_TEST_PROVIDER = "openai"
DOOR_TEST_WORKERS = 2
DOOR_TEST_RETRIES = 0


def verify_billed_door_pricing_releases_registry():
    pricing_entered, release_pricing = Event(), Event()
    scope_entered, activity_settled = Event(), Event()
    guard_seconds = scaled_test_hang_guard_seconds()
    resource = SimpleNamespace(_client=SimpleNamespace(max_retries=DOOR_TEST_RETRIES))

    def blocked_bound(*args):
        pricing_entered.set()
        assert release_pricing.wait(guard_seconds)
        return DOOR_TEST_BOUND

    def concurrent_scope_activity():
        with billed_ceiling_scope.billed_request_ceiling(DOOR_TEST_CEILING):
            scope_entered.set()
            token = billed_ceiling_scope.reserve_billed_request("", DOOR_TEST_MODEL, DOOR_TEST_BOUND)
            billed_ceiling_scope.settle_billed_request(token, DOOR_TEST_BOUND, outcome="offline")
            activity_settled.set()

    door = billed_ceiling_door.scoped_sdk_call_wrapper(lambda resource, **request: request, lambda result: None, False)
    with patch.object(billed_ceiling_door, "_scoped_sdk_provider", return_value=DOOR_TEST_PROVIDER), \
         patch.object(reference_data, "strict_request_billed_bound", side_effect=blocked_bound), \
         billed_ceiling_scope.billed_request_ceiling(DOOR_TEST_CEILING):
        with ThreadPoolExecutor(max_workers=DOOR_TEST_WORKERS) as executor:
            priced_call = executor.submit(door, resource, model=DOOR_TEST_MODEL)
            assert pricing_entered.wait(guard_seconds)
            try:
                assert billed_ceiling_scope._billed_ceiling_lock.acquire(blocking=False), \
                    "registry locked while SDK pricing blocked"
                billed_ceiling_scope._billed_ceiling_lock.release()
                activity = executor.submit(concurrent_scope_activity)
                assert scope_entered.wait(guard_seconds)
                assert activity_settled.wait(guard_seconds)
                activity.result(timeout=guard_seconds)
            finally:
                release_pricing.set()
            priced_call.result(timeout=guard_seconds)


if __name__ == "__main__":
    verify_billed_door_pricing_releases_registry()
    print("billed door lock-free pricing: PASS")
