"""Offline checks for violation delivery and registry lock isolation."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-billed-violation-delivery-")
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from io import StringIO
import json
from threading import Event
from unittest.mock import patch
import builtins
from types import SimpleNamespace
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard.manage.admission import billed_ceiling_scope as ceiling
from spendguard.manage.admission import billed_ceiling_door as door
from spendguard.manage.admission import budget
from spendguard.manage.admission import budget_ledger_access
from spendguard.store import configuration, reference_data

DELIVERY_WORKERS = 2
DELIVERY_CEILING = 4
DELIVERY_BOUND = 1
DELIVERY_ACTUAL = 2


def check_billed_delivery_import_and_retention_failures():
    response = SimpleNamespace(usage=object())
    resource = SimpleNamespace(_client=SimpleNamespace(max_retries=0))
    wrapper = door.scoped_sdk_call_wrapper(lambda resource, **request: response, lambda result: (1, 1), False)
    original_import = builtins.__import__

    def fail_violation_import(name, *args, **kwargs):
        if name == "spendguard.store.configuration" and "record_billed_scope_violation" in args[2]:
            raise OSError("delivery import failed")
        return original_import(name, *args, **kwargs)

    for failure_point in ("import", "retention", "pending", "delivery"):
        manager = ceiling.billed_request_ceiling(DELIVERY_CEILING)
        scope = manager.__enter__()
        try:
            with (patch.object(door, "_scoped_sdk_provider", return_value="openai"),
                  patch.object(reference_data, "strict_request_billed_bound", return_value=DELIVERY_BOUND),
                  patch.object(reference_data, "realtime_cost", return_value=DELIVERY_ACTUAL),
                  patch.object(builtins, "__import__", side_effect=fail_violation_import if failure_point == "import" else original_import),
                  patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("sink failed")),
                  patch.object(ceiling, "_pending_billed_violations", side_effect=OSError("pending failed") if failure_point == "pending" else ceiling._pending_billed_violations),
                  patch.object(ceiling, "_record_all_billed_violations", side_effect=OSError("delivery failed") if failure_point == "delivery" else ceiling._record_all_billed_violations),
                  patch.object(ceiling, "_retain_billed_delivery_failure", side_effect=OSError("retention failed") if failure_point == "retention" else ceiling._retain_billed_delivery_failure)):
                assert wrapper(resource, model="model") is response
            assert scope.billed_ceiling_snapshot()["bound_violation_count"] == 1
            if failure_point in ("import", "pending"):
                paths = budget_ledger_access.spend_event_retry_paths()
                records = [json.loads(line) for path in paths if path.exists() for line in path.read_text().splitlines()]
                assert any(item.get("billed_violation_delivery_failure", {}).get("violation", {}).get("scope_id")
                           == scope.scope_id for item in records)
        finally:
            try:
                manager.__exit__(None, None, None)
            except ceiling.BilledBoundViolation:
                pass


def check_billed_pending_snapshot_survives_interruption():
    manager = ceiling.billed_request_ceiling(DELIVERY_CEILING)
    scope = manager.__enter__()
    token = ceiling.reserve_billed_request("interrupted", "model", DELIVERY_BOUND)
    try:
        with patch.object(ceiling, "_record_all_billed_violations", side_effect=KeyboardInterrupt):
            try:
                ceiling.settle_billed_request(token, DELIVERY_ACTUAL, outcome="usage")
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError("interrupt did not propagate")
        violation = scope.billed_ceiling_snapshot()["bound_violations"][0]
        assert violation["sequence"] == 1 and violation["scope_id"] == scope.scope_id
    finally:
        try:
            manager.__exit__(None, None, None)
        except ceiling.BilledBoundViolation:
            pass


def check_billed_delivery_failure():
    manager = ceiling.billed_request_ceiling(DELIVERY_CEILING)
    scope = manager.__enter__()
    response = SimpleNamespace(usage=object())
    resource = SimpleNamespace(_client=SimpleNamespace(max_retries=0))
    wrapper = door.scoped_sdk_call_wrapper(lambda resource, **request: response, lambda result: (1, 1), False)
    with (patch.object(door, "_scoped_sdk_provider", return_value="openai"),
          patch.object(reference_data, "strict_request_billed_bound", return_value=DELIVERY_BOUND),
          patch.object(reference_data, "realtime_cost", return_value=DELIVERY_ACTUAL),
          patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("ledger failed")),
          patch.object(budget_ledger_access, "append_admission_deadletter") as spool):
        assert wrapper(resource, model="model") is response
    failures = scope.billed_ceiling_snapshot()["violation_event_write_failures"]
    assert failures["count"] == 1 and "ledger failed" in failures["records"][0]["error"]
    assert spool.call_args.args[1]["billed_violation_delivery_failure"] == failures["records"][0]
    try:
        manager.__exit__(None, None, None)
    except ceiling.BilledBoundViolation:
        pass
    else:
        raise AssertionError("violation not raised")


def check_billed_delivery_does_not_hold_registry():
    started, release = Event(), Event()
    def blocked_event(*args, **kwargs):
        started.set()
        assert release.wait()
    def open_admit_and_close_other_scope():
        with ceiling.billed_request_ceiling(DELIVERY_CEILING):
            token = ceiling.reserve_billed_request("other", "model", DELIVERY_BOUND)
            ceiling.settle_billed_request(token, DELIVERY_BOUND, outcome="usage")
    manager = ceiling.billed_request_ceiling(DELIVERY_CEILING)
    manager.__enter__()
    token = ceiling.reserve_billed_request("blocked", "model", DELIVERY_BOUND)
    with patch.object(configuration, "record_billed_scope_violation", blocked_event):
        with ThreadPoolExecutor(max_workers=DELIVERY_WORKERS) as pool:
            future = pool.submit(ceiling.settle_billed_request, token, DELIVERY_ACTUAL, outcome="usage")
            try:
                assert started.wait(scaled_test_hang_guard_seconds())
                other = pool.submit(open_admit_and_close_other_scope)
                other.result(timeout=scaled_test_hang_guard_seconds())
            finally:
                release.set()
        future.result(timeout=scaled_test_hang_guard_seconds())
    try:
        manager.__exit__(None, None, None)
    except ceiling.BilledBoundViolation:
        pass
    else:
        raise AssertionError("violation not raised")


def check_billed_delivery_spool_failure_is_visible():
    manager = ceiling.billed_request_ceiling(DELIVERY_CEILING)
    scope = manager.__enter__()
    token = ceiling.reserve_billed_request("spool", "model", DELIVERY_BOUND)
    stderr = StringIO()
    # The accessor resolver reads this name from budget's globals.
    with (patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("ledger failed")),
          patch.object(budget, "spend_event_retry_paths", return_value=tuple(object() for _ in range(DELIVERY_WORKERS))),
          patch.object(budget_ledger_access, "append_admission_deadletter", side_effect=OSError("spool failed")) as spool,
          redirect_stderr(stderr)):
        ceiling.settle_billed_request(token, DELIVERY_ACTUAL, outcome="usage")
    failure = scope.billed_ceiling_snapshot()["violation_event_write_failures"]["records"][0]
    assert spool.call_count == DELIVERY_WORKERS and "spool failed" in stderr.getvalue()
    assert failure["violation"]["intent"] == "spool" and "ledger failed" in failure["error"]
    try:
        manager.__exit__(None, None, None)
    except ceiling.BilledBoundViolation:
        pass
    else:
        raise AssertionError("violation not raised")


def check_billed_failure_sequence_order():
    scope = ceiling.BilledCeilingState(DELIVERY_CEILING)
    scope._violation_event_write_failures.extend(
        {"violation": {"sequence": sequence}} for sequence in reversed(range(DELIVERY_WORKERS)))
    records = scope.billed_ceiling_snapshot()["violation_event_write_failures"]["records"]
    assert [item["violation"]["sequence"] for item in records] == list(range(DELIVERY_WORKERS))


if __name__ == "__main__":
    check_billed_delivery_import_and_retention_failures()
    check_billed_pending_snapshot_survives_interruption()
    check_billed_delivery_failure()
    check_billed_delivery_does_not_hold_registry()
    check_billed_delivery_spool_failure_is_visible()
    check_billed_failure_sequence_order()
    print("billed violation delivery: PASS")
