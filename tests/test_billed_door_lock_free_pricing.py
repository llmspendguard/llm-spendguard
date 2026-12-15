"""Pricing cannot hold the billed registry lock across SDK admission."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-billed-door-lock-free-pricing-")

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.manage.admission import billed_ceiling_door, billed_ceiling_scope
from spendguard.store import reference_data

DOOR_TEST_TIMEOUT_SECONDS = 5
DOOR_TEST_CEILING = 4
DOOR_TEST_BOUND = 1
DOOR_TEST_MODEL = "offline-model"
DOOR_TEST_PROVIDER = "openai"
DOOR_TEST_WORKERS = 2
DOOR_TEST_RETRIES = 0


def verify_billed_door_pricing_releases_registry():
    pricing_entered, release_pricing = Event(), Event()
    resource = SimpleNamespace(_client=SimpleNamespace(max_retries=DOOR_TEST_RETRIES))

    def blocked_bound(*args):
        pricing_entered.set()
        release_pricing.wait()
        return DOOR_TEST_BOUND

    def concurrent_scope_activity():
        with billed_ceiling_scope.billed_request_ceiling(DOOR_TEST_CEILING):
            token = billed_ceiling_scope.reserve_billed_request("", DOOR_TEST_MODEL, DOOR_TEST_BOUND)
            billed_ceiling_scope.settle_billed_request(token, DOOR_TEST_BOUND, outcome="offline")

    door = billed_ceiling_door.scoped_sdk_call_wrapper(lambda resource, **request: request, lambda result: None, False)
    with patch.object(billed_ceiling_door, "_scoped_sdk_provider", return_value=DOOR_TEST_PROVIDER), \
         patch.object(reference_data, "strict_request_billed_bound", side_effect=blocked_bound), \
         billed_ceiling_scope.billed_request_ceiling(DOOR_TEST_CEILING):
        with ThreadPoolExecutor(max_workers=DOOR_TEST_WORKERS) as executor:
            priced_call = executor.submit(door, resource, model=DOOR_TEST_MODEL)
            assert pricing_entered.wait(DOOR_TEST_TIMEOUT_SECONDS)
            activity = executor.submit(concurrent_scope_activity)
            try:
                activity.result(timeout=DOOR_TEST_TIMEOUT_SECONDS)
            except TimeoutError as error:
                raise AssertionError("registry locked while SDK pricing blocked") from error
            finally:
                release_pricing.set()
            priced_call.result(timeout=DOOR_TEST_TIMEOUT_SECONDS)


if __name__ == "__main__":
    verify_billed_door_pricing_releases_registry()
    print("billed door lock-free pricing: PASS")
