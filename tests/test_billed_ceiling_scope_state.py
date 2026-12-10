"""Exercise atomic billed reservations without reaching a provider."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from spendguard.manage.admission.billed_ceiling_scope import (
    BilledCeilingRefused,
    UnboundedBilledRequestRefused,
    _unverified_billed_request_ceiling,
    copy_billed_ceiling_context,
    reserve_billed_request,
    settle_billed_request,
)
from spendguard.manage.admission.billed_ceiling_scope import billed_request_ceiling


CEILING = 2


def verify_billed_scope_state():
    with _unverified_billed_request_ceiling(CEILING) as scope:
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
        assert (state["settled"], state["outstanding"], state["admitted"], state["refused"]) == (CEILING, 0, 2, 1)
        assert [request["intent"] for request in state["requests"]] == ["work", "probe"]


def verify_billed_scope_worker_race():
    barrier = Barrier(2)
    with _unverified_billed_request_ceiling(CEILING) as scope:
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


if __name__ == "__main__":
    try:
        with billed_request_ceiling(CEILING):
            raise AssertionError("uncontained scope must not open")
    except UnboundedBilledRequestRefused as exc:
        assert exc.reason == "transport_containment_unavailable"
    verify_billed_scope_state()
    verify_billed_scope_worker_race()
    print("billed ceiling scope state: PASS")
