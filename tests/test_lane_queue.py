"""Durable lane work queue — the PENDING side + leasing drainer that turns "high utilization → fail/bill" into
"high utilization → queue at $0, drain on idle capacity". Guards the behaviours the design promises: enqueue never
runs; lease is priority-ordered, intent-UNIFORM, and atomic (attempts+1, leased); settle records done / retries /
fails-when-exhausted; an EXPIRED lease is RECLAIMED so a crashed worker never loses work; drain runs the batch
through bulk_delegate and empties the queue; and the local-load ceiling pauses leasing. Offline: bulk_delegate +
loadavg stubbed, isolated db, no LLM, no subprocess.
"""
import contextlib
import datetime
import io
import os
import sqlite3
import sys
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-queue-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from spendguard import lane_queue as q                                                 # noqa: E402
from _queue_gated_fixture import install_queue_fixture_gates
install_queue_fixture_gates(q)
q.RETRY_BACKOFF_S_DEFAULT = 0.0   # this end-to-end test drives the retry→drain→purge FLOW via immediate re-lease; the
#                                   F4 retry backoff (defer before re-lease) is guarded in test_queue_review_fixes.py
from spendguard import lane_balance                                                    # noqa: E402
from spendguard.manage.routing import routing_accessors                                 # noqa: E402


def ck(name, cond):
    ok = bool(cond)
    print(("  [OK] " if ok else "  [FAIL] ") + name)
    return [] if ok else [name]


fails = []

_GUARD_FAILURE_MESSAGE = "forced queue guard rejection"
_TRANSIENT_FAILURE_MESSAGE = "database is busy"
_PURGE_TEST_RETAIN_DAYS = 1


def _raise_queue_write_error(error):
    raise error


print("-- queue writes: guard/logic errors propagate; sqlite operational errors degrade loudly --")
_orig_queue_op = q._queue_op
_orig_gate_binding = q.queue_intent_gate_bound
q.enqueue_many("fail-loud-intent", [])  # Seed the fixture binding before injecting storage faults.
try:
    q.queue_intent_gate_bound = lambda intent, sig: True
    for _operation_name, _operation, _arguments in (
            ("enqueue_many", q.enqueue_many, ("fail-loud-intent", ["task"])),
            ("lease", q.lease, (1,))):
        _guard_error = RuntimeError(_GUARD_FAILURE_MESSAGE)
        q._queue_op = lambda error=_guard_error: _raise_queue_write_error(error)
        try:
            _operation(*_arguments)
            fails += ck(f"{_operation_name} propagates guard/logic errors", False)
        except RuntimeError as _error:
            fails += ck(f"{_operation_name} propagates guard/logic errors",
                        str(_error) == _GUARD_FAILURE_MESSAGE)

        _transient_error = sqlite3.OperationalError(_TRANSIENT_FAILURE_MESSAGE)
        q._queue_op = lambda error=_transient_error: _raise_queue_write_error(error)
        _stderr = io.StringIO()
        with contextlib.redirect_stderr(_stderr):
            _result = _operation(*_arguments)
        _diagnostic = _stderr.getvalue()
        fails += ck(f"{_operation_name} degrades sqlite OperationalError to [] loudly",
                    _result == [] and _operation_name in _diagnostic
                    and type(_transient_error).__name__ in _diagnostic
                    and _TRANSIENT_FAILURE_MESSAGE in _diagnostic)
finally:
    q._queue_op = _orig_queue_op
    q.queue_intent_gate_bound = _orig_gate_binding

print("-- enqueue accepts work without running it; depth reflects pending --")
i1 = q.enqueue("intentA", "task-a1", priority=1)
i2 = q.enqueue("intentA", "task-a2", priority=1)
i3 = q.enqueue("intentB", "task-b1", priority=5)   # higher priority, different intent
fails += ck("enqueue returns row ids", all(isinstance(x, int) for x in (i1, i2, i3)))
d = q.queue_depth()
fails += ck("all 3 are pending, none run", d.get("pending") == 3 and d.get("done", 0) == 0)

print("\n-- lease: highest-priority intent first, INTENT-UNIFORM, marks leased --")
batch = q.lease(10)
fails += ck("top-priority intent (B) leased alone (intent-uniform, not mixed with A)",
            len(batch) == 1 and batch[0]["intent"] == "intentB")
d = q.queue_depth()
fails += ck("one leased, two still pending", d.get("leased") == 1 and d.get("pending") == 2)

