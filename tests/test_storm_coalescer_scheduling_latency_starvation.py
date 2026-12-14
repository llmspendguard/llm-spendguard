"""A delayed first worker retains its realtime callback budget."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-storm-coalescer-scheduling-latency-starvation-")
from concurrent.futures import Future
from types import SimpleNamespace

from spendguard.manage.token_operations import storm_coalescer as storm_scheduling_module

SCHEDULING_GUARD_HORIZON_S = 1.0
SCHEDULING_GUARD_DELAY_MULTIPLIER = 2
SCHEDULING_GUARD_SEQUENCE = 1


def run_storm_scheduling_latency_guard():
    real_time = storm_scheduling_module.time
    clock = SimpleNamespace(now=real_time.monotonic())
    fake_time = SimpleNamespace(monotonic=lambda: clock.now, sleep=real_time.sleep)
    served = []
    coalescer = storm_scheduling_module.StormCoalescer(
        execute_realtime=lambda request: served.append(request) or {"text": "served"},
        execute_batch=lambda requests: {}, batch_chunk_planner=lambda count, provider: {},
        sustainable_rate_per_s=1 / SCHEDULING_GUARD_HORIZON_S, horizon_s=SCHEDULING_GUARD_HORIZON_S,
    )
    original_pool = coalescer._rt_pool
    class DelayedStormSchedulingPool:
        def submit(self, callback, pending):
            clock.now += SCHEDULING_GUARD_HORIZON_S * SCHEDULING_GUARD_DELAY_MULTIPLIER
            future = Future()
            try:
                future.set_result(callback(pending))
            except BaseException as error:
                future.set_exception(error)
            return future
    coalescer._rt_pool = DelayedStormSchedulingPool()
    coalescer._pacer = SimpleNamespace(wait=lambda: None)
    pending = storm_scheduling_module._Pending(object(), SCHEDULING_GUARD_SEQUENCE)
    storm_scheduling_module.time = fake_time
    try:
        rerouted = coalescer._run_realtime_paced([pending])
        assert served == [pending.req], 'scheduler delay starved the realtime attempt'
        assert not rerouted
        assert pending.future.result()["text"] == "served"
    finally:
        storm_scheduling_module.time = real_time
        original_pool.shutdown()
        coalescer._route_pool.shutdown()
        coalescer._batch_pool.shutdown()
    print('PASS scheduling latency did not consume callback budget')


if __name__ == '__main__':
    run_storm_scheduling_latency_guard()
