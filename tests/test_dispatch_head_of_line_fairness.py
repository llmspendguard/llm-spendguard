"""Head-of-line fairness: a SATURATED vendor must not starve a HEALTHY vendor of the machine-wide global slot.

The governor takes the global slot LAST — after a call clears its own vendor's gates — so a call parked waiting on
its saturated vendor holds only that vendor's resources, never a global slot. Before that reorder the global slot was
taken FIRST, so N calls queued behind one busy vendor held N of the global slots and starved calls to every other
vendor (the head-of-line bug this proves is fixed).

Construction (hermetic, no live calls): global ceiling = 2. Vendor A's connection cap is pinned to 1 and one A-call
holds it; another A-call is held at the connection window. Under the fix the waiting A-call holds no global slot,
so vendor B (healthy) gets the remaining slot. Under the old global-first order the waiting call held that slot and
B timed out."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-dispatch-head-of-line-fairness-")
import os
import sys
import tempfile
import threading
import time
import functools
import pathlib
from types import SimpleNamespace
from _runner_budget_calibration import scaled_test_hang_guard_seconds

os.environ["SPENDGUARD_DISPATCH_XP_OFF"] = "1"                 # in-process only (no flock) — isolate the global/bucket/conn gates
os.environ["SPENDGUARD_DISPATCH_GLOBAL_CONCURRENCY"] = "2"     # tiny machine-wide ceiling so the contention is on the global slot
os.environ["SPENDGUARD_ROUTE_THROUGH_QUEUE"] = "0"
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-hol-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from spendguard import dispatch   # noqa: E402

print = functools.partial(print, flush=True)
fails = 0


def ck(label, cond, extra=""):
    global fails
    if not cond:
        fails += 1
    print(f"  [{'OK' if cond else 'FAIL'}] {label}" + (f"  ({extra})" if extra else ""))


SATURATED, HEALTHY = "satvendor", "healthyvendor"
FAIRNESS_ADMISSION_DEADLINE_S = 1.5
FAIRNESS_FROZEN_NOW = time.monotonic()
dispatch.time = SimpleNamespace(monotonic=lambda: FAIRNESS_FROZEN_NOW, time=time.time, sleep=time.sleep)
dispatch.reset_connection_window(SATURATED)
dispatch.reset_connection_window(HEALTHY)
dispatch._LEARNED.learn(SATURATED, conn=1, source="test-pin")   # the saturated vendor admits exactly ONE at a time

release_holder = threading.Event()
holder_admitted = threading.Event()
parker_at_connection = threading.Event()
release_parker = threading.Event()
original_connection_admit = dispatch._GOV._conn_admit


def _fairness_observe_connection_admission(key, vendor, deadline_s):
    if vendor == SATURATED and holder_admitted.is_set():
        parker_at_connection.set()
        assert release_parker.wait(scaled_test_hang_guard_seconds())
    return original_connection_admit(key, vendor, deadline_s)


def _hold_saturated_slot():
    """Admit ONE call to the saturated vendor and keep its global+conn+bucket slots held until told to release."""
    dispatch.acquire(SATURATED, f"{SATURATED}:m", 10.0)
    holder_admitted.set()
    assert release_holder.wait(scaled_test_hang_guard_seconds())
    dispatch.release(SATURATED, f"{SATURATED}:m")


def _park_on_saturated():
    """Hold a saturated-vendor call at the connection window until the assertions finish."""
    try:
        dispatch.acquire(SATURATED, f"{SATURATED}:m", FAIRNESS_ADMISSION_DEADLINE_S)
        dispatch.release(SATURATED, f"{SATURATED}:m")           # (only reached if it somehow admits — then free it)
    except dispatch.DispatchTimeout:
        pass


holder = threading.Thread(target=_hold_saturated_slot, daemon=True)
holder.start()
ck("the saturated vendor admits its one call", holder_admitted.wait(scaled_test_hang_guard_seconds()))

dispatch._GOV._conn_admit = _fairness_observe_connection_admission
parkers = [threading.Thread(target=_park_on_saturated, daemon=True)]
for p in parkers:
    p.start()
ck("the saturated backlog reached the connection window", parker_at_connection.wait(scaled_test_hang_guard_seconds()))

# The holder occupies one global slot. The waiting call must not occupy the other.
healthy_ok, waited, err = False, None, None
try:
    waited = dispatch.acquire(HEALTHY, f"{HEALTHY}:m", FAIRNESS_ADMISSION_DEADLINE_S)
    healthy_ok = True
    dispatch.release(HEALTHY, f"{HEALTHY}:m")
except dispatch.DispatchTimeout as e:
    err = str(e)
ck("a healthy vendor admits despite a saturated vendor's parked backlog (no head-of-line on the global slot)",
   healthy_ok, f"err={err}")

# A direct read of the global semaphore: with only the holder in flight, at least one of the two slots is free —
# the parked saturated-vendor calls are NOT occupying global slots.
free_global = getattr(dispatch._GOV._global, "_value", None)
ck("the global semaphore has a free slot while saturated-vendor calls are parked",
   free_global is not None and free_global >= 1, f"free_global={free_global}")

release_holder.set()
release_parker.set()
holder.join(scaled_test_hang_guard_seconds())
ck("the saturated holder exited after release", not holder.is_alive())
for p in parkers:
    p.join(scaled_test_hang_guard_seconds())
    ck("the saturated parker exited after release", not p.is_alive())

print(f"\n{'OK' if fails == 0 else '[FAIL]'} test_dispatch_head_of_line_fairness: {fails} failure(s)")
sys.exit(1 if fails else 0)