print("\n-- settle: success → done --")
q.settle(batch[0]["id"], {"text": "ok-b1", "lane": "gemini", "billed": False})
fails += ck("settled task is done", q.queue_depth().get("done") == 1)

print("\n-- settle: a failure RETRIES while attempts remain, then FAILS when exhausted --")
rid = q.enqueue("retryI", "flaky", priority=9, max_attempts=2)     # high priority so it's the one leased next
L1 = q.lease(1)                                                    # attempt 1
fails += ck("the flaky task was leased", L1 and L1[0]["id"] == rid)
q.settle(L1[0]["id"], {"error": "lane down"})
L2 = q.lease(1)                                                    # attempt 2 (exhausts max_attempts=2)
fails += ck("after a failing attempt (1<2) the SAME task is re-leased (retry)", L2 and L2[0]["id"] == rid)
q.settle(L2[0]["id"], {"error": "lane down again"})
fails += ck("exhausted task is failed (not retried forever)", q.queue_depth().get("failed") == 1)

print("\n-- RECLAIM: an expired lease (crashed worker) returns to pending on the next lease --")
q.enqueue("crashI", "orphan", priority=9)                          # high priority so it's the focus of the next lease
crashed = q.lease(1, lease_s=-10)                                  # lease with an already-expired window (worker 'died')
fails += ck("orphan is leased (worker took it)", crashed and crashed[0]["task"] == "orphan")
reclaimed = q.lease(1)                                             # next lease reclaims the expired one and re-serves it
fails += ck("expired lease reclaimed → same task re-leased (work not lost)",
            reclaimed and reclaimed[0]["task"] == "orphan")
q.settle(reclaimed[0]["id"], {"text": "recovered", "lane": "codex"})
fails += ck("reclaimed task then completes (nothing stuck leased from it)", q.queue_depth().get("leased") == 0)

print("\n-- drain: leases → bulk_delegate → settle, empties the queue; spreads across lanes; a bad task fails --")
_orig_bulk = lane_balance.bulk_delegate
routing_accessors.set_bulk_delegate_resolver(lambda tasks, intent, system=None, reasoning=None, **kw: [
    {"text": None, "lane": None, "billed": False, "error": "boom"} if t == "BOOM"
    else {"text": f"ans::{t}", "lane": ["gemini", "codex"][k % 2], "use_name": "x", "billed": False, "error": None}
    for k, t in enumerate(tasks)])
try:
    for n in range(6):
        q.enqueue("drainI", f"d{n}", priority=2)
    q.enqueue("drainI", "BOOM", priority=2, max_attempts=1)        # one task that always errors (max 1 → fails fast)
    s = q.drain(batch=3, idle_rounds=1, idle_sleep=0.0)
    fails += ck("drain reports work ran", s["ran"] >= 7 and s["rounds"] >= 1)
    fails += ck("drain spread the good tasks across both lanes", set(s["by_lane"]) == {"gemini", "codex"})
    dd = q.queue_depth()
    fails += ck("queue fully drained (nothing pending or leased) and the BOOM task is failed",
                dd.get("pending", 0) == 0 and dd.get("leased", 0) == 0 and dd.get("failed", 0) >= 1)
finally:
    routing_accessors.set_bulk_delegate_resolver(_orig_bulk)

print("\n-- CRASH-RESUME: tasks leased by a dead worker are picked up by a fresh drain --")
routing_accessors.set_bulk_delegate_resolver(lambda tasks, intent, system=None, reasoning=None, **kw: [
    {"text": f"r::{t}", "lane": "gemini", "billed": False, "error": None} for t in tasks])
try:
    q.enqueue("resumeI", "surv-1")
    q.enqueue("resumeI", "surv-2")
    q.lease(10, lease_s=-5)                                        # a worker leases both, then 'crashes' (never settles)
    fails += ck("both tasks are stuck leased after the crash", q.queue_depth().get("leased") == 2)
    s2 = q.drain(batch=10, idle_rounds=1, idle_sleep=0.0)          # a fresh drain reclaims + finishes them
    fails += ck("fresh drain recovered the crashed work (both done, none stuck)",
                s2["done"] == 2 and q.queue_depth().get("leased") == 0)
finally:
    routing_accessors.set_bulk_delegate_resolver(_orig_bulk)

