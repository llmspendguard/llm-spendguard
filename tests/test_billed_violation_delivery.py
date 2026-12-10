"""Offline checks for violation delivery and registry lock isolation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from io import StringIO
from threading import Event
from unittest.mock import patch

from spendguard.manage.admission import billed_ceiling_scope as ceiling
from spendguard.manage.admission import budget_ledger_access
from spendguard.store import configuration

DELIVERY_WAIT_SECONDS = 5
DELIVERY_WORKERS = 2
DELIVERY_CEILING = 4
DELIVERY_BOUND = 1
DELIVERY_ACTUAL = 2


def check_billed_delivery_failure():
    manager = ceiling.billed_request_ceiling(DELIVERY_CEILING)
    scope = manager.__enter__()
    token = ceiling.reserve_billed_request("delivery", "model", DELIVERY_BOUND)
    with (patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("ledger failed")),
          patch.object(budget_ledger_access, "append_admission_deadletter") as spool):
        ceiling.settle_billed_request(token, DELIVERY_ACTUAL, outcome="usage")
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
        assert release.wait(DELIVERY_WAIT_SECONDS)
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
                assert started.wait(DELIVERY_WAIT_SECONDS)
                other = pool.submit(open_admit_and_close_other_scope)
                other.result(timeout=DELIVERY_WAIT_SECONDS)
            finally:
                release.set()
                future.result()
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
    with (patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("ledger failed")),
          patch.object(budget_ledger_access, "spend_event_retry_paths", return_value=tuple(object() for _ in range(DELIVERY_WORKERS))),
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


if __name__ == "__main__":
    check_billed_delivery_failure()
    check_billed_delivery_does_not_hold_registry()
    check_billed_delivery_spool_failure_is_visible()
    print("billed violation delivery: PASS")
