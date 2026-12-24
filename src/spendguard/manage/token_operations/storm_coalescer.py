"""Submission-side STORM COALESCER — the one place concurrent LLM submissions converge so a burst is planned as a
COHORT instead of stampeding the realtime rate wall one call at a time.

ROOT CAUSE this exists for (docs/PLAN_429_storm_to_batch.md): the per-vendor RPM `_Bucket` STARTS FULL, so a burst
≤ rpm is admitted entirely UNPACED — per-request admission structurally cannot catch a storm (the burst is admitted
before pacing engages; at incident scale that produced 8,088 × 429). The fix is NOT smarter per-request admission; it
is to stop deciding per request: accumulate arrivals into a cohort cut at an adaptive LOGICAL BREAK, then route the
cohort as the COMBO — pace the share realtime can SUSTAIN within the urgency horizon, divert the OVERFLOW to the Batch
API — and resolve each submission's future from whichever path served it. Async underneath; the caller just awaits its
future. No raw 429 ever surfaces (a realtime 429 is re-routed to batch).

PURITY / INJECTION: execution is injected so this module is timing+routing only and is testable offline against
`tests/storm_harness.FakeProvider`:
  execute_realtime(req) -> result dict                       # production: an admit-governed adapters.call; here: the fake wall
  execute_batch(list[(custom_id, req)]) -> {custom_id: result}  # ID-KEYED and UNORDERED: real Batch APIs return by id
                                                             #   and may omit a failed id. production: provider-aware
                                                             #   (openai→submit.submit_chat_tasks; anthropic→Message-
                                                             #   Batch path) submit+collect; here: the fake batch.
Both return adapters-shaped dicts. `execute_batch` is demuxed BY ID (never positionally — a positional zip corrupts
demux when the provider drops/reorders, and the Prompt 9 panel caught exactly that bug). It MAY block (a real Batch
API takes minutes); it runs on a dedicated batch worker so it never stalls the planner or the realtime pacer. A result
dict carrying status_code/http_status 429 or 529, or an `error`, is a per-item failure and is ISOLATED (only that id is
refilled; siblings are untouched). A result dict carrying status_code/http_status 429 or 529 is treated as rate-limited.

MECHANISMS OPENED (Prompt 8): the bucket starts full (→ own pacer, I5); submit_chat_tasks is OpenAI-only (→ injected
provider-aware batch seam); plan_batch_chunks returns int counts (→ slice overflow by count, never drop the tail, I14).
"""
import os
import weakref
import math
import contextvars
import logging
import traceback
import threading
import time
from concurrent.futures import Future, InvalidStateError


_storm_coalescer_instances = weakref.WeakSet()


def _reset_storm_coalescers_in_child():
    for coalescer in tuple(_storm_coalescer_instances):
        coalescer._reset_storm_coalescer_in_child()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_storm_coalescers_in_child)
from typing import Callable

from .storm_realtime_wait import await_realtime_attempt
from ..admission import SpendGateRefused

_STORM_FAILURE_LOGGER = logging.getLogger(__name__)


def _is_rate_limited(r):
    """True iff a result dict is a rate-limit outcome. PARSES a known field (status), never judges meaning."""
    if not isinstance(r, dict):
        return False
    return (r.get("status_code") or r.get("http_status")) in (429, 529)


class _Pending:
    """One submitted request and its future; `seq` preserves demux and ordering.

    Capture each submitter separately because one cohort can contain unrelated
    ceiling scopes. Workers use a copy so retry and concurrent paths do not
    attempt to enter the same Context simultaneously. The planner itself has
    no single submitter's context and must never choose one for a whole cohort.
    """
    __slots__ = ("req", "future", "seq", "context")

    def __init__(self, req, seq):
        self.req = req
        self.future = Future()
        self.seq = seq
        self.context = contextvars.copy_context()


class _Pacer:
    """A SHARED monotonic rate pacer: hands out release times ≥ 1/rate apart so the aggregate realtime egress across
    ALL concurrent cohorts stays ≤ the sustainable rate. Unlike the RPM `_Bucket` it does NOT start full — a storm must
    be paced from the first call, which is the whole point."""

    def __init__(self, rate_per_s):
        self._gap = 1.0 / float(rate_per_s)
        self._lock = threading.Lock()
        self._next = time.monotonic()

    def wait(self):
        with self._lock:
            now = time.monotonic()
            due = self._next if self._next > now else now
            self._next = due + self._gap
        delay = due - time.monotonic()
        if delay > 0:
            time.sleep(delay)