print("\n-- local-load ceiling: _overloaded honours the threshold; drain pauses when over it --")
fails += ck("ceiling off (0) → never overloaded", q._overloaded(0) is False)
_orig_load = os.getloadavg
try:
    os.getloadavg = lambda: (9.9, 9.9, 9.9)
    fails += ck("load 9.9 over ceiling 1.0 → overloaded", q._overloaded(1.0) is True)
    fails += ck("load 9.9 under ceiling 100 → not overloaded", q._overloaded(100.0) is False)
    q.enqueue("loadI", "should-not-run-while-overloaded")
    calls = {"n": 0}
    routing_accessors.set_bulk_delegate_resolver(lambda *a, **k: (calls.__setitem__("n", calls["n"] + 1), [])[1])
    s3 = q.drain(batch=5, load_ceiling=1.0, idle_sleep=0.0, max_iters=1)    # overloaded → should NOT lease/run
    fails += ck("drain ran no work while the machine was over the load ceiling",
                calls["n"] == 0 and q.queue_depth().get("pending") == 1)
finally:
    os.getloadavg = _orig_load
    routing_accessors.set_bulk_delegate_resolver(_orig_bulk)

print("\n-- delegate(enqueue=True): parks at INTERACTIVE priority, does NOT run (Phase 3 wiring) --")
before = q.queue_depth().get("pending", 0)
r = lane_balance.delegate("park me for later", intent="deleg-enq", enqueue=True)
fails += ck("returns a queued id and no text (it did not run)", r.get("queued") and r.get("text") is None)
fails += ck("enqueued at INTERACTIVE priority (drains ahead of bulk)", r.get("priority") == q.PRIORITY_INTERACTIVE)
fails += ck("queue pending grew by one", q.queue_depth().get("pending", 0) == before + 1)
fails += ck("an interactive delegate-enqueue is leased before a bulk (priority 0) one",
            (q.enqueue("deleg-enq", "bulk-y", priority=q.PRIORITY_BULK) or True)
            and q.lease(1)[0]["task"] == "park me for later")

print("\n-- receipt shows the queue backlog (Phase 3 visibility) --")
from spendguard import receipt                                                         # noqa: E402
seg = receipt._queue_seg()
fails += ck("_queue_seg reports the backlog while work waits", "pending" in seg or "leased" in seg)

print("\n-- purge: OLD terminal rows archived to a log + removed; recent + active rows kept (Phase 4 housekeeping) --")
rid_old = q.enqueue("purgeI", "old-done")
rid_recent = q.enqueue("purgeI", "recent-done")
# Fixture: make both rows terminal (done). settle() now STATE-GUARDS to leased/queued_batch rows (a real done row only
# ever comes from lease→settle), so this sets the terminal state directly rather than settle()-ing a pending row.
with contextlib.closing(q._queue_db()) as _c:
    _c.execute("UPDATE lane_queue SET state='done', result=?, lane='gemini' WHERE id=?", ('{"text":"done-old"}', rid_old))
    _c.execute("UPDATE lane_queue SET state='done', result=?, lane='codex' WHERE id=?", ('{"text":"done-recent"}', rid_recent))
    _c.commit()
pend_before = q.queue_depth().get("pending", 0)
with contextlib.closing(q._queue_db()) as _c:                      # backdate the old row past the retain window
    old_terminal_timestamp = q._iso(q._utcnow() - datetime.timedelta(days=_PURGE_TEST_RETAIN_DAYS + 1))
    _c.execute("UPDATE lane_queue SET terminal_ts=? WHERE id=?", (old_terminal_timestamp, rid_old))
    _c.commit()
res = q.purge(retain_days=_PURGE_TEST_RETAIN_DAYS)
fails += ck("purge archived + deleted exactly the OLD terminal row", res.get("archived") == 1 and res.get("deleted") == 1)
with contextlib.closing(q._queue_db()) as _c:
    gone = _c.execute("SELECT COUNT(*) FROM lane_queue WHERE id=?", (rid_old,)).fetchone()[0]
    kept = _c.execute("SELECT COUNT(*) FROM lane_queue WHERE id=?", (rid_recent,)).fetchone()[0]
fails += ck("old terminal row removed from the live queue", gone == 0)
fails += ck("recent terminal row kept (within retain window)", kept == 1)
fails += ck("pending/active rows untouched by purge", q.queue_depth().get("pending", 0) == pend_before)
_arc = os.path.join(os.environ["SPENDGUARD_HOME"], "lane_queue_archive.jsonl")
fails += ck("archived row is in the reviewable log", os.path.exists(_arc) and "old-done" in open(_arc).read())

print(f"\n{'[FAIL]' if fails else 'OK'} test_lane_queue: {len(fails)} failure(s)")
sys.exit(1 if fails else 0)
