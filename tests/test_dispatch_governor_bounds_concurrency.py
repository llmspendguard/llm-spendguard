"""The DISPATCH GOVERNOR bounds in-flight calls per vendor/lane, so cross-LLM work at scale QUEUES instead of
thrashing — and a call that can never get a slot is an honest DEADLINE, never a hang.

Why this guard exists. fan_out spawns one pool per call sized to the vendor count — correct for one panel, wrong
for many at once (honestreview reviews 50 files x 4 vendors → ~200 calls in flight, and the subprocess lanes
cold-start-thrash while metered vendors 429-storm). dispatch.py caps concurrency per (vendor|lane) and makes the
overflow wait. This pins three properties that must never regress:

  1. in-flight NEVER exceeds the configured limit, even under a burst of threads (the whole point);
  2. a queued call that cannot get a slot within its deadline raises DispatchTimeout (→ DEADLINE_EXCEEDED),
     rather than blocking forever — the honesty invariant under load;
  3. the kill switch (SPENDGUARD_DISPATCH_OFF=1) makes acquire a no-op, so spend discipline never depends on the
     scheduler being correct.

Offline, isolated home, zero network — the governor is pure threading/timing.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-dispatch-governor-bounds-concurrency-")
import os
import sys
import tempfile
import threading
from unittest.mock import patch

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-dispatch-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

from spendguard import dispatch   # noqa: E402
from _runner_budget_calibration import scaled_test_hang_guard_seconds

fails = 0
DISPATCH_REFUSAL_DEADLINE_SECONDS = 0.4


def ck(label, cond, extra=""):
    global fails
    if not cond:
        fails += 1
    print(f"  [{'OK' if cond else 'FAIL'}] {label}{('  — ' + extra) if extra and not cond else ''}")


# ── 1. concurrency is bounded AND actually reaches the cap ───────────────────────────────────────────────────
LIMIT = 2
os.environ["SPENDGUARD_DISPATCH_VENDOR_CONCURRENCY"] = str(LIMIT)
cur, peak, _lk = 0, 0, threading.Lock()
worker_start = threading.Barrier(8)
two_admitted = threading.Event()
release_slots = threading.Event()
worker_failures = []
contenders_observed = threading.Event()
all_contenders_waiting = threading.Event()
over_cap = threading.Event()
waiting_threads = set()
bucket = dispatch._GOV._bucket("acmevendor", "acme-model")
original_condition_wait = bucket._sem._cond.wait


def observe_dispatch_semaphore_wait(timeout=None):
    waiting_threads.add(threading.current_thread())
    if len(waiting_threads) == len(threads) - LIMIT:
        all_contenders_waiting.set()
        contenders_observed.set()
    return original_condition_wait(timeout)


def _worker():
    global cur, peak
    try:
        worker_start.wait(timeout=scaled_test_hang_guard_seconds())
        dispatch.acquire("acmevendor", "acme-model", deadline_s=scaled_test_hang_guard_seconds())
        try:
            with _lk:
                cur += 1
                peak = max(peak, cur)
                if cur > LIMIT:
                    over_cap.set()
                    contenders_observed.set()
                if cur == LIMIT:
                    two_admitted.set()
            assert release_slots.wait(scaled_test_hang_guard_seconds())
        finally:
            with _lk:
                cur -= 1
            dispatch.release("acmevendor", "acme-model")
    except BaseException as error:
        worker_failures.append(error)


threads = [threading.Thread(target=_worker) for _ in range(8)]
with patch.object(bucket._sem._cond, "wait", side_effect=observe_dispatch_semaphore_wait):
    for t in threads:
        t.start()
    try:
        assert two_admitted.wait(scaled_test_hang_guard_seconds())
        assert contenders_observed.wait(scaled_test_hang_guard_seconds())
        assert all_contenders_waiting.is_set() and not over_cap.is_set(), "a contender passed the occupied limit"
    finally:
        release_slots.set()
    for t in threads:
        t.join(scaled_test_hang_guard_seconds())
assert all(not t.is_alive() for t in threads), "dispatch workers did not settle"
assert not worker_failures, worker_failures
ck(f"peak concurrency ({peak}) never exceeded the limit ({LIMIT})", peak <= LIMIT, f"peak={peak}")
ck("...and reached the limit (real parallelism up TO the cap, not serialized)", peak == LIMIT, f"peak={peak}")
ck("every slot was released (nothing left in flight)", cur == 0, f"cur={cur}")


# ── 2. a call that cannot get a slot within its deadline is an HONEST DispatchTimeout, not a hang ─────────────
os.environ["SPENDGUARD_DISPATCH_VENDOR_CONCURRENCY"] = "1"
dispatch.acquire("busyvendor", "m", deadline_s=10)     # occupy the single slot
timed_out = False
refusal_finished = threading.Event()
refusal_errors = []
refusal_observations = []
busy_bucket = dispatch._GOV._bucket("busyvendor", "m")


def observe_refused_dispatch_acquire(blocking=True, timeout=None):
    refusal_observations.append((timeout, busy_bucket.in_flight))
    return False


def request_held_dispatch_slot():
    global timed_out
    try:
        dispatch.acquire("busyvendor", "m", deadline_s=DISPATCH_REFUSAL_DEADLINE_SECONDS)
    except dispatch.DispatchTimeout:
        timed_out = True
    except BaseException as error:
        refusal_errors.append(error)
    finally:
        refusal_finished.set()


refusal_worker = threading.Thread(target=request_held_dispatch_slot)
try:
    with patch.object(busy_bucket._sem, "acquire", side_effect=observe_refused_dispatch_acquire):
        refusal_worker.start()
        assert refusal_finished.wait(scaled_test_hang_guard_seconds())
        assert len(refusal_observations) == 1
        supplied_timeout, occupied_slots = refusal_observations[0]
        assert 0 <= supplied_timeout <= DISPATCH_REFUSAL_DEADLINE_SECONDS
        assert occupied_slots == 1 and busy_bucket.in_flight == 1
finally:
    dispatch.release("busyvendor", "m")
    refusal_worker.join(scaled_test_hang_guard_seconds())
assert not refusal_worker.is_alive()
assert not refusal_errors, refusal_errors
ck("a queued call with no slot raises DispatchTimeout (honest deadline, not a silent hang)", timed_out)


# ── 3. the kill switch disables the governor entirely ────────────────────────────────────────────────────────
os.environ["SPENDGUARD_DISPATCH_OFF"] = "1"
os.environ["SPENDGUARD_DISPATCH_VENDOR_CONCURRENCY"] = "1"
# With OFF, two acquires on a limit-1 key both succeed instantly (no bounding).
w1 = dispatch.acquire("offvendor", "m", deadline_s=1)
w2 = dispatch.acquire("offvendor", "m", deadline_s=1)
ck("kill switch SPENDGUARD_DISPATCH_OFF=1 makes acquire a no-op (returns 0, never blocks)",
   w1 == 0.0 and w2 == 0.0, f"w1={w1} w2={w2}")
dispatch.release("offvendor", "m")
dispatch.release("offvendor", "m")
del os.environ["SPENDGUARD_DISPATCH_OFF"]

# ── 4. per-lane concurrency cap: default EXPLOITS the plan; a per-lane override wins (the fan-throttle fix) ─────
# The old default (3) throttled the cross-lane fan below every plan's real concurrency (measured ~12). It is now 8
# with a per-lane override (dispatch.lane_concurrency_<lane>) so codex/zai run near their ceiling while a
# process-bound lane can be set lower. This mirrors dispatch._key_and_limit's resolution: per-lane → global → default.
ck("default lane cap raised from the throttling 3 toward the measured plan ceiling", dispatch.DEFAULT_LANE_CONCURRENCY >= 8)
_glob = dispatch._limit("lane_concurrency", dispatch.DEFAULT_LANE_CONCURRENCY)
os.environ["SPENDGUARD_DISPATCH_LANE_CONCURRENCY_CODEX"] = "10"
_codex = dispatch._limit("lane_concurrency_codex", _glob)
_zai = dispatch._limit("lane_concurrency_zai", _glob)
ck("a per-lane override (lane_concurrency_codex=10) wins for that lane", _codex == 10, f"got {_codex}")
ck("a lane with NO override falls back to the global/default cap", _zai == _glob, f"got {_zai} vs {_glob}")
del os.environ["SPENDGUARD_DISPATCH_LANE_CONCURRENCY_CODEX"]

print(f"\n{'[FAIL]' if fails else 'OK'} test_dispatch_governor_bounds_concurrency: {fails} failure(s)")
sys.exit(1 if fails else 0)