class StormCoalescer:
    """Accumulate concurrent submissions into cohorts cut at an adaptive LOGICAL BREAK, then route each cohort as the
    COMBO (pace sustainable realtime + batch the overflow), resolving every future exactly once. Execution injected."""

    # Class-level default so the exit-hook flag reads safe however the object was
    # constructed (a test may build a coalescer with __new__ and never run __init__);
    # __init__ and _reset_storm_coalescer_in_child replace it with per-instance state.
    # (_exit_stopped stays getattr-read in submit_request; _route/_batch_concurrency
    # are read only by the fork reset of WeakSet-registered, i.e. constructed, instances.)
    _exit_hook_registered = False

    def __init__(self, *, execute_realtime, execute_batch, batch_chunk_planner: Callable[[int, str], dict],
                 sustainable_rate_per_s, horizon_s,
                 idle_gap_s=0.01, max_wait_s=1.0, realtime_concurrency=8, route_concurrency=4,
                 batch_concurrency=4, provider="?", batch_refill_depth=1, realtime_timeout_for=None):
        if not callable(execute_realtime) or not callable(execute_batch) or not callable(batch_chunk_planner):
            raise ValueError("execute_realtime, execute_batch, and batch_chunk_planner are REQUIRED callables "
                             "(no silent default)")
        if not (sustainable_rate_per_s > 0 and math.isfinite(sustainable_rate_per_s)):
            raise ValueError("sustainable_rate_per_s must be a FINITE number > 0 (rpm/60 for the vendor); got %r "
                             "(inf/NaN would silently disable pacing)" % (sustainable_rate_per_s,))
        if not (horizon_s > 0 and math.isfinite(horizon_s)):
            raise ValueError("horizon_s must be a finite number > 0; got %r (<=0 collapses the realtime budget to 1)"
                             % (horizon_s,))
        if idle_gap_s <= 0 or max_wait_s <= 0:
            raise ValueError("idle_gap_s and max_wait_s must be > 0; got idle_gap_s=%r max_wait_s=%r"
                             % (idle_gap_s, max_wait_s))
        self._execute_realtime = execute_realtime
        self._realtime_timeout_for = realtime_timeout_for
        self._execute_batch = execute_batch
        self._batch_chunk_planner = batch_chunk_planner
        self.sustainable_rate_per_s = float(sustainable_rate_per_s)
        self.horizon_s = float(horizon_s)
        self.idle_gap_s = float(idle_gap_s)
        self.max_wait_s = float(max_wait_s)
        self.provider = provider
        self.batch_refill_depth = int(batch_refill_depth)
        self._pacer = _Pacer(self.sustainable_rate_per_s)
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._queue = []                 # list[_Pending] awaiting cohort assignment
        self._seq = 0
        self._stop = False
        self._planner = None
        self._exit_hook_registered = False
        # `_exit_stopped` is created by the exit hook itself (getattr-read in submit_request):
        # late submits after the interpreter-exit stop resolve, never raise.
        self._realtime_concurrency = int(realtime_concurrency)
        self._route_concurrency = int(route_concurrency)
        self._batch_concurrency = int(batch_concurrency)
        self._make_exit_bounded_pools()
        _storm_coalescer_instances.add(self)
        self._inflight = []              # routing/batch futures, so close() can drain to completion (N:N on shutdown)
        self._rt_reserved = []           # monotonic ts of realtime slots RESERVED in the rolling horizon (I20: reserve
                                         # realtime capacity ACROSS overlapping cohorts so a sustained fan overflows to
                                         # batch instead of getting a fresh full budget every cohort)
        # observability — honest, per-instance evidence the tests assert on (never spendguard's own logs)
        self.cohorts = 0
        self.realtime_served = 0
        self.realtime_429_rerouted = 0
        self.realtime_timeout_rerouted = 0
        self.batch_served = 0
        self.batch_jobs = 0
        self.close_abandoned = 0        # futures close() stopped waiting on at its drain deadline — SURFACED, never silent

    def _make_exit_bounded_pools(self):
        """(Re)create the three pools from the ONE package factory: workers are daemon and the
        interpreter never joins them at shutdown; the package exit coordinator stops them inside
        the shared exit grace. Called from __init__ and from the fork-child reset."""
        from spendguard.store.configuration import new_package_exit_bounded_executor
        self._rt_pool = new_package_exit_bounded_executor(max_workers=self._realtime_concurrency, thread_name_prefix="storm-rt")
        self._route_pool = new_package_exit_bounded_executor(max_workers=self._route_concurrency, thread_name_prefix="storm-route")
        self._batch_pool = new_package_exit_bounded_executor(max_workers=self._batch_concurrency, thread_name_prefix="storm-batch")

    @property
    def realtime_budget(self):
        """How many requests the sustainable rate can clear within the urgency horizon — the COMBO split point."""
        return max(1, int(self.sustainable_rate_per_s * self.horizon_s))

    def _available_realtime(self):
        """How much of the realtime budget is FREE right now, after subtracting realtime RESERVED by overlapping
        cohorts in the last horizon (I20). A sustained fan therefore shares one budget-per-horizon across cohorts —
        once it is spent, further cohorts route entirely to batch — instead of each cohort claiming a fresh full
        budget (which would grow the realtime backlog unboundedly and never engage batch)."""
        now = time.monotonic()
        with self._lock:
            self._rt_reserved = [t for t in self._rt_reserved if now - t < self.horizon_s]
            return max(0, self.realtime_budget - len(self._rt_reserved))

    def _reserve_realtime(self, n):
        """SETUP/TEST helper only — unconditionally add `n` reservations. The HOT PATH must use _claim_realtime (which
        checks-and-reserves atomically); a check-then-reserve against this would race two concurrent cohorts."""
        if n <= 0:
            return
        now = time.monotonic()
        with self._lock:
            self._rt_reserved.extend([now] * int(n))

    def _claim_realtime(self, n_requested):
        """Atomically reserve up to `n_requested` realtime slots from the rolling-horizon budget; returns how many were
        GRANTED (0..n_requested). ONE lock hold for prune+check+reserve, so two concurrent cohorts can NOT both observe
        the same free capacity and each claim it (the I20 check-then-reserve TOCTOU) — aggregate realtime across
        overlapping cohorts stays ≤ budget per horizon, so a sustained fan's overflow diverts to batch."""
        now = time.monotonic()
        with self._lock:
            self._rt_reserved = [t for t in self._rt_reserved if now - t < self.horizon_s]
            avail = max(0, self.realtime_budget - len(self._rt_reserved))
            grant = min(max(0, int(n_requested)), avail)
            if grant:
                self._rt_reserved.extend([now] * grant)
            return grant

    def is_idle(self):
        """True iff nothing is queued AND no routing/batch future is still running — i.e. close() would abandon no
        work. storm_route reads this before evicting a coalescer whose call-shape has gone quiet, so eviction can never
        strand an in-flight cohort. Checked under the same lock submit_request/_route_cohort mutate _queue/_inflight."""
        with self._lock:
            return not self._queue and not any(not f.done() for f in self._inflight)

    # ── submission ────────────────────────────────────────────────────────────────────────────────────────────
    def submit_request(self, req):
        """Enqueue one request; returns a Future resolved EXACTLY ONCE with its result dict. Thread-safe; lazily starts
        the background planner. After the interpreter-exit stop, a late submit resolves with the stopped outcome
        instead of raising (storm_route treats an admitted result as authoritative). (Named submit_request, not
        submit, to stay unique vs lane_queue.submit — see docs/NAME_REGISTRY: a coalescer method and a queue-enqueue
        function are different jobs.)"""
        rejected = []
        with self._cond:
            if self._stop:
                if getattr(self, "_exit_stopped", False):
                    # The interpreter-exit stop ran: no planner restarts, and a late
                    # caller on an exit path gets the stopped outcome resolved on its
                    # future rather than a raise (see stop_planner_at_exit).
                    late = _Pending(req, self._seq)   # cohort ordering is moot after the exit stop
                    rejected = [late]
                    result = late.future
                else:
                    raise RuntimeError("StormCoalescer is closed")
            else:
                p = _Pending(req, self._seq)
                result = p.future
                self._seq += 1
                self._queue.append(p)
                # Start the planner lazily, including after an unexpected planner exit.
                if self._planner is None or not self._planner.is_alive():
                    self._planner = threading.Thread(target=self._plan_loop, name="storm-planner", daemon=True)
                    if not self._exit_hook_registered:
                        from spendguard.store.configuration import (
                            EXIT_PHASE_PRODUCERS, register_configured_package_exit_stop,
                        )
                        self._exit_hook_registered = register_configured_package_exit_stop(
                            f"storm_planner_{id(self)}", EXIT_PHASE_PRODUCERS, self.stop_planner_at_exit)
                        if not self._exit_hook_registered:
                            self._exit_stopped = True
                            self._stop = True
                            rejected, self._queue = self._queue, []
                    if not rejected:
                        self._planner.start()
                if not rejected:
                    self._cond.notify()
        if rejected:
            self._resolve_error(rejected, "planner stopped")
        return result

    def submit_all(self, reqs):
        """Submit an iterable of requests at once (the one-caller fan shape); returns futures in submission order."""
        return [self.submit_request(r) for r in reqs]

    # ── the planner: accumulate a cohort at a LOGICAL BREAK, then hand it to routing (never block here) ──────────
    def _plan_loop(self):
        while True:
            cohort = None
            try:
                cohort = self._drain_cohort()
                if cohort is None:
                    return
                fut = self._route_pool.submit(self._route_cohort, cohort)
                fut.add_done_callback(lambda f, pends=cohort: self._resolve_cancelled_pool_work(
                    f, pends, "route job cancelled at pool stop"))
                fut.add_done_callback(self._drop_inflight)
                with self._lock:
                    self._inflight.append(fut)
            except BaseException:
                # the planner must NEVER die silently and strand pending futures (e.g. route pool shut down in a close
                # race, or a drain-loop fault). Resolve whatever it just drained AND anything still queued (an exception
                # inside _drain_cohort leaves the arrivals in _queue, never assigned to a cohort), then exit — close()
                # has set _stop, or a fresh planner restarts on the next submit_request (which also recovers the queue).
                stranded = list(cohort) if cohort else []
                with self._lock:
                    if self._queue:
                        stranded += self._queue
                        self._queue = []
                if stranded:
                    self._resolve_error(stranded, "planner stopped")
                return

    def _drop_inflight(self, fut):
        """Remove a completed route/batch future from _inflight (a done-callback) so a long-running coalescer does not
        leak one Future per cohort for its lifetime."""
        with self._lock:
            try:
                self._inflight.remove(fut)
            except ValueError:
                pass

    def _resolve_cancelled_pool_work(self, future, pends, msg):
        """Pool-future done-callback: a future CANCELLED before it ran (the package exit
        stop cancels queued pool work; a submit after the stop is refused already-cancelled)
        means its callable never executed, so the requests it carried would wait on a result
        that never comes. Resolve them now with the typed-error outcome. A future that ran
        is never cancelled, and _set resolves exactly once, so a raced resolution is safe."""
        if future.cancelled():
            self._resolve_error(pends, msg)

    def _drain_cohort(self):
        """Block for the first pending, then accumulate until the FIRST logical break: (a) quiescence — no new arrival
        within idle_gap; (b) max-wait ceiling; (c) early storm — already ≥ realtime_budget. Returns list[_Pending], or
        None to stop. The debounce (reset-on-arrival) is what cuts the cohort where it makes sense, never mid-fill."""
        with self._cond:
            while not self._queue and not self._stop:
                self._cond.wait()
            if self._stop and not self._queue:
                return None
            t0 = time.monotonic()
            while True:
                have = len(self._queue)
                if have >= self.realtime_budget:
                    break                                            # (c) already a storm — plan now, don't wait
                if time.monotonic() - t0 >= self.max_wait_s:
                    break                                            # (b) max-wait ceiling
                before = have
                self._cond.wait(timeout=self.idle_gap_s)
                if len(self._queue) == before and not self._stop:
                    break                                            # (a) quiescence — the burst has landed
                if self._stop:
                    break
            cohort, self._queue = self._queue, []
            return cohort

    # ── routing: the COMBO ──────────────────────────────────────────────────────────────────────────────────────
    def _route_cohort(self, cohort):
        with self._lock:
            self.cohorts += 1
        grant = self._claim_realtime(len(cohort))                  # I20: ATOMIC check-and-reserve (no cross-cohort TOCTOU)
        realtime = cohort[:grant]
        overflow = list(cohort[grant:])
        try:
            rt_reroute = self._run_realtime_paced(realtime)         # paced; returns items to re-route to batch (429 or error)
        except BaseException as e:                                  # e.g. realtime pool shut down during close — never strand
            self._resolve_error(realtime, "realtime: %s" % (str(e)[:120]))
            rt_reroute = []
        overflow.extend(rt_reroute)
        if overflow:
            try:
                fut = self._batch_pool.submit(self._run_batch_overflow, overflow, 0)   # batch may block minutes → own pool
                fut.add_done_callback(lambda f, pends=overflow: self._resolve_cancelled_pool_work(
                    f, pends, "batch job cancelled at pool stop"))
                fut.add_done_callback(self._drop_inflight)
                with self._lock:
                    self._inflight.append(fut)
            except RuntimeError as e:                               # batch pool already shut down → resolve, never hang overflow
                self._resolve_error(overflow, "batch pool closed: %s" % (str(e)[:80]))

    def _run_realtime_paced(self, pend):
        """Release each realtime call through the SHARED pacer (≤ sustainable rate across all cohorts), execute on the
        realtime pool, resolve served ones; RETURN the _Pending items to RE-ROUTE to batch — a 429/529 OR an error
        result (so no 429 ever surfaces AND a failed realtime call is retried via batch rather than silently resolved
        as a success, I4). Each worker handles its OWN outcome and NEVER raises out, so one failing call can neither
        abort the others nor lose a sibling's reroute (the single-exception-aborts-the-loop defect)."""
        if not pend:
            return []
        reroute = []
        rl_lock = threading.Lock()
        coordinator_timed_out_sequences = set()
        callback_budgets = [float(self._realtime_timeout_for(p.req)) if self._realtime_timeout_for else self.horizon_s
                            for p in pend]
        if not all(budget > 0 and math.isfinite(budget) for budget in callback_budgets):
            raise ValueError("realtime callback budget must be finite and positive")
        pacing_budget_s = (len(pend) - 1) / self.sustainable_rate_per_s
        attempt_deadlines = {}
        budgets_by_sequence = {p.seq: budget for p, budget in zip(pend, callback_budgets)}

        def _serve_one_realtime(p):
            try:
                self._pacer.wait()
                with rl_lock:
                    if p.seq in coordinator_timed_out_sequences:
                        return
                    request_deadline = getattr(p.req, "deadline_at", None) or math.inf
                    attempt_deadlines[p.seq] = min(time.monotonic() + budgets_by_sequence[p.seq], request_deadline)
                    if time.monotonic() >= request_deadline:
                        reroute.append(p)
                        return
                r = p.context.copy().run(self._execute_realtime, p.req)
            # Refusals are terminal: rerouting them could spend through a
            # different door and hide a billed ceiling or bound violation.
            except SpendGateRefused as e:
                self._set(p, e, "refused")
                return
            except BaseException as e:                              # a worker exception is THIS item's failure, not the cohort's
                r = {"text": None, "error": "realtime: %s" % (str(e)[:120]), "status_code": None}
            with rl_lock:
                if p.seq in coordinator_timed_out_sequences:
                    return                                            # coordinator handed this item to batch; never double-resolve
                if _is_rate_limited(r) or (isinstance(r, dict) and r.get("error")):
                    reroute.append(p)                              # 429 or error → batch (never surface, never silent success)
                    return
                with self._lock:
                    self.realtime_served += 1
                self._set(p, r, "realtime")

        futs = [self._rt_pool.submit(_serve_one_realtime, p) for p in pend]
        # Queue allowance accounts for occupied pool waves and pacing; it also bounds
        # workers that never start. It begins once the entire cohort is submitted.
        submitted_at = time.monotonic()
        realtime_timeout_count = 0
        pool_cancelled = []
        for index, (p, f) in enumerate(zip(pend, futs)):
            if f.cancelled():
                # The pool stop cancelled this call before it ran (or the submit was
                # refused after the stop): no worker owns it, so resolve it here rather
                # than wait out a queue allowance for an attempt that can never start.
                pool_cancelled.append(p)
                continue
            request_deadline = getattr(p.req, "deadline_at", None) or math.inf
            queue_deadline = min(submitted_at + pacing_budget_s
                                 + (index // self._realtime_concurrency + 1) * max(callback_budgets),
                                 request_deadline)
            # No separate attempt_started wait: the future wait inside await_realtime_attempt
            # already bounds a never-started attempt at queue_deadline (an attempt that begins
            # mid-wait is re-read under rl_lock), and unlike the event wait it wakes the MOMENT
            # the pool stop cancels this future — so a cancelled call resolves promptly instead
            # of sitting out its queue allowance on a result that can never come.
            if await_realtime_attempt(f, rl_lock, attempt_deadlines, queue_deadline, p.seq,
                                      coordinator_timed_out_sequences):
                reroute.append(p)
                realtime_timeout_count += 1
            elif f.cancelled():
                pool_cancelled.append(p)   # cancelled behind the coordinator's wait: same stranded case
        if pool_cancelled:
            self._resolve_error(pool_cancelled, "realtime call cancelled at pool stop")
        if reroute:
            with self._lock:
                self.realtime_429_rerouted += len(reroute) - realtime_timeout_count
                self.realtime_timeout_rerouted += realtime_timeout_count
        if realtime_timeout_count:
            import sys as _sys
            print("[spendguard] storm_coalescer realtime deadline reached for provider %s — REROUTED %d "
                  "hung/slow callback(s) to batch." % (self.provider, realtime_timeout_count), file=_sys.stderr)
        return reroute

    def _run_batch_overflow(self, pend, depth):
        """Submit the overflow to the injected batch path, chunked by the injected canonical planner, demuxing the
        output BY REQUEST ID — never positionally. Real Batch APIs return unordered and may drop/duplicate, so a
        positional zip corrupts demux (the Prompt 9 panel caught exactly this). Each _Pending's `seq` is its custom_id.
        A per-item failure (an error/rate-limit result, or a MISSING id) is ISOLATED (I19): only that id is refilled
        (bounded by batch_refill_depth), never its cohort-mates, and a succeeded sibling is never re-submitted (no
        double-spend, no I11/I15 corruption). Unknown ids in the output are quarantined (never assigned to anyone).
        Submissions are isolated per job before calling the executor: an exception may have side effects, so
        retrying a failed group by bisection could duplicate its successful siblings. Each exception therefore
        resolves only its own named request, with the complete exception and traceback."""
        if not pend:
            return
        failed = []
        # A throwing submitter may already have side effects. Isolate BEFORE submission,
        # rather than bisect/retry an ambiguous group and potentially double-bill siblings.
        # This also lets every batch retain the originating request's scope.
        # Never reuse another pending request's captured context for it.
        for group in ([pending_job] for pending_job in pend):
            if not group:
                continue
            by_id = {str(p.seq): p for p in group}           # seq is the stable custom_id for demux
            try:
                out = group[0].context.copy().run(self._execute_batch, [(str(p.seq), p.req) for p in group])
            except SpendGateRefused as e:
                self._set(group[0], e, "refused")
                continue
            except BaseException as e:                       # whole-submit failure: typed-error the group (never pending)
                _STORM_FAILURE_LOGGER.exception("storm batch job failed: ids=%s", list(by_id))
                self._resolve_error(list(by_id.values()), "batch submit ids=%r: %r\n%s" %
                                    (list(by_id), e, traceback.format_exc()))
                continue
            out = out if isinstance(out, dict) else {}
            with self._lock:
                self.batch_jobs += 1
            served = 0
            for cid, p in by_id.items():                     # demux BY ID — a missing/errored id is isolated, not zipped
                r = out.get(cid)
                if r is None or _is_rate_limited(r) or (isinstance(r, dict) and r.get("error")):
                    failed.append(p)
                else:
                    self._set(p, r, "batch")
                    served += 1
            with self._lock:
                self.batch_served += served
        if failed:
            if depth < self.batch_refill_depth:
                self._run_batch_overflow(failed, depth + 1)           # refill ONLY the failed ids (same custom_id → idempotent-ready)
            else:
                self._resolve_error(failed, "batch item unresolved after %d refill(s)" % self.batch_refill_depth)

    def _slice_by_chunks(self, pend):
        """Split `pend` into Batch-API-sized groups using the canonical planner (int COUNTS). Covers [0,len) exactly —
        the tail is always included even if the plan under-counts (I14: union == overflow, no drop)."""
        plan = self._batch_chunk_planner(len(pend), self.provider)
        counts = [c for c in (plan.get("chunks") or []) if isinstance(c, int) and c > 0]
        groups, i = [], 0
        for n in counts:
            if i >= len(pend):
                break
            groups.append(pend[i:i + n])
            i += n
        if i < len(pend):
            groups.append(pend[i:])                                  # never drop the tail
        return groups or [pend]

    # ── future resolution (exactly once) ─────────────────────────────────────────────────────────────────────────
    def _set(self, p, r, via):
        # set_result raises InvalidStateError if a RACING path already resolved this future — swallow it so resolution
        # is idempotent and exactly-once under concurrency (the check-then-set TOCTOU would crash the worker instead).
        try:
            resolve = p.future.set_exception if isinstance(r, SpendGateRefused) else p.future.set_result
            resolve(r | {"served_via": via} if isinstance(r, dict) else r)
        except InvalidStateError:
            pass

    def _resolve_error(self, pends, msg):
        for p in pends:
            self._set(p, {"text": None, "error": "coalescer: %s" % msg, "provider": self.provider,
                          "status_code": None}, "error")

    def _reset_storm_coalescer_in_child(self):
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._queue = []
        self._inflight = []
        self._planner = None
        self._stop = False
        self._exit_stopped = False
        self._exit_hook_registered = False
        self._make_exit_bounded_pools()

    def stop_planner_at_exit(self, deadline=None):
        """Stop planner admission; let already submitted pool work finish as before."""
        with self._cond:
            self._exit_stopped = True
            self._stop = True
            planner = self._planner
            self._cond.notify_all()
        from spendguard.store.configuration import join_package_exit_thread
        join_package_exit_thread(planner, deadline)

    def close(self, wait=True, drain_timeout_s=None):
        """Stop accepting work, let the planner exit, and (if wait) DRAIN in-flight routing/batch work so every future
        is resolved before shutdown (N:N on shutdown) — BOUNDED by drain_timeout_s so a HUNG batch can never hang
        close() itself (the sync→async guard applies to shutdown too). On timeout, stop waiting and shut the pools down
        without blocking; a stuck worker is a daemon thread that dies with the process. Idempotent."""
        with self._cond:
            if self._stop:
                return
            self._stop = True
            self._cond.notify_all()
        deadline = (time.monotonic() + float(drain_timeout_s if drain_timeout_s is not None
                                             else (self.max_wait_s * 3 + 10.0))) if wait else None
        if getattr(self._planner, "ident", None) is not None:
            # A planner whose start failed (ident is None) is skipped: joining a
            # never-started thread raises.
            self._planner.join(timeout=(max(0.0, deadline - time.monotonic()) if deadline else None))
        timed_out = False
        if wait:
            # Do NOT clear _inflight — a route future appends its batch future LATER (after it completes), so clearing
            # the snapshot would lose that work and let a transient-empty list break the loop early (then a wait=True
            # pool shutdown would block on the hung batch anyway). Instead keep _inflight authoritative (the
            # done-callback prunes finished futures), bound everything by the WALL-CLOCK deadline, and grace-recheck
            # the empty case once for the append race.
            while True:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                with self._lock:
                    fs = [f for f in self._inflight if not f.done()]
                if not fs:
                    time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))   # grace: a route future may still append a batch future
                    with self._lock:
                        fs = [f for f in self._inflight if not f.done()]
                    if not fs:
                        break                                      # truly idle — all route + batch work resolved
                    continue
                for f in fs:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    try:
                        f.result(timeout=remaining)
                    except BaseException:
                        pass                                       # a hung/errored future must not hang close()
                if timed_out:
                    break
            if timed_out:
                with self._lock:
                    self.close_abandoned = sum(1 for g in self._inflight if not g.done())
        if timed_out:
            # SURFACE the abandonment — a silent timeout-cap would hide a hung batch (the coding:python finding). The
            # caller already holds every result (collected or typed-backpressure above); these futures resolve late or
            # not at all, and `close_abandoned` records how many for the caller/metrics to see.
            import sys as _sys
            print("[spendguard] storm_coalescer.close(): drain deadline reached — ABANDONED %d in-flight future(s) "
                  "(a hung/slow batch worker); shutting pools down without waiting on it." % self.close_abandoned,
                  file=_sys.stderr)
        _wait_pools = wait and not timed_out                       # on a hung worker, do NOT block shutdown on it
        self._route_pool.shutdown(wait=_wait_pools)
        self._batch_pool.shutdown(wait=_wait_pools)
        self._rt_pool.shutdown(wait=_wait_pools)
