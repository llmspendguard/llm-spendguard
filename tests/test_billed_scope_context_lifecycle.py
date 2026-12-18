"""Guard scope selection and cleanup across copied and thread contexts."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-billed-scope-context-lifecycle-")

from concurrent.futures import ThreadPoolExecutor

from spendguard.manage.admission.billed_ceiling_scope import (
    BilledCeilingRefused, UnboundedBilledRequestRefused, billed_request_ceiling, copy_billed_ceiling_context,
    current_billed_ceiling_active, reserve_billed_request, settle_billed_request,
)

_SCOPE_CEILING = 2
_REQUEST_COST = _SCOPE_CEILING / 2


def verify_closed_context_resolves_open_scope():
    with billed_request_ceiling(_SCOPE_CEILING):
        stale = copy_billed_ceiling_context()
    with billed_request_ceiling(0) as current:
        try:
            stale.run(reserve_billed_request, "stale", "model", _REQUEST_COST)
        except BilledCeilingRefused:
            pass
        else:
            raise AssertionError("closed context bypassed the open ceiling")
        assert current.billed_ceiling_snapshot()["refused"] == 1


def verify_nested_billed_scope_selection():
    with billed_request_ceiling(_SCOPE_CEILING) as outer:
        with billed_request_ceiling(_SCOPE_CEILING) as inner:
            token = reserve_billed_request("nested", "model", _REQUEST_COST)
            settle_billed_request(token, outcome="unknown")
        assert inner.billed_ceiling_snapshot()["admitted"] == 1
        assert outer.billed_ceiling_snapshot()["admitted"] == 1
        token = reserve_billed_request("outer", "model", _REQUEST_COST)
        settle_billed_request(token, outcome="unknown")
        assert outer.billed_ceiling_snapshot()["admitted"] == 2


def verify_stale_context_ambiguity_and_settlement():
    with billed_request_ceiling(_SCOPE_CEILING) as closed:
        stale = copy_billed_ceiling_context()
        token = reserve_billed_request("before-close", "model", _REQUEST_COST)
    settle_billed_request(token, outcome="unknown")
    assert closed.billed_ceiling_snapshot()["outstanding"] == _REQUEST_COST
    with billed_request_ceiling(_SCOPE_CEILING), billed_request_ceiling(_SCOPE_CEILING):
        try:
            stale.run(reserve_billed_request, "ambiguous-stale", "model", _REQUEST_COST)
        except UnboundedBilledRequestRefused as exc:
            assert exc.reason == "ambiguous_active_scopes"
        else:
            raise AssertionError("stale context bypassed scope ambiguity")


def verify_cross_thread_billed_scope_close():
    manager = billed_request_ceiling(_SCOPE_CEILING)
    manager.__enter__()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(manager.__exit__, None, None, None).result()
    assert not current_billed_ceiling_active()
    with billed_request_ceiling(0) as current:
        try:
            reserve_billed_request("closed-thread", "model", _REQUEST_COST)
        except BilledCeilingRefused:
            pass
        else:
            raise AssertionError("cross-thread close left a trusted stale scope")
        assert current.billed_ceiling_snapshot()["refused"] == 1


def verify_exception_closes_billed_scope():
    try:
        with billed_request_ceiling(_SCOPE_CEILING):
            raise LookupError("scope body")
    except LookupError:
        pass
    else:
        raise AssertionError("scope body exception was swallowed")
    assert not current_billed_ceiling_active()


def verify_billed_scope_single_use():
    manager = billed_request_ceiling(_SCOPE_CEILING)
    manager.__enter__()
    try:
        manager.__enter__()
    except RuntimeError as exc:
        assert str(exc) == "billed_scope_already_entered"
    else:
        raise AssertionError("re-entry succeeded")
    manager.__exit__(None, None, None)
    try:
        manager.__exit__(None, None, None)
    except RuntimeError as exc:
        assert str(exc) == "billed_scope_not_open"
    else:
        raise AssertionError("second close succeeded")


if __name__ == "__main__":
    verify_closed_context_resolves_open_scope()
    verify_nested_billed_scope_selection()
    verify_stale_context_ambiguity_and_settlement()
    verify_cross_thread_billed_scope_close()
    verify_exception_closes_billed_scope()
    verify_billed_scope_single_use()
    print("billed scope context lifecycle: PASS")
