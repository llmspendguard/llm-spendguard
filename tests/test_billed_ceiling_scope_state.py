"""Exercise atomic billed reservations without reaching a provider."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-billed-ceiling-scope-state-")

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Thread
from unittest.mock import patch

from spendguard.manage.admission.billed_ceiling_scope import (
    BilledCeilingRefused,
    BilledBoundViolation,
    UnboundedBilledRequestRefused,
    billed_request_ceiling,
    copy_billed_ceiling_context,
    reserve_billed_request,
    refuse_unbounded_billed_request,
    settle_billed_request,
)


CEILING = 2


def verify_billed_scope_state():
    with billed_request_ceiling(CEILING) as scope:
        assert set(scope.containment) == {"reserved", "refused", "cannot_see", "unmetered"}
        token = reserve_billed_request("work", "model", CEILING)
        try:
            reserve_billed_request("probe", "model", CEILING)
        except BilledCeilingRefused:
            pass
        else:
            raise AssertionError("outstanding reservation failed to block")
        settle_billed_request(token, CEILING / 2, outcome="usage")
        unknown = reserve_billed_request("probe", "model", CEILING / 2)
        settle_billed_request(unknown, outcome="unknown")
        state = scope.billed_ceiling_snapshot()
        assert (state["settled"], state["outstanding"], state["admitted"], state["refused"]) == (CEILING / 2, CEILING / 2, 2, 1)
        assert [request["intent"] for request in state["requests"]] == ["work", "probe"]


def verify_billed_scope_worker_race():
    barrier = Barrier(2)
    with billed_request_ceiling(CEILING) as scope:
        contexts = [copy_billed_ceiling_context() for _ in range(2)]

        def attempt():
            barrier.wait()
            try:
                return reserve_billed_request("worker", "model", CEILING)
            except BilledCeilingRefused:
                return None

        with ThreadPoolExecutor(max_workers=len(contexts)) as pool:
            futures = [pool.submit(context.run, attempt) for context in contexts]
            results = [future.result() for future in futures]
        assert sum(result is not None for result in results) == 1
        assert scope.billed_ceiling_snapshot()["outstanding"] == CEILING
        assert scope.billed_ceiling_snapshot()["refused"] == 1
        settle_billed_request(next(result for result in results if result is not None), outcome="unknown")


def verify_unbounded_refusal_names_governing_scope():
    with billed_request_ceiling(CEILING) as scope:
        try:
            refuse_unbounded_billed_request("unbounded_test", "missing bound")
        except UnboundedBilledRequestRefused as exc:
            assert exc.reason == "unbounded_test" and scope.label in str(exc)
        else:
            raise AssertionError("unbounded request was admitted")


def verify_uninstrumented_billed_workers():
    with billed_request_ceiling(CEILING) as scope:
        with ThreadPoolExecutor(max_workers=1) as pool:
            token = pool.submit(reserve_billed_request, "pool", "model", CEILING / 2).result()
        assert token is not None, "unscoped pool bypassed reservation"
        tokens = []
        thread = Thread(target=lambda: tokens.append(reserve_billed_request("thread", "model", CEILING / 2)))
        thread.start()
        thread.join()
        assert tokens[0] is not None, "unscoped thread bypassed reservation"
        assert scope.billed_ceiling_snapshot()["admitted"] == 2
        settle_billed_request(token, outcome="unknown")
        settle_billed_request(tokens[0], outcome="unknown")

    with billed_request_ceiling(CEILING), billed_request_ceiling(CEILING):
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                pool.submit(reserve_billed_request, "ambiguous", "model", CEILING).result()
            except Exception as exc:
                assert getattr(exc, "reason", None) == "ambiguous_active_scopes"
            else:
                raise AssertionError("ambiguous unscoped request was admitted")


def verify_billed_bound_violation_settlement():
    try:
        with billed_request_ceiling(CEILING) as scope:
            token = reserve_billed_request("bound", "model", CEILING / 2)
            settle_billed_request(token, CEILING, outcome="reported_usage")
            state = scope.billed_ceiling_snapshot()
            assert state["settled"] == CEILING and state["outstanding"] == 0
            assert state["bound_violation_count"] == 1
            assert state["requests"][0]["settled"] == CEILING
    except RuntimeError as exc:
        assert type(exc).__name__ == "BilledBoundViolation"
        assert exc.snapshot == {**state, "closed": True, "outstanding_at_close": 0.0}
    else:
        raise AssertionError("scope exit did not report underestimated bound")


def verify_billed_violation_preserves_propagating_exception():
    try:
        with billed_request_ceiling(CEILING) as scope:
            token = reserve_billed_request("bound", "model", CEILING / 2)
            settle_billed_request(token, CEILING, outcome="reported_usage")
            raise LookupError("body failed")
    except LookupError as exc:
        assert isinstance(exc.__context__, BilledBoundViolation)
        assert exc.__context__.snapshot == scope.billed_ceiling_snapshot()
        assert exc.__context__.snapshot["bound_violation_count"] == 1
    else:
        raise AssertionError("scope swallowed the body exception")


def verify_billed_ceiling_rejects_decorator():
    try:
        billed_request_ceiling(CEILING)(lambda: None)
    except TypeError as exc:
        assert "context manager only" in str(exc)
    else:
        raise AssertionError("billed ceiling accepted decorator use")


def verify_billed_violation_ledger_failure_settles_all():
    from spendguard.store import configuration as ledger_deadletter
    writes = []
    def failing_write(label, record, *, late):
        writes.append(label)
        raise OSError(label)
    try:
        with billed_request_ceiling(CEILING) as outer, billed_request_ceiling(CEILING) as inner:
            token = reserve_billed_request("failed-ledger", "model", CEILING / 2)
            with patch.object(ledger_deadletter, "record_billed_scope_violation", side_effect=failing_write):
                settle_billed_request(token, CEILING, outcome="reported_usage")
            assert set(writes) == {outer.label, inner.label}
            for scope in (outer, inner):
                state = scope.billed_ceiling_snapshot()
                assert state["settled"] == CEILING and state["outstanding"] == 0
                assert state["bound_violation_count"] == 1
                assert state["violation_event_write_failures"]["count"] == 1
    except BilledBoundViolation:
        pass
    else:
        raise AssertionError("scope exit did not report the violation")



if __name__ == "__main__":
    verify_billed_scope_state()
    verify_billed_scope_worker_race()
    verify_unbounded_refusal_names_governing_scope()
    verify_uninstrumented_billed_workers()
    verify_billed_bound_violation_settlement()
    verify_billed_violation_preserves_propagating_exception()
    verify_billed_ceiling_rejects_decorator()
    verify_billed_violation_ledger_failure_settles_all()
    print("billed ceiling scope state: PASS")
