"""Load-balance across subscription LANES by per-plan UTILISATION — the proactive brain of "use every flat-fee plan
well". This layer only SENSES: which plans are HOT (saturated, shed FROM) vs IDLE (spare capacity, absorb overflow).
The routing decision and the dispatch wiring build on top (separately), and the acceptable-substitute set is
model-proposed + confirmed once (Stage B).

HONESTY (stated, not papered over): utilisation here is spendguard's OWN est-VALUE ÷ the flat plan fee — what the
subscription-covered usage WOULD have cost at API rates against what you pay. It is NOT the provider's true
remaining quota (Anthropic Max weekly/5h limits are not API-exposed), so it is a capacity-UTILISATION signal, not a
quota gauge. The reactive lane error stays the hard exhaustion backstop; this is the pacing layer that fills idle
paid capacity. Ash's conversation-mining idea (limit-signals in Claude Code transcripts) will SHARPEN this later.

Numbers come from the receipt's OWN per-source est-value cache, re-windowed the same way — so they MATCH the receipt
rather than being a parallel computation that could disagree.
"""
import threading as _settlement_threading
import os as _settlement_os

from spendguard.generate.execution import execution_accessors as _execution_accessors
from spendguard.store.reference_data import reference_data_accessors as _reference_data_accessors
from ... import config, bulk_resilience
from .lane_fan_coordination import (FanAdmissionClock, _FAN_ADMISSION_REFUSED, _fan_runtime_dependencies,
                                    fan_hedging_enabled, fan_lane_capacities, run_hedged_lane_attempt)


BulkResilienceRefused = bulk_resilience.BulkResilienceRefused
LEGACY_PAID_FAN_WIDTH = 24


def resolve_delegate_served_model(vendor, model, lane):
    """Resolve a delegate's configured model through the shared vendor-call path."""
    from ... import vendor_call as _delegate_vendor_call
    return _delegate_vendor_call.resolve_delegate_model_successor(vendor, model, lane)


def _lane_balance_quota_cost():
    """Load lane quota helpers when routing needs quota information."""
    from spendguard.analyze.treasury import lane_quota_cost
    return lane_quota_cost


def plan_redirect_token_costs(intent):
    """Read measured per-lane call costs for a substitutable plan redirect."""
    _shared_lane_quota_cost = _lane_balance_quota_cost()
    return _shared_lane_quota_cost.measured_lane_token_cost(intent)


def confirmed_plan_redirects(intent, primary, ready, lane_rows):
    """Find confirmed substitutes and rank their ready lanes by headroom."""
    from ... import route_utility

    candidates = []
    for candidate in substitutes_for(intent):
        provider = _execution_accessors.resolve_provider_for(candidate)
        lane = _execution_accessors.resolve__LANES().get(provider, (None,))[0]
        if lane and lane != primary and ready(lane):
            candidates.append((lane, candidate))
    if not candidates:
        return [], []
    snapshot = {row["lane"]: row for row in lane_rows}
    ranked = route_utility.rank_lanes([
        snapshot.get(lane, {"lane": lane, "provider": _reference_data_accessors.resolve_lane_provider(lane),
                            "known": False, "remaining_pct": None, "reset_ts": None})
        for lane, _model in candidates])
    order = {row["lane"]: position for position, row in enumerate(ranked) if row.get("available")}
    eligible = sorted((item for item in candidates if item[0] in order), key=lambda item: order[item[0]])
    return eligible, ranked


def plan_redirect_candidate_admitted(lane, candidate, primary, ready, token_costs,
                                     auth_over_quota, share_failures, share_excluded):
    """Keep a protected alternative out of subsequent admission choices."""
    _shared_lane_quota_cost = _lane_balance_quota_cost()
    projected_tokens = (token_costs.get(lane) or {}).get("tokens_per_call")
    if projected_tokens is None:
        return True
    eligible_lanes = sum(other != primary and ready(other)
                         for other in _reference_data_accessors.resolve_lanes())
    refusal = _shared_lane_quota_cost.handle_alternative_plan_share(
        lane=lane, model=candidate, eligible_lanes=eligible_lanes,
        projected_tokens=projected_tokens,
        token_costs={lane: token_costs[lane]} if lane in token_costs else None,
        auth_over_quota=auth_over_quota)
    if refusal:
        share_failures.append(refusal)
        share_excluded.add(lane)
        return False
    return True


def restore_bulk_worker_call_context(task_runner):
    """Leave a reused bulk worker's call context as each task found it."""
    from functools import wraps
    from spendguard.store.call_corpus import call_corpus_accessors as call_accessors

    @wraps(task_runner)
    def run_bulk_task_with_restored_context(*args, **kwargs):
        entry_context = dict(call_accessors.resolve_calls_current() or {})
        try:
            return task_runner(*args, **kwargs)
        finally:
            call_accessors._local.ctx = entry_context

    return run_bulk_task_with_restored_context


# Thresholds are CONFIG, never hardcoded: a plan whose est-value is below IDLE_RATIO of its fee has spare capacity;
# above HOT_RATIO of its fee it is saturated. Defaults are starting points, tunable per `advisor.lane_*_ratio`.
IDLE_RATIO_DEFAULT = 0.5
HOT_RATIO_DEFAULT = 1.5

# route_decision is PROMPT-FREE by design (registry + utilisation only), but ranking metered substitutes by cost
# needs a call size. These give a stable per-unit-price PROXY for that ranking (cheaper-per-token wins); the ACTUAL
# call is billed exactly by the provider, so the proxy only affects WHICH cheap substitute is picked, never the $
# recorded. Config: advisor.route_est_in / route_est_out.
ROUTE_EST_IN_DEFAULT = 2000
ROUTE_EST_OUT_DEFAULT = 500


def resolve_bulk_output_token_estimate(intent, out_est=None):
    """Return one output-token estimate for a workload, independent of the model used to price it."""
    import spendguard.manage.admission.admission_accessors as bulkgate

    measured = bulkgate.resolve_maxtokens(intent)
    if measured.get("p99"):
        return int(measured["p99"]), f"measured p99 (n={measured.get('n')})"
    if out_est is not None:
        return int(out_est), "caller out_est"
    configured = config._cfg_get("advisor", "route_est_out", None)
    return int(configured or ROUTE_EST_OUT_DEFAULT), "config nominal (no measured p99 yet)"

# A lane task can spend one deadline waiting for a dispatch slot and another deadline in the provider call. The fan
# allows another quarter of that composed bound for thread scheduling and result hand-off; this margin is deliberately
# outside the provider budget, so a call completing at its own deadline is not falsely timed out.
BULK_DELEGATE_DEFAULT_DEADLINE_S = 120.0
BULK_TASK_DEADLINE_PHASE_COUNT = 2
BULK_COORDINATOR_SCHEDULING_MARGIN = 1.25
SETTLEMENT_CALLBACK_WORKERS = 4


class _SettlementCallbackExecutor:
    """Run callbacks with replaceable slots and a bound on abandoned threads."""

    # Class-level defaults so the exit state reads safe however the object was
    # constructed (a test may build an executor with __new__ and never run __init__);
    # __init__ replaces them with per-instance state.
    _stopping = _settlement_threading.Event()
    _inflight = {}
    _callback_threads = ()
    _workers = ()

    def __init__(self):
        from collections import deque
        import threading

        self._tasks = deque()
        self._pending = {}
        self._abandoned = set()
        self._timed_out_count = 0
        self._abandoned_cap = max(1, int(config._cfg_get(
            "advisor", "settlement_callback_abandoned_cap", config.SETTLEMENT_CALLBACK_ABANDONED_CAP_DEFAULT)))
        self._condition = threading.Condition()
        self._stopping = threading.Event()
        self._inflight = {}   # finished event -> task token, for exit-cutoff accounting
        self._callback_threads = set()
        self._workers = [threading.Thread(target=self._run_settlement_tasks,
                                          name="spendguard-settlement-worker", daemon=True)
                         for _ in range(SETTLEMENT_CALLBACK_WORKERS)]

        from spendguard.store.configuration import (
            EXIT_PHASE_PRODUCERS, register_configured_package_exit_stop,
        )
        if register_configured_package_exit_stop(f"settlement_callbacks_{id(self)}", EXIT_PHASE_PRODUCERS,
                                                 self.stop_settlement_callbacks):
            self.start_settlement_workers()
        else:
            self.stop_settlement_callbacks()

    def start_settlement_workers(self):
        for worker in self._workers:
            worker.start()

    def _run_settlement_tasks(self):
        import threading
        import time

        while True:
            with self._condition:
                while (not self._tasks or len(self._abandoned) >= self._abandoned_cap) \
                        and not self._stopping.is_set():
                    self._condition.wait()
                if not self._tasks:
                    # The queue is drained; only the exit stop remains.
                    return
                token, task, deadline = self._tasks.popleft()
            finished = threading.Event()

            def run_callback(callback=task, callback_token=token, done=finished):
                try:
                    callback()
                finally:
                    with self._condition:
                        self._pending.pop(callback_token, None)
                        self._abandoned.discard(callback_token)
                        self._callback_threads.discard(threading.current_thread())
                        done.set()
                        self._condition.notify_all()

            callback_thread = threading.Thread(target=run_callback,
                                               name="spendguard-settlement-callback", daemon=True)
            with self._condition:
                self._callback_threads.add(callback_thread)
                self._inflight[finished] = token
            callback_thread.start()
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            completed = finished.wait(remaining)
            with self._condition:
                self._inflight.pop(finished, None)
            if not completed:
                with self._condition:
                    if token in self._pending:
                        self._abandoned.add(token)
                        self._timed_out_count += 1
                        self._condition.notify_all()

    def stop_settlement_callbacks(self, deadline=None):
        """Stop admission, drain queued tasks, and bound callback joins."""
        with self._condition:
            self._stopping.set()
            self._condition.notify_all()
            workers = list(self._workers)
            inflight = list(self._inflight.items())
        for finished, token in inflight:
            with self._condition:
                if token in self._pending:
                    # Cut off at the exit grace: the callback did NOT finish, so it
                    # is recorded abandoned (like a deadline timeout), never settled.
                    self._abandoned.add(token)
                    self._timed_out_count += 1
                    self._condition.notify_all()
            finished.set()
        from spendguard.store.configuration import join_package_exit_thread
        for worker in workers:
            join_package_exit_thread(worker, deadline)
        with self._condition:
            callbacks = list(self._callback_threads)
        for callback in callbacks:
            join_package_exit_thread(callback, deadline)

    def submit_settlement(self, task, deadline_s=None):
        import time

        with self._condition:
            if self._stopping.is_set():
                # After the interpreter-exit stop, no worker will drain the queue;
                # run the settlement inline so it is never silently dropped.
                run_inline = True
            else:
                run_inline = False
                token = object()
                self._pending[token] = time.monotonic()
                deadline = None if deadline_s is None else time.monotonic() + max(0.0, deadline_s)
                self._tasks.append((token, task, deadline))
                self._condition.notify_all()
        if run_inline:
            task()

    def settlement_backlog(self):
        import time

        with self._condition:
            count = len(self._pending)
            age = max(0.0, time.monotonic() - next(iter(self._pending.values()))) if count else 0.0
            abandoned = len(self._abandoned)
            health = {"count": count, "oldest_age_s": age, "abandoned": abandoned,
                      "callback_timeout_count": self._timed_out_count}
            if abandoned >= self._abandoned_cap:
                health.update(status="RED", reason="settlement_callback_abandoned_cap")
            return health


_settlement_callback_executor = None


def _reset_settlement_executor_in_child():
    global _settlement_callback_executor, _settlement_executor_lock
    _settlement_callback_executor = None
    _settlement_executor_lock = _settlement_threading.Lock()


if hasattr(_settlement_os, "register_at_fork"):
    _settlement_os.register_at_fork(after_in_child=_reset_settlement_executor_in_child)


def _shared_settlement_callback_executor():
    """Create the shared executor once, including under concurrent fan coordinators."""
    global _settlement_callback_executor
    with _settlement_executor_lock:
        if _settlement_callback_executor is None:
            _settlement_callback_executor = _SettlementCallbackExecutor()
        return _settlement_callback_executor


_settlement_executor_lock = _settlement_threading.Lock()


def settlement_backlog_health():
    """Report outstanding settlement callbacks in this process without starting the pool.

    The executor-pool exit record (pools cut off at the exit grace, calls
    abandoned, factory fallback degradation) lives with the package exit
    coordinator and is merged here — the ONE place the abandoned count is
    surfaced — rather than inventing a second record.
    """
    with _settlement_executor_lock:
        executor = _settlement_callback_executor
    health = dict(executor.settlement_backlog()) if executor else {"count": 0, "oldest_age_s": 0.0}
    from spendguard.store.configuration import package_exit_pool_health
    health["executor_pools"] = package_exit_pool_health()
    return health


def _bulk_sized_lane_deadline(lane, model, prompt, intent, base_s):
    """Size a lane deadline from its configured throughput and measured latency."""
    rates = config._cfg_get("advisor", "bulk_lane_tokens_per_second", {}) or {}
    rate = float(rates.get(lane, config._cfg_get("advisor", "bulk_default_tokens_per_second",
                                                 config.BULK_LANE_DEFAULT_TOKENS_PER_SECOND)))
    # The ceiling is the ONE lane-deadline-ceiling concept, resolved where the plan route resolves it
    # (config.lane_deadline_ceiling_s): per-lane override, else the bulk_deadline_ceiling_s default.
    ceiling = config.lane_deadline_ceiling_s(lane)
    if rate <= 0:
        raise ValueError("bulk lane throughput must be positive")
    tokens = _execution_accessors.resolve__count_tokens(prompt, model)
    measured, _basis = _execution_accessors.resolve_deadline_for(
        model, intent=intent, in_chars=len(prompt), default_s=base_s)
    return min(ceiling, max(float(measured or base_s), float(base_s) + tokens / rate))


def _bulk_task_coordinator_bound_s(deadline_s):
    """Finite acquire-plus-call bound; an expired caller deadline stays expired."""
    import math

    try:
        effective_deadline_s = float(deadline_s)
    except (TypeError, ValueError):
        effective_deadline_s = BULK_DELEGATE_DEFAULT_DEADLINE_S
    if not math.isfinite(effective_deadline_s):
        effective_deadline_s = BULK_DELEGATE_DEFAULT_DEADLINE_S
    return max(0.0, effective_deadline_s) * BULK_TASK_DEADLINE_PHASE_COUNT


def _settle_callback_with_bound(callback, index, row, bound_s):
    """Run a settlement callback without allowing it to hold the fan indefinitely."""
    import contextvars
    import threading

    finished = threading.Event()
    failures = []

    def invoke_settlement_callback():
        try:
            callback(index, row)
        except BaseException as exc:
            if isinstance(exc, Exception):
                row["settlement_exception"] = type(exc).__name__
            failures.append(exc)
        finally:
            finished.set()

    callback_context = contextvars.copy_context()
    executor = _shared_settlement_callback_executor()
    executor.submit_settlement(lambda: callback_context.run(invoke_settlement_callback), bound_s)
    if not finished.wait(bound_s):
        row["settlement_failure"] = "callback_timeout"
        backlog = executor.settlement_backlog()
        if backlog["count"]:
            row["settlement_backlog"] = backlog
    elif failures:
        failure = failures[0]
        if not isinstance(failure, Exception):
            raise failure
        row["settlement_failure"] = f"callback_exception: {type(failure).__name__}"


def _bulk_fan_coordinator_bound_s(deadline_s, task_count, worker_count):
    """Bound a chunk by its serialized worker waves, each allowed the complete task coordinator bound."""
    import math
    bounded_worker_count = max(1, int(worker_count))
    wave_count = max(1, math.ceil(int(task_count) / bounded_worker_count))
    return wave_count * _bulk_task_coordinator_bound_s(deadline_s) * BULK_COORDINATOR_SCHEDULING_MARGIN


def _utilization_ratio_setting(name, default):
    # Delegates to the ONE advisor-float reader (config.advisor_float), which uses `v is None` (NOT `v or default`) so
    # an explicit 0 is honored — a configured margin/ratio of 0 must not be silently replaced by the default.
    return config.advisor_float(name, default)


_resilience_min_units = bulk_resilience._resilience_min_units


def _recent_calls_by_lane(hours=24):
    """Per-lane CALL COUNT in the last `hours` — the load signal the $-value utilisation MISSES. A cheap model
    (glm / gemini-flash) does thousands of calls for a few dollars of est-value, so est-value ÷ fee reads it IDLE
    while its plan's real quota (calls / tokens) is being spent. Call volume is the honest 'how hard is this plan
    being worked' proxy when the provider's true quota isn't API-exposed — it is what stops the router piling
    every overflow onto the cheapest-$ lane. Best-effort → {} on any error (the caller then falls back to the
    $-value order, never breaks)."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_lane_recent_counts as read_lane_recent_counts
    try:
        rows = read_lane_recent_counts(hours)
        return {row[0]: int(row[1]) for row in rows}
    except Exception:
        return {}


def _lane_fee(lane, n_lanes, total_fee):
    """(fee, exact) per-lane MONTHLY fee. An explicit `subscription.lane_plans` {lane: usd} map wins (exact); else the
    total plan fee split evenly across the lanes (approximate — flagged, never presented as exact). No dollar literal
    lives here — the number is always config-derived."""
    lp = config._cfg_get("subscription", "lane_plans", None) or {}
    if isinstance(lp, dict) and lp.get(lane) is not None:
        try:
            return float(lp[lane]), True
        except (TypeError, ValueError):
            pass
    return (float(total_fee) / max(1, int(n_lanes))), False


def lane_utilization():
    """Per-lane est-value THIS MONTH and its utilisation vs the plan fee, so the router — and the user — can see which
    subscription plans are HOT and which are IDLE.

    Returns {"lanes": [{lane, provider, est_value_month, plan_fee, utilization, fee_exact, state, fresh}], "total_fee",
    "fee_is_default", "asof"}, state ∈ {idle, warm, hot}. Reuses receipt._receipt_aggregate_cache_path / _rewindow / _plan_usd so the
    figures equal the receipt's (and inherit its stale-cache guard: `fresh=False` means the number could be a frozen
    earlier-month value and must be refreshed, never shown as current)."""
    from ...analyze.spend_reporting import spend_reporting_accessors
    import json
    try:
        data = json.loads(spend_reporting_accessors.resolve__receipt_aggregate_cache_path().read_text()).get(
            "est_value_by_source") or {}
    except Exception:
        data = {}                                         # no cache yet → every lane reads as idle (nothing recorded)
    total_fee, fee_default = spend_reporting_accessors.resolve__plan_usd()
    idle_r, hot_r = _utilization_ratio_setting("lane_idle_ratio", IDLE_RATIO_DEFAULT), _utilization_ratio_setting("lane_hot_ratio", HOT_RATIO_DEFAULT)
    # LANE -> provider from the ONE source of truth (_execution_accessors.resolve__LANES()); the est-value SOURCE string is the lane name.
    lane_prov = {lane: prov for prov, (lane, _mod) in _execution_accessors.resolve__LANES().items()}
    lanes = sorted(lane_prov)
    recent = _recent_calls_by_lane(24)                    # volume signal the $-gauge misses (cheap lanes read idle)
    out = []
    for lane in lanes:
        rec = data.get(lane) or {}
        wins, fresh = spend_reporting_accessors.resolve__rewindow(rec) if rec else ({"month": 0.0}, True)
        ev = float(wins.get("month") or 0.0)
        fee, fee_exact = _lane_fee(lane, len(lanes), total_fee)
        util = (ev / fee) if fee else None
        state = ("hot" if util is not None and util >= hot_r else
                 "idle" if util is not None and util < idle_r else "warm")
        out.append({"lane": lane, "provider": lane_prov[lane], "est_value_month": round(ev, 2),
                    "plan_fee": round(fee, 2), "utilization": (round(util, 3) if util is not None else None),
                    "calls_recent": int(recent.get(lane, 0)),   # 24h call VOLUME — the load-balance ordering key
                    "fee_exact": fee_exact, "state": state, "fresh": fresh})
    return {"lanes": out, "total_fee": round(float(total_fee), 2), "fee_is_default": fee_default,
            "asof": spend_reporting_accessors.resolve__windows()[0]}


def hot_lanes():
    """Lanes that are saturated (shed work FROM these)."""
    return [l["lane"] for l in lane_utilization()["lanes"] if l["state"] == "hot"]


def idle_lanes():
    """Lanes with spare capacity (route overflow TO these), BEST-first — the order the router prefers. Ordered by
    real quota UTILITY where the provider exposes headroom (route_utility.rank_lanes over the persisted
    lanes.lane_headroom snapshot — more remaining × sooner-reset urgency, so a plan whose window resets soon with
    room is drained first, use-it-or-lose-it), and by recent CALL VOLUME for lanes whose quota is UNKNOWN (a cheap
    lane doing thousands of calls reads idle on the $ gauge but is spending its plan; volume spreads those). Cooling
    lanes are excluded. NO CLI call in this hot path — the snapshot is read from disk (refreshed out-of-band); with
    no snapshot yet, every lane is 'unknown' and this degrades EXACTLY to the old volume-only order."""
    from spendguard.platform import platform_accessors as _platform_accessors
    from ... import route_utility
    idle = [l for l in lane_utilization()["lanes"] if l["state"] == "idle"]
    # unknown-headroom lanes keep the volume proxy: pre-sort by it so rank_lanes preserves that order for the Nones
    idle = sorted(idle, key=lambda l: (l.get("calls_recent", 0), l["utilization"] if l["utilization"] is not None else 0.0))
    snap = {r["lane"]: r for r in _platform_accessors.resolve_lane_headroom(do_fetch=False)}
    rows = [snap.get(l["lane"], {"lane": l["lane"], "provider": l["provider"], "known": False,
                                 "remaining_pct": None, "reset_ts": None}) for l in idle]
    from ... import lane_economics
    # A prompt-metered lane whose SELF-USE cap is reached is held back from discretionary overflow — its stops-dead
    # prompt budget is reserved for real coding (spendguard only spends what it can see it spending).
    return [d["lane"] for d in route_utility.rank_lanes(rows)
            if d["available"] and not lane_economics.prompt_lane_reserved(d["lane"])]


# ── the CONFIRMED-substitute registry (Part 2 authorization = "model proposes, you confirm once") ──────────────────
# A JSON store keyed by INTENT → {confirmed:[provider:model], pending:[…], primary_model, proposed_by}. Only CONFIRMED
# substitutes are ever used to route; PENDING are model-proposals awaiting Ash's one-time confirm. Kept out of the
# spend DB (small, human-facing config) and written through the one JSON writer so a concurrent write can't shear it.
import json as _json


def _registry_path():
    return config.HOME / "lane_substitutes.json"


def _registry():
    try:
        return _json.loads(_registry_path().read_text())
    except Exception:
        return {}                                          # absent/corrupt → empty → substitution simply OFF (safe)


def substitutes_for(intent):
    """CONFIRMED acceptable substitute 'provider:model' specs for this intent, in preference order (or [])."""
    return list((_registry().get(intent) or {}).get("confirmed") or [])


def pending_for(intent):
    """Model-PROPOSED substitutes awaiting confirmation (not yet usable by the router)."""
    return list((_registry().get(intent) or {}).get("pending") or [])


def record_proposal(intent, primary_model, proposals, proposed_by=""):
    """Record model-proposed substitutes as PENDING — NOT usable until confirmed. De-dupes; never promotes to
    confirmed on its own (that is the human 'confirm once' step)."""
    def _add_pending(d):
        e = d.setdefault(intent, {})
        e["primary_model"] = primary_model
        e["pending"] = list(dict.fromkeys([*(e.get("pending") or []), *proposals]))
        e["proposed_by"] = proposed_by or e.get("proposed_by", "")
    config.update_json(_registry_path(), _add_pending, reason="lane-substitute-proposal",
                       quarantine_unparseable=True)   # rebuildable registry: recover a corrupt file, never a silent decline
    return pending_for(intent)


def confirm_substitute(intent, substitute):
    """The 'confirm once' step: promote one proposed substitute to CONFIRMED so the router may use it. Idempotent."""
    def _promote_confirmed(d):
        e = d.setdefault(intent, {})
        e["confirmed"] = list(dict.fromkeys([*(e.get("confirmed") or []), substitute]))
        e["pending"] = [p for p in (e.get("pending") or []) if p != substitute]
    config.update_json(_registry_path(), _promote_confirmed, reason="lane-substitute-confirm",
                       quarantine_unparseable=True)   # rebuildable registry: recover a corrupt file, never a silent decline
    return substitutes_for(intent)


def delegate(task, system=None, lanes=None, reasoning="low", max_tokens=None, intent=None,
             enqueue=False, priority=None, schema=None, refuse_billed=False):
    """Offload one task to the cheapest VIABLE idle subscription lane and return the answer — so heavy work runs $0
    on an idle plan while the orchestrator (e.g. this Claude Code session) spends nothing but coordination.

    enqueue=True instead DURABLY QUEUES the task (at `priority`, default INTERACTIVE so it drains ahead of bulk
    backfill) for the drainer to run later on an idle lane, and returns {queued: id, ...} without running it — the
    right call under high utilization or for fire-and-forget work (the drainer, `spendguard lanes --drain`, empties
    it onto idle plans at $0).

    Picks from the viable delegation lanes (config `advisor.delegate_lanes`, default the ones MEASURED fast + $0:
    gemini, zai — codex is EXCLUDED, its CLI is an agent, >75s on a real prompt → metered fallback), LEAST-UTILISED
    first, running each lane's model from `advisor.lane_models` at LOW reasoning (gemini-HIGH returns EMPTY — hidden
    reasoning eats the budget, so lane_models should point gemini at a `-low` variant). EMPTY or errored output is a
    FAILURE → fall through to the next lane; billed fallback is NOT silent (a lane that answered via the metered API
    is flagged `billed=True`). Returns {text, lane, model, cost, billed, executor, tried} or {text:None, error, tried}.
    The model that answered is the one recorded — attribution stays honest.

    `schema` (a JSON Schema) forces STRUCTURED output — threaded to _execution_accessors.resolve_call, which folds the shape into the
    lane's prompt, validates the reply locally (output_contract), and falls back to that model's metered API (strict
    on OpenAI/Anthropic) if a lane's output is off-shape. The JSON answer stays in `text`. (A schema request skips
    the text-only lane bandit and uses this cheapest-idle path, which still gets adapters-level lane arbitrage.)"""
    _shared_lane_quota_cost = _lane_balance_quota_cost()
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    intent = intent or "spendguard:delegate"
    if enqueue:                                   # durable fire-and-forget: park it for the drainer, don't run now
        from ... import lane_queue
        pri = lane_queue.PRIORITY_INTERACTIVE if priority is None else int(priority)
        qid = lane_queue.enqueue(intent, task, system=system, reasoning=reasoning, priority=pri)
        return {"queued": qid, "intent": intent, "priority": pri, "text": None, "lane": None,
                "error": None if qid else "enqueue failed"}
    viable = list(lanes or config._cfg_get("advisor", "delegate_lanes", None) or ["gemini", "zai-coding"])
    lm = config._cfg_get("advisor", "lane_models", None) or {}
    prov_of = {ln: prov for prov, (ln, _m) in _execution_accessors.resolve__LANES().items()}
    eligible = [lane for lane in viable if isinstance(lm, dict) and lm.get(lane) and prov_of.get(lane)]
    bandit_share_failures = []
    # LEARNED routing: with the bandit enabled (advisor.lane_bandit) it picks the lane by what it has LEARNED wins
    # for THIS intent — equal-start → bake-off-judge → exploit — instead of the static cheapest-idle heuristic below,
    # and echoes which lane served. Falls through to the heuristic if it had no live arm / none answered.
    if schema is None and lanes is None and str(config._cfg_get("advisor", "lane_bandit", False)).strip().lower() in ("1", "true", "yes", "on"):
        # bandit_call is TEXT-only — a schema request skips it and takes the _execution_accessors.resolve_call path below, which folds
        # the shape into the lane prompt, validates locally, and falls back to the (strict) API if off-shape.
        try:
            from ... import lane_bandit
            r = lane_bandit.bandit_call(intent, task, system=system, reasoning=reasoning, max_tokens=max_tokens)
            if r and r.get("text"):
                import sys as _sb
                print(f"[spendguard] 🎰 bandit → {r['lane']} · {r.get('use_name')} ({r.get('why')}) — $0 on-plan",
                      file=_sb.stderr)
                result = {"text": r["text"], "lane": r["lane"], "model": r.get("model") or r.get("use_name"), "cost": 0.0,
                          "billed": False, "executor": r["lane"], "tried": [r["lane"]], "bandit": True,
                          "in_tok_basis": r.get("in_tok_basis"), "prompt_consumption": r.get("prompt_consumption")}
                if r.get("substitution_notice"):
                    result["substitution_notice"] = r["substitution_notice"]
                return result
        except Exception as exc:
            import spendguard.manage.admission.admission_accessors as bandit_admission
            if isinstance(exc, _shared_lane_quota_cost.PlanQuotaRefusal):
                bandit_share_failures.append(_shared_lane_quota_cost.handle_alternative_plan_share(
                    error=exc, lane=getattr(exc, "lane", None), model=getattr(exc, "model", None),
                    eligible_lanes=len(eligible)))
            elif isinstance(exc, bandit_admission.resolve_deliberate_stop_types()):
                raise
    util = {l["lane"]: (l["utilization"] if l.get("utilization") is not None else 0.0)
            for l in lane_utilization()["lanes"]}
    bandit_refused_lanes = {failure["lane"] for failure in bandit_share_failures}
    order = sorted([l for l in viable if isinstance(lm, dict) and lm.get(l) and prov_of.get(l)
                    and l not in bandit_refused_lanes],
                   key=lambda l: util.get(l, 0.0))
    from spendguard.generate.execution import lane_carries_prompt, refuse_uncarriable_lane_prompt
    uncarried = [lane for lane in order if not lane_carries_prompt(lane, task, system)]
    order = [lane for lane in order if lane not in uncarried]
    # TIER by reasoning: a one-shot delegate at low/minimal effort takes the lane's CHEAP model, else its STRONG one.
    _tier = "cheap" if str(reasoning or "").strip().lower() in ("low", "minimal", "none", "") else "strong"
    tried = [failure["model"] for failure in bandit_share_failures]
    failures = list(bandit_share_failures)  # failures: why each tried lane gave no answer
    failures.extend({"lane": lane, "model": lane, **(refuse_uncarriable_lane_prompt(lane, task, system) or {"error": f"{lane} was not called: a prompt of this size already failed on it"})} for lane in uncarried)
    unresolved = []                                  # configured lanes whose model id could NOT be resolved — RECORDED
    #                                                  (named, not silently skipped) so a vanished lane is visible
    for lane in order:
        # lane_models[lane] is EITHER a plain model string (zai) OR a per-tier map {cheap,strong} (codex/claude-code/
        # gemini). Pick the tier's VALUE VERBATIM. Two things this must NOT do: (1) stringify the whole map into the id
        # — the old f"{prov}:{lm[lane]}" produced "openai:{'cheap':...}", which codex 400s ("model not supported with a
        # ChatGPT account") → an ~18s on-lane retry/backoff ladder; (2) strip a reasoning SUFFIX — a suffix lane
        # (gemini) encodes effort in the id itself ("gemini-3.8-flash-low"), and gemini-HIGH returns EMPTY, so the
        # verbatim spelling is load-bearing. A map with no entry for `_tier` falls back to strong/default/any.
        spec = lm.get(lane)
        if isinstance(spec, dict):
            base = spec.get(_tier) or spec.get("strong") or spec.get("default") or next(iter(spec.values()), None)
        else:
            base = spec
        if not base:                                 # no resolvable model → record the lane and move on (NEVER a
            unresolved.append(lane)                  #   silent drop: the caller must see a configured lane disappear)
            continue
        model = f"{prov_of[lane]}:{base}"
        tried.append(model)
        # Omitted budgets stay omitted; explicit caller values still reach adapters for its warning.
        budget_kwargs = {} if max_tokens is None else {"max_tokens": max_tokens}
        try:
            with _call_corpus_accessors.resolve_calls_context(intent=intent):
                r = _execution_accessors.resolve_call(model, task, system=system, reasoning=reasoning, sig=intent,
                                  schema=schema, no_metered_fallback=refuse_billed, **budget_kwargs)
        except Exception as exc:
            if not isinstance(exc, _shared_lane_quota_cost.PlanQuotaRefusal):
                raise
            failures.append(_shared_lane_quota_cost.handle_alternative_plan_share(
                error=exc, lane=lane, model=model, eligible_lanes=len(order) + len(bandit_share_failures)))
            continue
        txt = (r.get("text") or "").strip()
        if txt and not r.get("error"):
            result = {"text": txt, "lane": lane, "model": r.get("model") or model, "cost": r.get("cost"),
                      "billed": bool(r.get("cost")), "executor": r.get("executor"), "tried": tried,
                      "fell_from": r.get("fell_from"), "fallback_notice": r.get("fallback_notice"),
                      "in_tok_basis": r.get("in_tok_basis"), "prompt_consumption": r.get("prompt_consumption"),
                      "failures": failures}
            if "substitution_notice" in r:
                result["substitution_notice"] = r["substitution_notice"]
            return result
        failures.append({"lane": lane, "model": model, "error": r.get("error") or "no answer text",
                         "in_tok_basis": r.get("in_tok_basis"), "prompt_consumption": r.get("prompt_consumption")})
    # ABSENCE WITH COVERAGE (not a bare zero): `order` is every viable lane that HAD a configured model+provider and
    # was therefore attempted in the loop above; `tried` records the concrete model dispatched per attempt. A viable
    # lane that was DROPPED before the loop (no configured model / unknown provider) is a NAMED GAP, not a silent skip
    # — it is reported in `skipped_unconfigured` so "no lane answered" is distinguishable from "no lane was eligible".
    skipped_unconfigured = [l for l in viable if l not in order and l not in bandit_refused_lanes and l not in uncarried]
    return {"text": None, "lane": None, "model": None, "tried": tried, "failures": failures,
            "coverage": {"viable": list(viable), "attempted": [failure["lane"] for failure in bandit_share_failures] + list(order),
                         "skipped_unconfigured": skipped_unconfigured, "unresolved_model": unresolved, "over_carrying_limit": uncarried},
            "error": (f"no viable delegation lane answered — attempted {len(tried)}/{len(order) + len(bandit_refused_lanes)} eligible lane(s) "
                      f"(tried {tried or 'none'}); unresolved model (lane configured but no base id): "
                      f"{unresolved or 'none'}; skipped as unconfigured (no model+provider): "
                      f"{skipped_unconfigured or 'none — set advisor.lane_models {lane: model}'}"
                      + "".join(f"; {failure['model']}: {failure['error']}" for failure in failures))}


def _bulk_arms(intent, lanes=None):
    """One arm per VIABLE lane for a BULK job — each lane's BEST-winrate use-name for this intent (so bulk rides each
    lane's best reasoning variant). A lane is dropped ONLY if its best arm was TRIED and WON NOTHING (winrate 0 — a
    proven total loser for this intent); that is a natural boundary, not a tuned threshold. Untried lanes are kept
    optimistically (explore), cooling lanes skipped. Spreading bulk across every remaining good lane is what makes it
    fast — they run in PARALLEL — so this returns the whole good set, not a single winner."""
    from ... import lane_bandit
    st = lane_bandit.arm_stats(intent)
    best = {}
    for arm in _reference_data_accessors.resolve_arms(
            lanes or config._cfg_get("advisor", "delegate_lanes", None)):
        if lane_bandit._arm_cooling(*arm):
            continue
        s = st.get(arm) or {}
        wr = s.get("winrate")
        wr = 1.0 if wr is None else wr                # untried → optimistic, so a new lane still earns bulk work
        if s.get("trials") and wr <= 0.0:            # TRIED and won NOTHING for this intent → a proven loser, drop it
            continue
        cur = best.get(arm[0])
        if cur is None or wr > cur[0]:
            best[arm[0]] = (wr, arm)
    return [a for _wr, a in best.values()]


def quality_equivalent_free_substitutes(intent, primary_model, excluded=None, prompt=None, system=None):
    """Quality-proven $0 alternatives for a FUNGIBLE call, ordered by measured headroom.

    Quality equivalence is decided by the EXISTING best-value advisor over MEASURED cost/quality evidence, with an
    explicit "equivalent to the primary" quality bar; code only reads its structured `meets_bar` verdict. The result
    is intersected with the intent's propose→confirm registry, so neither an unapproved model nor a cold prior can
    enter failover. `route_utility.rank_lanes` then orders those agentically-approved arms by provider headroom.
    """
    from ... import advisor, route_utility
    from spendguard.platform import platform_accessors as _platform_accessors
    blocked = set(excluded or ())
    primary_provider = _execution_accessors.resolve_provider_for(primary_model)
    primary_lane = _execution_accessors.resolve__LANES().get(primary_provider, (None,))[0]
    confirmed = list(substitutes_for(intent))
    if not confirmed:
        return []
    verdict = advisor.recommend_models(
        intent, k=max(1, len(confirmed)), quality_bar=f"quality equivalent to {primary_model} for this intent",
        run=True)
    # The advisor labels a cold-start result explicitly; it is not measured evidence and authorizes nothing. On a
    # measured result, trust the advisor's semantic `meets_bar` verdict directly — code adds no quality proxy/cutoff.
    approved = set() if (verdict or {}).get("prior") else {
        str(r.get("id")) for r in (verdict or {}).get("top", [])
        if r.get("id") and r.get("meets_bar") is True}
    candidates = []
    for spec in confirmed:
        provider = _execution_accessors.resolve_provider_for(spec)
        lane = _execution_accessors.resolve__LANES().get(provider, (None,))[0]
        use_name = spec.split(":", 1)[1] if ":" in spec else spec
        import spendguard.manage.admission.admission_accessors as plan_admission
        from spendguard.generate.execution import lane_carries_prompt
        if (not lane or lane == primary_lane or lane in blocked or not plan_admission.resolve__ready(lane)
                or not lane_carries_prompt(lane, prompt, system)
                or (spec not in approved and use_name not in approved)):
            continue
        candidates.append((lane, use_name))
    if not candidates:
        return []
    snapshot = {r["lane"]: r for r in _platform_accessors.resolve_lane_headroom(do_fetch=False)}
    rows = [snapshot.get(lane, {"lane": lane, "provider": _reference_data_accessors.resolve_lane_provider(lane), "known": False,
                                "remaining_pct": None, "reset_ts": None}) for lane, _ in candidates]
    rank = {r["lane"]: i for i, r in enumerate(route_utility.rank_lanes(rows)) if r.get("available")}
    candidates = [a for a in candidates if a[0] in rank]
    candidates.sort(key=lambda a: rank[a[0]])
    return [f"{_reference_data_accessors.resolve_lane_provider(lane)}:{use_name}" for lane, use_name in candidates]


def _arm_fallback_pricey(lane, use_name):
    """True when this arm's METERED model is expensive enough that a BULK lane-miss should NOT silently bill it. The
    $0 lane is free while it works; the runaway is the metered FALLBACK (measured 2026-09-25: warden:describe → the
    codex / claude-code lane missed → metered gpt-5.6-sol / claude-opus-4-8 at ~$20-30 per 1M OUTPUT tokens, while a
    describe reading needs a cheap model). The threshold is advisor.bulk_max_fallback_usd_per_mtok (default $10 per 1M
    OUTPUT tokens) — it classifies opus/sol as pricey and gemini/glm as fine. A pricing hiccup reads as NOT pricey (the
    guard never blocks a call on its OWN failure)."""
    try:
        from ... import model_catalog as _mc
        prov = _reference_data_accessors.resolve_lane_provider(lane)
        p = _mc.model_price(f"{prov}:{use_name}") or _mc.model_price(use_name)
        rate = (p or {}).get("out")                                          # published $/1M OUTPUT tokens (a price LOOKUP, not a cost estimate — output dominates a runaway)
        thr = float(config._cfg_get("advisor", "bulk_max_fallback_usd_per_mtok", 10.0))
        return rate is not None and float(rate) > thr
    except Exception:
        return False


def _row_succeeded(row):
    """The success CONTRACT for a bulk/checkpoint row: it carries TEXT and no ERROR. Structural, not a quality
    judgement — the lane path already coerces an empty/whitespace answer to an explicit ERROR upstream
    (adapters: 'lane returned no usable text'), so within this pipeline text is present iff the task actually
    produced an answer; there is no 'valid empty result' row to misjudge. Mirrors lane_queue.settle's ok-test
    so the checkpoint-resume and the durable queue agree on what 'done' means (one contract, defined once)."""
    return bool(row) and bool(row.get("text")) and not row.get("error")


def _arity_checked(row, task, expect_ids):
    """ITEM COMPLETENESS (arity) — the one check the per-item shape validator CANNOT do, applied identically to the
    LANE and the vision(API) runners so ONE contract governs both (no drift). A PACKED envelope that is shape-perfect
    but silently DROPS ids (measured ~7% on packed batches) would otherwise be accepted as a success and its missing
    items lost forever. When the caller declares the ids a task expects, verify the id SET: an INCOMPLETE envelope
    becomes a MISS (error row, text cleared) so checkpoint/resume RE-RUNS it and it is NEVER counted done — exactly
    like an off-shape reply. check_envelope counts ids (FORMAT), never judges meaning. Fail CLOSED: a check that
    itself errors marks the row an error (retried, visible), never a swallowed success."""
    if not (expect_ids and _row_succeeded(row)):
        return row
    try:
        from ... import output_contract
        _exp = expect_ids(task) if callable(expect_ids) else expect_ids
        if _exp:
            _ok, _det = output_contract.check_envelope(row["text"], _exp)
            if not _ok:
                # reason='arity_miss' — shape-perfect but items DROPPED; a distinct cause from an off-shape/empty miss
                # so a caller can see "the envelope came back short" without parsing the human `error` string.
                return {**row, "text": None, "parsed": None, "arity_miss": _det, "reason": "arity_miss",
                        "error": f"envelope INCOMPLETE: {_det['n_got']}/{_det['n_expected']} ids "
                                 f"({_det['reason']}) — retried, not silently accepted"}
    except Exception as _ae:
        # reason='arity_check_error' — the completeness check itself broke (fail CLOSED: retried, never a swallowed pass).
        return {**row, "text": None, "parsed": None, "reason": "arity_check_error",
                "error": f"completeness check errored ({type(_ae).__name__}: {str(_ae)[:60]}) — not counted done"}
    return row


def _bulk_notify(msg):
    """A fan-wide refusal (an UNDECLARED tier group) is a CONFIG gap that refuses every task of THIS fan — not a
    transient miss. Emit it ONCE PER FAN CALL on stderr: bulk_delegate returns all of a fan's task rows in one shot,
    so this fires once per fan, never per-task/per-row (the spam it was built to avoid). PURE — no module state to go
    stale or grow — so a fan that refuses ALWAYS says why, and a long-lived process that fixes then re-breaks the
    config is never left silently un-warned. The robust machine signal is the structured `reason` on every returned
    row; this stderr line is the human convenience on top."""
    import sys as _s
    print(f"[spendguard] bulk_delegate: {msg}", file=_s.stderr)


def _least_loaded_arm(arms, start, free_of, cooling_of, unhealthy_of=lambda lane: False):
    """Pick the (lane, use_name) arm with the MOST free dispatch capacity right now — DYNAMIC least-loaded dispatch,
    the fix for static round-robin's head-of-line blocking (one slow lane queued its whole share while fast lanes
    idled). Scans arms in round-robin order FROM `start` so equal-load ties (the start of a run, every lane empty)
    fall to the round-robin arm — which SEEDS the cross-vendor spread before the fast lanes pull the overflow.
    Skips cooling arms (subsumes the old rotation); every arm cooling → arms[start] (the round-robin pick). Pure:
    free_of(lane)->free_slots and cooling_of(lane)->bool are injected, so the policy is unit-testable offline.
    MEASURED (A/B, bandit pinned off): faster AND tighter wall-clock than static, spectrum preserved (weighted to
    the fast lanes, never collapsed to one) — scripts/probe/dispatch_ab.py."""
    n = len(arms)
    pick, best_rank = arms[start % n], None
    for off in range(n):
        a = arms[(start + off) % n]
        if cooling_of(a[0]):
            continue
        rank = (not unhealthy_of(a[0]), free_of(a[0]))
        if best_rank is None or rank > best_rank:
            best_rank, pick = rank, a
    return pick


def _resolve_bulk_lane_miss_policy(strategy, images_for, model_for, lanes, tier, on_miss, refuse_billed):
    """Resolve automatic lane selection and the declared fallback policy."""
    # QUOTA-AWARE strategy="auto" (the economic model): fan the plan lanes whose quota is LOW-OPPORTUNITY — idle/warm
    # by MEASURED est-value, and not reserved for real coding — and BATCH the overflow (~half price), so cheap bulk
    # never burns a HOT plan's scarce quota on work a batch could do for pennies. It only COMPOSES existing knobs: it
    # derives `lanes=` from the measured lane_utilization state (idle/warm/HOT — reused, NOT a new threshold) plus the
    # reserved-lane economics, and sets on_miss="batch" (the caller supplies batch_submit for the overflow). Applies to
    # the TEXT LANE fan only — a pinned/vision matrix is already metered-pinned, not lane-routed. Economics unavailable,
    # or every plan hot/reserved → it falls through to the normal fan (still batching the overflow).
    if strategy is not None and strategy != "auto":
        raise ValueError("bulk_delegate(strategy=…): expected 'auto' or None, got %r" % (strategy,))
    if strategy == "auto" and images_for is None and not callable(model_for):
        import spendguard.manage.admission.admission_accessors as _g0
        _auto_stops = tuple(_g0.resolve_deliberate_stop_types())
        if lanes is None and not tier:
            try:
                from ... import lane_economics as _le
                _fill = [x["lane"] for x in lane_utilization().get("lanes", [])
                         if x.get("state") != "hot" and not _le.prompt_lane_reserved(x["lane"])]
                if _fill:
                    lanes = _fill                        # fan only the under-used, non-reserved plans; batch the rest
            except _auto_stops:
                raise                                    # a spend refusal / deadline HALTS — never downgraded to 'keep going'
            except Exception:
                pass                                     # no measured economics → normal lane selection (overflow still batches)
        if on_miss is None:
            on_miss = "batch"
    # MISS POLICY: on_miss (if given) wins over refuse_billed. "error"/"batch" run WITHOUT a realtime fallback (a
    # lane miss stays a textless row); "batch" then groups the misses AFTER the fan (below). Validated at the door.
    if on_miss is not None:
        if on_miss not in ("api", "error", "batch"):
            raise ValueError("bulk_delegate(on_miss=…): expected 'api' | 'error' | 'batch', got %r" % (on_miss,))
        refuse_billed = on_miss in ("error", "batch")
    return lanes, on_miss, refuse_billed


def _tier_excluded_lane_details(pool, tier):
    """Explain which configured models failed to match the requested tier."""
    models = config._cfg_get("advisor", "lane_models", None) or {}
    models = models if isinstance(models, dict) else {}
    details = ", ".join(f"{lane}: {models.get(lane) or '<unset>'}" for lane in pool)
    return (f"--tier {tier!r}: excluded lanes and configured models: {details or '<none>'}. "
            "Change advisor.tiers or advisor.lane_models to declare a matching model. ")


def _observed_bulk_chunk_capacity(chunk, tasks, arms, dispatch, execution_accessors,
                                  model_for, vision_model, metered_only, executor, vision_or_pinned):
    """Use only an observed or operator-set call ceiling when sizing coordinator time."""
    if not vision_or_pinned:
        candidates = fan_lane_capacities(arms, dispatch).values()
    else:
        candidates = []
        for index in chunk:
            try:
                model = (model_for(tasks[index]) if callable(model_for) else None) or vision_model
                if not model:
                    continue
                provider = execution_accessors.resolve_provider_for(model)
                lane = execution_accessors.resolve__lane_for(provider) if not metered_only else None
                if lane and executor != "api":
                    candidates.append(dispatch._lane_window_current(
                        f"lane:{lane[0]}", dispatch._configured_lane_capacity(lane[0])))
                else:
                    candidates.append(dispatch._learned_conn(provider) or dispatch._vendor_floor(provider))
            except Exception:
                candidates.append(None)
    return min((capacity for capacity in candidates if capacity is not None), default=len(chunk))


def measured_bulk_thread_bound(task_count, *, minimum=1):
    """Bound fan threads by current free descriptors and memory for thread stacks."""
    import resource
    import threading
    import psutil

    process = psutil.Process()
    soft_files, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    free_files = (task_count if soft_files == resource.RLIM_INFINITY
                  else max(minimum, soft_files - process.num_fds()))
    stack_bytes = threading.stack_size() or resource.getrlimit(resource.RLIMIT_STACK)[0]
    if stack_bytes == resource.RLIM_INFINITY or stack_bytes <= 0:
        stack_bytes = max(1, process.memory_info().rss // max(1, process.num_threads()))
    free_memory_threads = max(minimum, psutil.virtual_memory().available // stack_bytes)
    return max(minimum, min(task_count, free_files, free_memory_threads))


def bulk_plan_fan_width(arms, dispatch, resource_bound, unknown_probe):
    """Sum live plan windows with growth and availability probes per usable plan."""
    capacities = fan_lane_capacities(arms, dispatch)
    known = [capacity for capacity in capacities.values() if capacity is not None]
    unknown = len(capacities) - len(known)
    width = sum(known) + len(known) + len(capacities) + unknown * unknown_probe
    return max(1, min(resource_bound, width)), (
        f"live plan admission: {len(known)} learned, {unknown} probing; "
        f"resource bound {resource_bound} free-memory/open-file threads")


def queue_plan_drain_width(pending_by_intent, dispatch, unknown_probes):
    """Use live admission windows and measured resources for the next queue lease."""
    resource_bound = measured_bulk_thread_bound(max(1, sum(pending_by_intent.values())))
    widths = [bulk_plan_fan_width(
        _bulk_arms(intent) or [], dispatch, resource_bound,
        unknown_probes.get(intent, 1))[0] for intent in pending_by_intent]
    return max(widths, default=1)


def limit_bulk_paid_provider_send(semaphore, reserve_budget, release_budget, provider_request, *args, **kwargs):
    """Hold an inherited paid slot until a prepared request, including a stream, ends."""
    import time
    from contextlib import contextmanager

    release_plan_place = _execution_accessors.bulk_paid_plan_release_context.get()
    if release_plan_place is not None:
        release_plan_place()
    ticket = reserve_budget()
    admission = _execution_accessors.bulk_fan_admission_context.get()
    remaining = (max(0.0, admission[2].admission_deadline - time.monotonic())
                 if admission is not None and len(admission) > 2 else None)
    acquired = (semaphore.acquire(timeout=remaining) if remaining is not None else semaphore.acquire()) if semaphore else True
    if not acquired:
        release_budget(ticket)
        from spendguard.manage.admission import SpendGateRefused

        refusal = SpendGateRefused("paid fan admission deadline expired before provider dispatch")
        refusal.reason = "dispatch_saturated"
        raise refusal
    def dispatch_paid_provider_request(*request_args, **request_kwargs):
        if ticket is not None:
            ticket["sent"] = True
        return provider_request(*request_args, **request_kwargs)
    def finish_bulk_paid_provider_ticket():
        if ticket is not None and ticket.get("provider_finished") is not None:
            ticket["provider_finished"](ticket)
    token = _execution_accessors.bulk_paid_send_wrapper_context.set(None)
    try:
        result = _execution_accessors.admit_prepared_provider_call(
            dispatch_paid_provider_request, *args, paid_provider_request=True, **kwargs)
    except BaseException:
        release_budget(ticket)
        finish_bulk_paid_provider_ticket()
        if semaphore:
            semaphore.release()
        raise
    finally:
        _execution_accessors.bulk_paid_send_wrapper_context.reset(token)
    if hasattr(result, "__enter__") and hasattr(result, "__exit__"):
        @contextmanager
        def retain_bulk_paid_stream_slot():
            try:
                with result as stream:
                    yield stream
            finally:
                finish_bulk_paid_provider_ticket()
                if semaphore:
                    semaphore.release()
        return retain_bulk_paid_stream_slot()
    finish_bulk_paid_provider_ticket()
    if semaphore:
        semaphore.release()
    return result


def bulk_delegate(tasks, intent, system=None, reasoning=None, max_workers=None,
                  deadline_s=BULK_DELEGATE_DEFAULT_DEADLINE_S,
                  checkpoint=None, chunk_size=None, refuse_billed=False, stats=None, force=False, tier=None,
                  schema=None, expect_ids=None, gate_sig=None, lanes=None, images_for=None, vision_model=None,
                  model_for=None, prompt_for=None, task_key=None, return_keyed=False,
                  on_miss=None, batch_submit=None, batch_model=None, batch_cap=None,
                  hedge_ms=None, strategy=None, metered_only=False, sla_class=None, record_route=True,
                  budget_usd=None, auth_over_quota=False, executor=None, lanes_or_default=False,
                  pinned_model=None, settled_result_callback=None, template_id=None, template_version=None,
                  eval_model=None, admission_callback=None):
    """Fan a LIST of similar tasks across ALL viable idle lanes CONCURRENTLY — the right shape for a BULK job (e.g.
    symgrep's ~6k one-sentence symbol descriptions) that the per-call bandit would trickle one at a time. Each task
    runs on a lane (round-robin across the lanes the bandit rates GOOD for this intent), each admission BOUNDED by
    the dispatch GOVERNOR (per-lane in-flight cap, so it FILLS the plans without tripping their throttle). So it is
    FAST (parallel across lanes), $0 (plan-served; a lane failure falls back to that provider's API, flagged
    `billed` — unless `refuse_billed`, which makes a lane miss an error row and NEVER bills, $0 by construction), and
    spread across EVERY good lane, not one.

    `metered_only=True` forces a PINNED (`model_for`) matrix onto the METERED half of its atomic pair — every vote
    skips the $0 lane and rides the paid API (_execution_accessors.resolve_call(metered_only=True)). The opt-in for a consistency-
    sensitive fan (a verdict-cached refuter) that needs the concurrency-invariant metered path serial-equivalently,
    where the lane CLI's own reasoning scale + warm-daemon concurrency would drift the verdict. It BILLS — the
    deliberate trade for a fan where the verdict distribution is the product. Default False = the faithful-for-
    capability atomic pair (lane first, same-provider metered fallback). Applies to the pinned/vision runner only.

    `executor=` is a thread-safe per-call override of the ambient executor selection; None leaves current behavior unchanged.

    `record_route=True` (default): with advisor.route_through_queue ON, each per-task _execution_accessors.resolve_call records its OWN
    durable queue row (observability + crash-recovery) as usual. `record_route=False` SUPPRESSES that per-task record
    — set ONLY by lane_queue.drain / lane_queue.submit, because those tasks ARE already leased queue rows and a
    per-task record would open a SECOND row for the same logical work (a double-record). It threads to _execution_accessors.resolve_call
    as `_route=`, so it holds across the plain runner AND the hedge's nested threads (a thread-local guard would not).

    DURABLE (the CHUNK-never-single-shot rule): tasks run in chunks of `chunk_size`; when `checkpoint` (a jsonl path)
    is given, EACH completed result is appended before the next chunk, so a crash RESUMES instead of losing the run.
    Resume is keyed by CONTENT (sha256 of system+task+intent), never position — a re-run whose task list changed
    (different order/composition) maps each saved result back by MEANING, so it can never land on the wrong task; an
    older POSITIONAL checkpoint is detected and ignored with a notice, never misread. One task that errors returns an
    error row and never wedges the chunk.

    `schema` (a JSON Schema) forces STRUCTURED output on every task — so a JSON-envelope job (e.g. warden's
    {results:[{id,…}]} contract with cross-model strict-mode parity) can ride the parallel lane fan instead of being
    forced through per-call _execution_accessors.resolve_call. It is threaded straight to _execution_accessors.resolve_call: the shape rides each lane's
    prompt and is validated locally (output_contract), and a lane whose reply is off-shape falls back to that model's
    metered API (strict on OpenAI/Anthropic) — so the envelope holds on every lane. The result stays in `text` (the
    JSON string), so the success contract, checkpoint/resume, and tier confinement are unchanged.

    `expect_ids` closes the ARITY hole for PACKED envelopes: a lane can return a shape-PERFECT {results:[{id,…}]}
    that silently OMITS ids (measured ~7% on packed batches), and the per-item shape check is blind to an item that
    never came back — so it would be accepted as a $0 lane success and lost. Pass `expect_ids` = a callable
    (task → the ids that task packed) or a single id-list (all tasks); each result runs through
    output_contract.check_envelope, and an INCOMPLETE envelope becomes a MISS (retried via the checkpoint, surfaced
    with `arity_miss`), NEVER silently counted done.

    `lanes` CONFINES the fan to an explicit lane subset (e.g. only the fungible lanes, excluding a protected
    interactive one) — the same `lanes=` `_bulk_arms` and the tier path already accept, forwarded so a caller can
    say "fan across codex+gemini+zai, never claude-code" without mutating advisor.delegate_lanes. None = every
    delegate lane. A lane named here that is reserved/cooling still drops out (fail-closed), never widened past.

    `model_for` PINS each task to its EXACT vendor:model, NEVER bandit-substituted — the sanctioned governed MATRIX fan
    for a cross-vendor CONSENSUS panel (N files × M named vendors, e.g. honestreview's repo review: submit the WHOLE
    matrix, set no concurrency number, and the governor bounds per-vendor in-flight, queues the rest, keys results).
    Each task rides its PROVIDER-LOCKED atomic pair: the $0 subscription LANE first (an openai pin → the codex lane, an
    anthropic pin → claude-code, an agy/Gemini pin → the gemini lane), falling back to that SAME provider's metered API
    at EQUAL-OR-GREATER reasoning (reasoning_equivalence.resolve_metered — never a different vendor, never less
    reasoning), governed + checkpointed/resumed + arity-checked by the SAME durable core as the lane fan. WHICH VENDOR
    answered is the measurement and never changes; `served_by_metered_api` on each row shows WHICH HALF of the pair
    served (a $0 lane vs the paid API), and `reasoning`/`effort` show the tier applied — so a caller can see exactly how
    each vote ran. This is the TEXT case of the pinned runner; `model_for(task)` selects the model whether or not there
    are images (the VISION case rides the metered API by construction — the lanes are text-only).

    `images_for` + `vision_model` are the IMAGE case of that same runner — the lane executors are text-only CLIs with
    no image channel (the trap behind a labeler that cold-400'd). Pass `images_for` = a callable (task → the image
    path(s)/data-URL(s)) or a single image list, and `vision_model` = a vision-capable API model (e.g.
    'openai:gpt-5-nano'), or `model_for` for a per-task VISION panel. Every task rides _execution_accessors.resolve_call(images=…) —
    governed, checkpointed/resumed, refuse-billed and arity-checked, just a different per-task runner. lanes/tier/arms
    do not apply to either pinned shape; vision_model (or model_for) is REQUIRED when images_for is set (else every
    task errors, re-runnable). Hedging/bandit are lane-only — a pinned task must not race onto another vendor.

    `gate_sig` carries the bulk gate onto the LANE path (a lane runs a CLI subprocess, so the SDK-patch gate never
    fires — lane bulk was otherwise ungoverned). A genuinely-bulk fan (>= bulkgate.resolve_preview_max) is subject to the
    SAME SPENDGUARD_ENFORCE discipline the SDK path gets: run _lane_gate_accessors.resolve_gated_batch(...) (estimate→test→eval) and pass
    the sig you gated as `gate_sig`; an ungated fan is refused under `block`, logged 'would-block' under `warn`
    (the default), allowed under `off`. force=True overrides. ($0 lanes have no spend to cap — this gate is the
    test/eval discipline, which is about whether the job was proven before N thousand items ran, not about dollars.)

    `task_key` + `return_keyed` pair results back to tasks by MEANING, never position — the same "never by
    position" rule the checkpoint/resume already enforces (`_content_key`), extended to the RETURN so a caller
    can't mis-pair either. The default return is a task-ordered LIST (unchanged), but zipping it with anything but
    the exact `tasks` list — a caller that deduped, filtered, or reordered before fanning — silently crosses rows
    onto the wrong item (the mis-paired-card bug). Pass `task_key` = a callable (task → a hashable key) or a list
    of keys (one per task) and `return_keyed=True` to get back a DICT {key: row}: pairing is explicit and can
    never drift. Keys MUST be unique per task — a duplicate raises (a colliding key would silently DROP a result,
    the very failure this closes), fail-loud not fail-quiet. `task_key=None` keys by index (always unique).

    `on_miss` names what happens to a task the LANES do not serve — the degradation DIRECTION, made explicit
    instead of discovered on an invoice (the default per-task realtime fallback is the MOST expensive shape):
      · "api"   — the current default: a lane miss falls to that model's per-task REALTIME metered API.
      · "error" — a lane miss is a free error row, never billed ($0 by construction). == refuse_billed=True.
      · "batch" — run lanes with NO realtime fallback, then take the MISS SET (no text) as one group. Callers with
                  a batch path want this: lanes first, batch the remainder (~50% cheaper). If `batch_submit` (a
                  callable: the miss tasks → a batch handle/id, e.g. via bulkgate.gated_batch) is given, it is
                  invoked ONCE on the misses and those rows become reason="queued_batch" carrying `batch`=<handle>
                  (async: bulk_delegate never blocks on the 24h batch window); without it, the misses become
                  reason="batch_eligible" (a STRUCTURED signal to route them to your own batch path). Pairs with
                  return_keyed so the caller re-associates queued rows by key, never by position.
                  With NO batch_submit but a resolvable batch model (`batch_model=` or config advisor.batch_model),
                  submit_chat_tasks becomes the DEFAULT overflow submitter — estimate-first + request-capped inside
                  guarded_submit, `batch_cap=` / advisor.batch_cap_usd the optional $ ceiling — so strategy="auto"
                  submits the overflow to the REAL OpenAI Batch API with no caller wiring. No batch model resolvable
                  → the misses stay batch_eligible (an uncapped auto-submit never happens by omission).
    `refuse_billed` excludes paid miss policies; conflicting options are rejected before dispatch.

    `strategy="auto"` is the QUOTA-AWARE split (the economic model as one flag): spendguard picks WHICH plan lanes to
    fan and BATCHES the overflow, from the MEASURED lane economics, so the caller sets no lanes/on_miss. It fans only
    the UNDER-USED, non-reserved plans (idle/warm by est-value — a HOT plan's quota is scarce and would cost more than
    a batch, so it is spared) and defaults on_miss="batch" (pass batch_submit for the overflow). Reuses
    lane_utilization's idle/warm/HOT state + prompt_lane_reserved — no new threshold. Text lane fan only (a
    pinned/vision matrix is metered by construction); economics-unavailable → the normal fan (still batches overflow).

    `hedge_ms` overrides the config tail-hedge window for THIS call (a small-fan caller opts in without a global that
    would also arm bulk); None → `dispatch.lane_hedge_ms`. Only fires on the lane path with spare capacity (never a
    pinned matrix). See dispatch.lane_hedge_ms.

    `sla_class="batch"` admits every task of this fan against the governor's BATCH sub-limit, so a big low-priority fan
    can't starve a concurrent realtime call of a slot (only bites where dispatch.realtime_reserve[_<key>] is set for
    that lane/vendor; off by default → no change). The queue drain passes the leased item's sla_class here; None (the
    default) is realtime and uses the full limit.

    Returns a task-ordered LIST [{text, lane, use_name, model, billed, error}], or {key: row} when return_keyed."""
    import os as _os
    import json as _json
    import threading as _th
    _time, _cf = _fan_runtime_dependencies()
    from ... import dispatch
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors

    # The executor must receive the same finite deadline used to bound its coordinator.
    deadline_s = _bulk_task_coordinator_bound_s(deadline_s) / BULK_TASK_DEADLINE_PHASE_COUNT
    _bulk_who = (_call_corpus_accessors.resolve_calls_current() or {}).get("who") or _call_corpus_accessors.resolve_calls_caller()   # ORIGINATING caller, captured on THIS submitting
    #   thread (the app frame is on the stack here). The lane/API worker threads below have no app frame, so carry who
    #   into their set_context exactly like intent — else a worker's metered-fallback wall-clock daemon attributes the
    #   row to None / a thread trampoline instead of the code that caused the fan.
    tasks = list(tasks)
    if refuse_billed and (metered_only or on_miss in ("api", "batch")
                          or (strategy == "auto" and on_miss is None)):
        raise _lane_gate_accessors.resolve_lane_bulk_input_error()(
            "refuse_billed conflicts with metered_only or a paid miss policy")
    # COST-AWARE FALLBACK PREVENTION (Warden #1, 2026-09-25): a BULK lane-miss on an EXPENSIVE arm (opus/sol) must not
    # silently bill that model's metered API — the $0 lane is free, the runaway is the paid fallback. UNLESS the caller
    # opted into paid — budget_usd CAPS it, metered_only WANTS it, or model_for PINS the model as the measurement (a
    # consensus vote needs its exact metered fallback) — an expensive arm's miss becomes a $0 error row (retried on a
    # cheaper lane / batched), exactly like refuse_billed. A cheap arm (gemini/glm) is unaffected; the caller can raise
    # advisor.bulk_max_fallback_usd_per_mtok or set budget_usd to allow a pricey fallback.
    _allow_paid_expensive = (budget_usd is not None) or metered_only or bool(model_for)
    lanes, on_miss, refuse_billed = _resolve_bulk_lane_miss_policy(
        strategy, images_for, model_for, lanes, tier, on_miss, refuse_billed)
    # CALLER KEYS (return_keyed): resolve BEFORE any fan work so a mis-shaped task_key fails at the door, not after
    # spending. A non-callable task_key is a per-task sequence — it MUST be exactly one key per task (a short list
    # would IndexError mid-fan or, worse, silently truncate the mapping). A callable is resolved per task at finalize.
    if task_key is not None and not callable(task_key):
        task_key = list(task_key)
        if len(task_key) != len(tasks):
            raise ValueError(f"bulk_delegate(task_key=…): {len(task_key)} keys for {len(tasks)} tasks — pass exactly "
                             f"one key per task, a callable(task)->key, or None to key by index.")

    def _caller_key(i):
        if callable(task_key):
            return task_key(tasks[i])
        return task_key[i] if task_key is not None else i

    def _finalize(rows):
        """Every return path builds a task-ORDERED list (one row per task, by index). This is the single seam that
        turns it into {caller_key: row} when return_keyed — so no return site has to know about keying, and the
        list default is byte-for-byte unchanged. A duplicate caller key is FATAL (a silent overwrite would drop a
        real result — the mis-pairing class this feature exists to kill), never a quiet last-writer-wins."""
        if not return_keyed:
            return rows
        out, first_idx = {}, {}
        for i, row in enumerate(rows):
            k = _caller_key(i)
            if k in out:
                raise ValueError(f"bulk_delegate(return_keyed=True): duplicate task_key {k!r} (tasks {first_idx[k]} and {i}) "
                                 f"— keys must be UNIQUE per task; a collision would drop a result. Fix the task_key.")
            out[k] = row
            first_idx[k] = i
        return out
    if not tasks:
        return _finalize([])
    _resource_thread_bound = measured_bulk_thread_bound(len(tasks))
    if chunk_size is None:
        chunk_size = len(tasks)
    # Each settled task is checkpointed independently. The explicit chunk_size still bounds a caller's
    # work window, but the crash-loss unit for a checkpointed lane fan is one settled task.
    # The resilience gate tests the checkpoint, even for one rolling work window.
    bulk_resilience.require_resilient(len(tasks), chunked=chunk_size < len(tasks),
                                      checkpointed=bool(checkpoint), force=force, where="lane",
                                      chunk_size=chunk_size,
                                      min_units=config._cfg_get("bulk", "resilience_min_units", None))
    # BULK-GATE REACH (the axis-4 gap warden's Q8 found). The estimate→test→eval discipline does NOT follow work
    # onto a lane: a lane runs a CLI subprocess, touching no patched SDK, so gate._bulkgate_check never fires and a
    # lane fan is otherwise UNGOVERNED. The SPEND gate is moot ($0 on a plan) — but "was this proven to work before N
    # thousand ran?" is not about dollars: a free run that emits garbage still burns wall-clock and corrupts
    # downstream. So a genuinely-bulk fan (>= preview_max) gets the SAME enforce-mode gate the SDK path gets. The
    # caller runs _lane_gate_accessors.resolve_gated_batch(...) (estimate→test→eval) and passes the sig it gated as `gate_sig`; here we
    # verify it is fresh+passing. block → REFUSE (GateBlocked, a deliberate stop fail-open handlers re-raise by
    # construction); warn → log 'would-block' and allow (the roll-out default); off → allow. force=True overrides.
    # bulkgate is imported DIRECTLY (not guarded into 'off'): if the safety gate itself cannot load, that is a real
    # failure and must FAIL CLOSED — silently substituting 'off' would let an un-proven fan of thousands run.
    _signed_arms = None if tier or images_for is not None or callable(model_for) else _bulk_arms(intent, lanes=lanes)
    if lanes_or_default and lanes and not _signed_arms and not tier and images_for is None and not callable(model_for):
        _signed_arms = _bulk_arms(intent, lanes=None)
        if _signed_arms:
            _bulk_notify(f"intent {intent!r}: the confined lane(s) ({', '.join(lanes)}) have no viable arm yet "
                         f"-> running UNCONFINED on the default delegate lane(s) "
                         f"({', '.join(arm[0] for arm in _signed_arms)}) so the {len(tasks)} task(s) RUN. "
                         "Declare models on the confined lanes to keep the confinement.")
    if not force:
        require_lane_bulk_gate(intent, len(tasks), system, lanes, tier, refuse_billed, schema, gate_sig,
                               reasoning, metered_only, images=images_for is not None,
                               template_id=template_id, template_version=template_version,
                               callable_work=callable(prompt_for) or callable(model_for),
                               vision_model=vision_model, pinned_model=pinned_model, effective_arms=_signed_arms,
                               eval_model=eval_model)
    LANE_UNAVAILABLE = _lane_gate_accessors.resolve_lane_unavailable_reason()
    # TIER CONFINEMENT (a cost RAIL, declared once). When `tier` is given, each lane contributes its OWN model FOR
    # this capability GROUP — lane_catalog.lane_model_for_tier(lane, tier): its cheap model for `cheap`, its strong
    # model for `strong`. So a bulk fan spreads across every plan's RIGHT-SIZED model (e.g. cheap describe → codex's
    # gpt-5.6-luna + claude-code's haiku + zai's glm), never a premium model for cheap work. FAIL-CLOSED: no lane
    # serves the group (undeclared, its models on no lane), or all serving it are cooling → EVERY task errors
    # (undescribed, re-runnable); we never widen off-tier and never fall onto a strong/Opus lane.
    # The GOVERNED PINNED-MODEL runner (below) rides the metered API directly, NOT a lane, for two shapes that both
    # want "each task to its EXACT named model, never substituted, concurrency bounded by the governor":
    #   · VISION (images_for set) — the lane CLIs are text-only, so an image task must ride _execution_accessors.resolve_call(images=…).
    #   · a per-task PINNED-VENDOR MATRIX (model_for set) — a cross-vendor CONSENSUS panel (N files × M named vendors,
    #     e.g. honestreview's repo review): each task pinned to its vendor, no bandit substitution. This is the TEXT
    #     case of the same runner — model_for selects the model whether or not there are images.
    # For either, arms stay None (no lane picked) and the lane-only tier/reserved/bandit machinery is skipped.
    _vision = images_for is not None
    _pinned = callable(model_for)                        # a per-task pinned vendor:model matrix (text or vision)
    if metered_only and not (_pinned or _vision):
        # metered_only is ONLY honored on the no-substitution metered runner (_run_task_on_api), which the dispatcher
        # picks only for a PINNED (model_for) or vision fan. On a plain lane fan it would be SILENTLY IGNORED and the
        # bandit could substitute the model onto a $0 lane — the measured metered_only bypass. Fail LOUD, never ignore.
        raise ValueError(
            "bulk_delegate(metered_only=True) requires a PINNED model (model_for=) or vision (images_for=): it is only "
            "honored on the no-substitution metered runner. On a non-pinned lane fan it would be silently ignored and "
            "the bandit could substitute the model onto a $0 lane. Pass model_for=lambda t: '<provider:model>' to pin + "
            "meter the exact model, or drop metered_only.")
    if _vision and not (vision_model or model_for):
        return _finalize([{"text": None, "lane": None, "use_name": None, "billed": False, "reason": "no_vision_model",
                 "error": "bulk_delegate(images_for=…) needs vision_model=… or model_for=… (a vision-capable API "
                          "model); the subscription lanes are text-only, so bulk vision fans across the metered API"}
                for _ in tasks])
    if _vision or _pinned:
        arms = None
    elif tier:
        # Split the model-DECLARED lanes from the AVAILABLE ones so a PERMANENT config gap (no lane serves this group
        # at all → refuses every run) is DISTINGUISHABLE from a TRANSIENT one (lanes serve it but are all cooling right
        # now → retry later). They demand opposite responses and used to be one message, indistinguishable as N misses.
        _pool = _lane_gate_effective_pool(lanes)
        _declared = [(ln, m) for ln in _pool
                     if (m := _reference_data_accessors.resolve_lane_model_for_tier(ln, tier))]
        arms = [(ln, m) for ln, m in _declared if not _execution_accessors.resolve__lane_cooling(ln)]
        if not arms:
            if not _declared:                            # PERMANENT: nothing serves this group → refuses every run
                _reason, _msg = "tier_undeclared", _tier_excluded_lane_details(_pool, tier) + (
                    f"--tier {tier!r}: NO lane declares a model for this group — advisor.tiers[{tier!r}] is unset, or "
                    f"none of its models is any lane's advisor.lane_models entry. A CONFIG gap: it refuses every task, "
                    f"every run (not a busy-capacity blip). Declare it — `spendguard tiers set {tier} <model…>` and "
                    f"`spendguard lanes set-model <lane> <model>` — then re-run.")
                _bulk_notify(_msg)                       # loud at the door (once per fan), never per-row
            else:                                        # TRANSIENT: lanes DO serve it, all cooling now → retry later
                _reason, _msg = "all_lanes_cooling", (
                    f"--tier {tier!r}: every lane serving this group is cooling right now "
                    f"({', '.join(ln for ln, _m in _declared)}) — refusing rather than widening off-tier. TRANSIENT "
                    f"(capacity), NOT a config gap; retry when a lane frees, or add another lane to the group.")
            return _finalize([{"text": None, "lane": None, "use_name": None, "billed": False, "reason": _reason, "refusal_class": LANE_UNAVAILABLE, "fan_refused": True, "error": _msg}
                    for _ in tasks])
    else:
        arms = _signed_arms if _signed_arms is not None else _bulk_arms(intent, lanes=lanes)
        if not arms and lanes and lanes_or_default:
            # CONFINED-LANE DEAD-END GUARD: the caller confined to lanes= that yield NO viable arm right now — a fresh
            # intent the bandit has not rated yet, or confined lanes with no advisor.lane_models entry — which would
            # otherwise return ONE EMPTY ROW PER TASK and do no work (measured: 766 tasks came back empty, no
            # checkpoint written). Do NOT dead-end: WIDEN to the default delegate lanes (the lanes=None a caller
            # reaches for by hand) so the fan EXPLORES rather than refuses — untried lanes are optimistic, and each
            # task still rides its own lane->metered fallback. Loud once per fan, never silent: the confinement was
            # un-runnable, so the fan states what it fell back to.
            _wide = _bulk_arms(intent, lanes=None)
            if _wide:
                _bulk_notify(f"intent {intent!r}: the confined lane(s) ({', '.join(lanes)}) have no viable arm yet "
                             f"(fresh intent / no advisor.lane_models) -> running UNCONFINED on the default delegate "
                             f"lane(s) ({', '.join(a[0] for a in _wide)}) so the {len(tasks)} task(s) RUN rather than "
                             f"returning empty. Declare models on the confined lanes to keep the confinement.")
                arms = _wide
        if not arms:
            _missing = (f"confined lane(s) ({', '.join(lanes)}) have no declared advisor.lane_models arm"
                        if lanes else "no viable lane (set advisor.lane_models; check `spendguard lanes`)")
            return _finalize([{"text": None, "lane": None, "use_name": None, "billed": False, "reason": "no_viable_lane", "refusal_class": LANE_UNAVAILABLE, "fan_refused": True,
                     "error": _missing} for _ in tasks])

        if pinned_model:
            _pinned_provider, _pinned_raw = ((pinned_model.split(":", 1) + [None])[:2]
                                             if ":" in pinned_model else (None, pinned_model))
            _matching_arms = [arm for arm in arms
                              if arm[1] == _pinned_raw and
                              (_pinned_provider is None or
                               _reference_data_accessors.resolve_lane_provider(arm[0]) == _pinned_provider)]
            if not _matching_arms:
                _eligible = ", ".join(f"{lane}:{model}" for lane, model in arms)
                _pin_error = (f"pinned model {pinned_model!r} cannot be served by the eligible lane arms "
                              f"({_eligible}); refusing rather than substituting a different model")
                return _finalize([{"text": None, "lane": None, "use_name": None, "model": pinned_model,
                                   "billed": False, "reason": "pinned_model_unavailable", "refusal_class": LANE_UNAVAILABLE, "fan_refused": True, "error": _pin_error}
                                  for _ in tasks])
            arms = _matching_arms

    if not _vision and not _pinned:                      # arms is None for both — the reserved/tier guard is lane-only
        # RESERVED-LANE GUARD — the SAME reservation idle_lanes() and route_decision() already honor, applied here
        # too (bulk_delegate was the one router that skipped it). A prompt-metered lane whose SELF-USE cap is reached
        # keeps its stops-dead budget for real coding, so it must not take DISCRETIONARY bulk overflow — and the
        # tier= path draws from lane_catalog.lanes(), which would otherwise ride a protected lane's cheap model.
        # Filter in ONE place so BOTH tier and _bulk_arms honor it; fail closed (error rows, never widen onto one).
        from ... import lane_economics
        with lane_economics.prompt_reservation_scope():
            _reserved = sorted(ln for ln in {a[0] for a in arms} if lane_economics.prompt_lane_reserved(ln))
            if _reserved:
                arms = [a for a in arms if a[0] not in _reserved]
                if not arms:
                    _details = '; '.join(lane_economics.prompt_reservation_explanation(ln) for ln in _reserved)
                    _error = (f"every viable lane is reserved ({_details} — its prompt budget is held for real coding, "
                              f"not discretionary bulk). Re-run when a lane frees up, or widen advisor.delegate_lanes.")
                    return _finalize([{"text": None, "lane": None, "use_name": None, "billed": False, "reason": "all_lanes_reserved", "refusal_class": LANE_UNAVAILABLE, "fan_refused": True,
                                       "error": _error} for _ in tasks])

        _shared_lane_quota_cost = _lane_balance_quota_cost()
        allowed_names = _shared_lane_quota_cost.apply_anthropic_avoidance(
            [arm[0] for arm in arms], auth_over_quota=auth_over_quota)
        arms = [arm for arm in arms if arm[0] in allowed_names]
        _lane_capacities = fan_lane_capacities(arms, dispatch)
        _shared_lane_quota_cost.quota_preflight(
            _shared_lane_quota_cost.planned_round_robin_lane_calls(len(tasks), [arm[0] for arm in arms], _lane_capacities),
            intent=intent, auth_over_quota=auth_over_quota, emit=_bulk_notify, lane_capacities=_lane_capacities)

    import hashlib as _hl

    _MAX_IMAGE_BYTES = 32 * 1024 * 1024

    def _image_too_big(imgs):
        for im in imgs:
            try:
                sz = len(im) if (isinstance(im, str) and im.startswith("data:")) else _os.path.getsize(im)
            except Exception as e:
                return ("image_unreadable", f"image unreadable ({type(e).__name__}: {str(e)[:50]})")
            if sz > _MAX_IMAGE_BYTES:
                return ("image_too_big", f"image {sz // 1024}KB exceeds {_MAX_IMAGE_BYTES // 1024}KB cap — downscale first")
        return None

    _checkpoint_images = {}
    _checkpoint_image_failures = {}

    # The gate and checkpoint share the complete work-class identity. Old checkpoint keys miss safely.
    _checkpoint_work = lane_bulk_work_signature(
        intent, system, lanes, tier, refuse_billed, schema, reasoning, metered_only,
        images_for is not None, template_id, template_version, vision_model, pinned_model, _signed_arms) if checkpoint else None

    def _content_key(index, task):
        per_task_model = model_for(task) if callable(model_for) else None
        image_identity = None
        if checkpoint and images_for is not None:
            import uuid
            try:
                images = list(images_for(task) if callable(images_for) else (images_for or []))
                image_failure = _image_too_big(images)
                if image_failure:
                    _checkpoint_image_failures[index] = image_failure
                    raise ValueError(image_failure[1])
                loaded = [_execution_accessors.resolve__load_image(image) for image in images]
                _checkpoint_images[index] = loaded
                image_identity = [_hl.sha256(image["data_uri"].encode("utf-8")).hexdigest() for image in loaded]
            except Exception as exc:
                _checkpoint_image_failures.setdefault(index, ("image_unreadable", f"image read failed: {exc}"))
                # A failed image read must never resume a prior success.
                image_identity = uuid.uuid4().hex
        identity = _json.dumps([_checkpoint_work, task, per_task_model, image_identity], sort_keys=True, default=str)
        return _hl.sha256(identity.encode("utf-8", "replace")).hexdigest()[:24]

    _keys = [_content_key(i, t) for i, t in enumerate(tasks)]
    results = [None] * len(tasks)
    if checkpoint and _os.path.exists(checkpoint):   # RESUME by CONTENT KEY (never by position)
        done, _stale = {}, 0
        try:
            with open(checkpoint) as f:
                for ln in f:
                    try:
                        rec = _json.loads(ln)
                    except Exception:
                        continue
                    if "k" in rec:
                        done[rec["k"]] = rec["r"]
                    elif "i" in rec:
                        _stale += 1                          # a pre-content-key (positional) line — must NOT be misread
        except Exception:
            pass
        if _stale:
            import sys as _sy
            _sy.stderr.write(f"[spendguard] bulk: ignoring {_stale} POSITIONAL checkpoint line(s) from an older format "
                             f"— resuming by content key only (a positional resume could mismap results onto wrong tasks).\n")
        for i, k in enumerate(_keys):
            d = done.get(k)
            # Resume successes and terminal deadlines; other failures may be retried.
            if _row_succeeded(d) or (d or {}).get("outcome") == _execution_accessors.DEADLINE_EXCEEDED:
                results[i] = d
    todo = [i for i in range(len(tasks)) if results[i] is None]
    if isinstance(stats, dict):                       # so the caller can print "resumed N · dispatched M", not a spread
        stats["tasks"] = len(tasks)
        stats["resumed"] = len(tasks) - len(todo)     # successes carried over from the checkpoint
        stats["dispatched"] = len(todo)               # run THIS invocation (includes retried error rows)
    if not todo:
        return _finalize(results)                     # fully resumed from the checkpoint — nothing left to run

    _cklock = _th.Lock()

    _ck_failures = [0]                                       # checkpoint-write failures this run (LOUD, surfaced in stats)

    def _checkpoint(i, res):
        # DURABLE by construction, not single-copy: `res` is ALSO returned to the caller in-memory (results[i]) and the
        # task is DETERMINISTICALLY RE-RUNNABLE from `tasks` at $0 on a lane — so a lost checkpoint line is a re-run,
        # never lost work. The checkpoint is the caller's chosen RESUME log (an append journal replayed by CONTENT key),
        # whose path the caller guarantees. This function's ONLY job is to keep that resume guarantee, and to make its
        # FAILURE loud rather than silent.
        if not checkpoint:
            return
        try:
            with _cklock, open(checkpoint, "a") as f:        # one durable line per finished task, keyed by CONTENT
                f.write(_json.dumps({"k": _keys[i], "r": res}) + "\n")
        except Exception as e:
            # The in-hand result is STILL returned (results[i]) — a checkpoint-write failure loses nothing in THIS run.
            # But it must be LOUD, never swallowed: a silently-unwritable checkpoint (disk full / path gone) means the
            # run FINISHES yet a later RESUME re-runs from the last good line — re-doing work (or re-paying on a billed
            # lane). Count every failure and announce the FIRST once (never per-row spam); the count rides `stats` so
            # the caller sees the resume guarantee degraded, not a clean run.
            with _cklock:
                _ck_failures[0] += 1
                _first = _ck_failures[0] == 1
            if _first:
                _bulk_notify(f"checkpoint write FAILED ({type(e).__name__}: {str(e)[:80]}) to {checkpoint} — results "
                             f"still returned, but a RESUME will re-run from the last good line. Fix the path/disk.")

    _saved_fan_width = dispatch._limit("global_concurrency", None)
    _requested_fan_width = max_workers if max_workers is not None else _saved_fan_width
    _width_source = ("caller max_workers" if max_workers is not None else
                     "saved dispatch.global_concurrency" if _saved_fan_width is not None else
                     "live plan admission")
    if _requested_fan_width is not None and int(_requested_fan_width) <= 0:
        raise ValueError("bulk max_workers/global_concurrency must be positive")
    _paid_default_width = (not refuse_billed and _requested_fan_width is None)
    _paid_send_semaphore = (_settlement_threading.BoundedSemaphore(LEGACY_PAID_FAN_WIDTH)
                            if _paid_default_width else None)
    if _paid_default_width and (_vision or _pinned):
        _width_source = "inherited paid-route ceiling for pinned API calls"
    # TAIL-HEDGING (opt-in, default OFF): if a task's PRIMARY lane hasn't returned a SERVED row within this many ms,
    # fire a DUPLICATE on the most-free OTHER lane and take whichever yields text first. Dynamic dispatch (above)
    # fixes the per-LANE tail (a slow lane no longer head-of-line-blocks); hedging fixes the per-CALL tail (one
    # request that stalls while its lane is otherwise fine). 0 = off (no extra lane load); set it to the intent's
    # measured p90–p95 latency, never lower (a too-low value hedges EVERY task = 2x lane load for no tail win).
    # The `hedge_ms` PARAM wins (a caller that knows its fan is small + latency profile — e.g. honestreview's
    # per-edit judge fans — opts in per-call), else the config surface `dispatch.lane_hedge_ms` / env
    # SPENDGUARD_DISPATCH_LANE_HEDGE_MS. So a small-fan caller enables hedging WITHOUT a global that would also arm
    # it on bulk. The hedge itself NEVER bills (below) and is spare-capacity-gated (below), so it can neither bill
    # nor pile onto a saturated fan — worst case one free lane miss.
    _hedge_ms = int(hedge_ms if hedge_ms is not None else dispatch._limit("lane_hedge_ms", 0))

    import spendguard.manage.admission.admission_accessors as _gate
    _STOP_TYPES = tuple(_gate.resolve_deliberate_stop_types())  # includes DispatchTimeout — fail CLOSED (no degrading fallback)

    @restore_bulk_worker_call_context
    def _run_task_on_api(i, task, _fan_clock):
        # The GOVERNED PINNED-MODEL runner — one core for a TEXT pinned-vendor matrix AND a VISION task. It rides the
        # metered API directly (a lane can't pin a named vendor, and has no image channel), governed like a lane slot
        # (dispatch.acquire bounds per-vendor in-flight), with the SAME arity/shape/durability handling. model_for(task)
        # gives the PER-TASK named model (the cross-vendor CONSENSUS panel), else the single vision_model; prompt_for(task)
        # lets the task be an opaque identity (e.g. a vendor id, so each vendor is keyed separately) while every task
        # shares one prompt. images_for(task) → images when present (vision); absent → a plain text call. NEVER
        # substituted (no_substitution=True) — a pinned task lands on its exact vendor or errors, never another model.
        _vm = (model_for(task) if callable(model_for) else None) or vision_model
        _p = prompt_for(task) if callable(prompt_for) else task
        _raw = _vm.split(":", 1)[1] if (_vm and ":" in _vm) else (_vm or "?")
        from ... import vendor_call as _vc                  # lazy: canonical outcome KIND for class-aware queue retry
        _b = {"text": None, "lane": "api", "use_name": _raw, "model": _vm, "billed": False}
        # no_model / no_image / oversized-image are DETERMINISTIC preflight failures — the call was never made and a
        # retry fails identically (these are the caller/config bugs, not transient faults). Stamp PREFLIGHT_UNMET so
        # lane_queue.settle fails them FAST instead of burning the 10-retry budget on a hopeless re-run.
        if not _vm:
            return i, {**_b, "reason": "no_model", "outcome": _vc.PREFLIGHT_UNMET,
                       "error": "model_for returned no model for this task"}
        if i in _checkpoint_image_failures:
            reason, error = _checkpoint_image_failures[i]
            return i, {**_b, "reason": reason, "outcome": _vc.PREFLIGHT_UNMET, "error": error}
        _imgs = _checkpoint_images.get(i)
        if _imgs is None:
            _imgs = list(images_for(task) if callable(images_for) else (images_for or []))
        if _vision and not _imgs:                        # a VISION task genuinely needs an image; a TEXT pinned task does not
            return i, {**_b, "reason": "no_image", "outcome": _vc.PREFLIGHT_UNMET,
                       "error": "images_for returned empty — a vision task needs an image"}
        if _imgs and i not in _checkpoint_images:
            _big = _image_too_big(_imgs)
            if _big:
                return i, {**_b, "reason": _big[0], "outcome": _vc.PREFLIGHT_UNMET, "error": _big[1]}
        _prov = _execution_accessors.resolve_provider_for(_vm)
        _pinned_successor_model, _pinned_successor_notice = resolve_delegate_served_model(
            _prov, _raw, None)
        if _pinned_successor_notice:
            _raw = _pinned_successor_model
            _vm = f"{_prov}:{_raw}"
            _b.update({"use_name": _raw, "model": _vm})
        # RE-ADMIT loop: the QUEUE/GOVERNOR absorbs a burst by making excess work WAIT under the dynamic connection window
        # until a slot frees — the whole point of admission. On ANY rate-limit 429/529 the window already backed off in
        # adapters._call_guarded (the single LOSS point; grow-on-ACK lives there too), so this task just RE-ADMITS under the
        # now-tighter window and keeps waiting+re-admitting until it is SERVED or its own deadline_s budget is genuinely
        # spent — bounded ONLY by deadline_s (never N×deadline, never a wedge). A deadline exhaustion is SIGNALED (not a
        # silent drop) so a truly-unservable burst is VISIBLE, per the SLO "queued-for-later, never a silent miss". The
        # serial _execution_accessors.resolve_call path runs the SAME re-admit loop by recursion — one unified mechanism.
        r = {}
        _cr = 0
        while True:
            _admitted_at = _fan_clock.admitted_at(i)
            _remaining = (_fan_clock.admission_remaining() if _admitted_at is None
                          else _fan_clock.task_deadlines(i).execution_deadline - _time.monotonic())
            if _remaining <= 0.0:
                if _fan_clock.admitted_at(i) is None:
                    return i, {**_b, "reason": "dispatch_saturated", "error": f"queue admission wait exhausted {_fan_clock.admission_bound:.3f}s bound"}
                if (r.get("status_code") if isinstance(r, dict) else None) in (429, 529):
                    _bulk_notify(f"{_raw}: connection rate-limit NOT cleared within deadline {deadline_s:.0f}s after "
                                 f"{_cr} ratchet+re-admit(s) — surfacing a miss (burst exceeded what the account drains "
                                 f"in budget; raise deadline_s or lower the fan width).")   # SIGNAL, never a silent drop
                break
            try:
                _waited = dispatch.acquire_or_none(_prov, _raw, _remaining, sla_class=sla_class,   # governor: bound in-flight PER-VENDOR metered calls
                                                   est_tokens=_execution_accessors.resolve__est_call_tokens(_p, system, None))
            except _STOP_TYPES:
                raise                                       # a genuine SPEND REFUSAL halts the fan (refusal-containment)
            except Exception as e:
                return i, {**_b, "reason": "dispatch", "error": f"dispatch: {type(e).__name__}: {e}"}   # a NON-deliberate governor error
            if _waited is None:                             # queue-slot TIMEOUT within the remaining budget → THIS task's MISS
                if _fan_clock.admitted_at(i) is not None:
                    break                                   # preserve the already-attempted call's real failure
                return i, {**_b, "reason": "dispatch_saturated", "error": f"queue admission wait exhausted {_fan_clock.admission_bound:.3f}s bound"}
            if _fan_clock.admitted_at(i) is None and _fan_clock.admission_remaining() <= 0:
                dispatch.release(_prov, _raw, sla_class=sla_class)
                return i, {**_b, "reason": "dispatch_saturated", "error": f"queue admission wait exhausted {_fan_clock.admission_bound:.3f}s bound"}
            _admission_token = _execution_accessors.bulk_fan_admission_context.set(
                (_fan_clock.task_deadlines(i).admission_deadline,
                 lambda: _fan_clock.record_fan_admission(i, deadline_s), _fan_clock.task_deadlines(i)))
            _raised = None
            try:
                _call_corpus_accessors.resolve_calls_set_context(intent=intent, who=_bulk_who)   # tag this worker's calls: intent + ORIGINATING caller
                r = _execution_accessors.resolve_call(_vm, _p, system=system, reasoning=reasoning, sig=intent,
                                  timeout_s=deadline_s, no_metered_fallback=refuse_billed, schema=schema,
                                  images=(_imgs or None), no_substitution=True,   # NAMED model — never swap it (pinned)
                                  _internal_pin=True,   # CONFINEMENT, not a caller effort-insistence → an un-honorable effort
                                  #                       FLOORS here (path-independent, guardrail B), never EffortNotHonored
                                  metered_only=metered_only,   # opt-in: force the METERED half of the pin (skip the $0 lane)
                                  executor=executor,
                                  _coalesce_eligible=False,   # explicit fan: already connection-window-governed + has its own
                                  #                             batch offload → never re-route through the 4b storm coalescer
                                  _route=record_route)   # already a governed queue row when drain/submit set record_route=False
            except _STOP_TYPES as e:
                from spendguard.manage.admission.spend_refusal_error import SpendGateRefused
                if isinstance(e, SpendGateRefused) and getattr(e, "reason", None) == "dispatch_saturated":
                    return i, {**_b, "reason": "dispatch_saturated", "error": str(e)}
                raise                                       # (the finally releases THIS slot before the halt propagates)
            except Exception as e:
                r, _raised = {}, e
            finally:
                _execution_accessors.bulk_fan_admission_context.reset(_admission_token)
                dispatch.release(_prov, _raw, sla_class=sla_class)   # free THIS slot before any re-admit (no leak)
            if _raised is not None:
                return i, {**_b, "reason": "call_raised", "error": str(_raised)[:80]}
            r = r if isinstance(r, dict) else {}
            if r.get("status_code") in (429, 529) and _fan_clock.admitted_at(i) is None:
                _cr += 1                             # (the single LOSS point, run inside this _execution_accessors.resolve_call); loop to
                continue                             # RE-ADMIT (WAIT) under the tightened window until served or deadline
            break
        _sp, _sm = r.get("provider") or _prov, r.get("model") or _raw
        # Same structured-reason contract as the lane row: adapters' code, else 'api_error' on a failed metered call
        # (a pinned/vision matrix always rides the metered API), else None when served. No error row is ever reason-less.
        _row_reason = r.get("reason") or ("api_error" if r.get("error") else None)
        row = {"text": (r.get("text") or None), "lane": r.get("executor") or "api", "use_name": _sm,
               "outcome": _vc._classify(r)[0],   # canonical vendor KIND → class-aware queue retry (transient vs deterministic)
               "model": f"{_sp}:{_sm}", "billed": bool(r.get("cost")), "cost": r.get("cost"),   # actual $ → guardrail D
               "served_by_metered_api": (r.get("executor") or "api") in ("api", "api-fallback"),
               # PARITY AUDIT: the reasoning tier REQUESTED and the effort the call reports it APPLIED. On this
               # metered pinned runner they match the serial _execution_accessors.resolve_call exactly (same model, same reasoning) — so a
               # consistency-sensitive fan (a refuter, a verdict-cached classifier) reproduces its serial distribution.
               "reasoning": reasoning, "effort": r.get("effort"),
               "parsed": (r.get("parsed") if schema is not None else None),
               "reason": _row_reason, "error": r.get("error")}
        if r.get("fell_from"):
            row["fell_from"] = r["fell_from"]
        if r.get("fallback_notice"):
            row["fallback_notice"] = r["fallback_notice"]
        return i, _arity_checked(row, task, expect_ids)

    # Read the keyed health table once per fan, without maintenance on the request path.
    from contextlib import closing as _closing
    from pathlib import Path as _Path
    from spendguard.store.configuration import db_path as _db_path, open_ledger_connection as _open_ledger
    _unhealthy = set()
    try:
        _health_path = _Path(_db_path())
        if _health_path.exists():
            with _closing(_open_ledger(_health_path.resolve().as_uri() + "?mode=ro", uri=True, tune=False)) as _health_db:
                _qualified_health = _health_db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lane_health_v2'").fetchone()
                for _health_lane, _ in (arms or []):
                    _health_row = (_health_db.execute("SELECT reachable FROM lane_health_v2 WHERE resource=? AND kind='lane'",
                                                      (_health_lane,)).fetchone() if _qualified_health else None)
                    if _health_row is None:
                        _health_row = _health_db.execute("SELECT reachable FROM lane_health WHERE resource=? AND kind='lane'", (_health_lane,)).fetchone()
                    if _health_row and _health_row[0] == 0:
                        _unhealthy.add(_health_lane)
    except Exception:
        pass

    def _task_carrying_arms(task):
        # The arms whose route carries THIS task whole. None left → every arm, and the call itself refuses with the numbers.
        if len({lane for lane, _ in arms}) < 2:
            return arms                                  # nothing to choose between
        from spendguard.generate.execution import lane_carries_prompt
        prompt = prompt_for(task) if callable(prompt_for) else task
        if not isinstance(prompt, str):
            return arms
        carries = {lane: lane_carries_prompt(lane, prompt, system) for lane, _ in arms}
        return [arm for arm in arms if carries[arm[0]]] or arms

    def _pick_arm(i, arms):
        # DYNAMIC LEAST-LOADED dispatch (replaces static round-robin arms[i % n], which HEAD-OF-LINE-BLOCKS: a task
        # was bound to lane i%n before the run, so one momentarily-slow lane queued its whole share while the fast
        # lanes finished theirs and IDLED — the wall-clock became the slowest lane's chain). Instead, pick the arm
        # with the MOST FREE dispatch capacity RIGHT NOW (dispatch.lane_free), scanning in round-robin order FROM
        # i%n so ties (all equally free — the start of a run) still fall to the round-robin arm. This PRESERVES the
        # cross-vendor SPREAD (an empty lane is fully free → filled first, so every vendor gets work — the diversity
        # the fan exists for) AND removes the idle/bottleneck (a fast lane pulls the overflow; a slow/busy lane stops
        # attracting work). Cooling arms are skipped here (subsuming the old rotation). All cooling → round-robin pick.
        _n_arms = len(arms)
        _start = i % _n_arms
        if _os.environ.get("SPENDGUARD_LANE_STATIC_DISPATCH"):   # opt-out to the OLD static round-robin (A/B + safety)
            lane, use_name = arms[_start]
            if _execution_accessors.resolve__lane_cooling(lane) and _n_arms > 1:
                for _j in range(1, _n_arms):
                    _al, _au = arms[(i + _j) % _n_arms]
                    if not _execution_accessors.resolve__lane_cooling(_al):
                        lane, use_name = _al, _au
                        break
            return lane, use_name
        return _least_loaded_arm(arms, i, dispatch.lane_free, _execution_accessors.resolve__lane_cooling, _unhealthy.__contains__)

    def _bulk_task_lane_deadline(task, lane, use_name):
        if deadline_s != BULK_DELEGATE_DEFAULT_DEADLINE_S:
            return deadline_s
        prompt = prompt_for(task) if callable(prompt_for) else task
        prompt = (system or "") + str(prompt or "")
        model = f"{_reference_data_accessors.resolve_lane_provider(lane)}:{use_name}"
        return _bulk_sized_lane_deadline(lane, model, prompt, intent, deadline_s)

    @restore_bulk_worker_call_context
    def _attempt_on_lane(i, task, lane, use_name, no_fallback, *, _fan_clock, _leg_admission=None):
        # ONE attempt on ONE named lane — the body shared by the plain path AND each side of a hedge race. `no_fallback`
        # is the caller's refuse_billed for the PRIMARY, but ALWAYS True for a HEDGE (a hedge can never bill — at worst
        # a free lane miss). Returns (i, row); a DELIBERATE stop RAISES (halts the fan), never a textless row.
        prov = _reference_data_accessors.resolve_lane_provider(lane)
        model = f"{prov}:{use_name}"
        _lane_deadline_s = _bulk_task_lane_deadline(task, lane, use_name)
        _remaining = (_fan_clock.admission_remaining() if _fan_clock.admitted_at(i) is None
                      else max(0.0, _fan_clock.deadline(i) - _time.monotonic()))
        if _remaining <= 0.0:
            return i, {"text": None, "lane": lane, "use_name": use_name, "model": model, "billed": False,
                       "reason": "dispatch_saturated", "error": f"queue admission wait exhausted {_fan_clock.admission_bound:.3f}s bound"}
        try:
            _waited = dispatch.acquire_or_none(prov, use_name, _remaining, sla_class=sla_class)     # governor: bounds per-lane in-flight (fills, never swarms; sla_class="batch" respects the realtime reserve)
        except _STOP_TYPES:
            raise                                            # a genuine SPEND REFUSAL halts the fan (refusal-containment)
        except Exception as e:
            # reason='dispatch' — a NON-deliberate governor error, structurally separable from a shape/empty/quota miss.
            return i, {"text": None, "lane": lane, "use_name": use_name, "model": model, "billed": False,
                       "reason": "dispatch", "error": f"dispatch: {type(e).__name__}: {e}"}
        if _waited is None:                                  # queue-slot TIMEOUT → THIS task's MISS (batched/queued/retried),
            return i, {"text": None, "lane": lane, "use_name": use_name, "model": model, "billed": False,
                       "reason": "dispatch_saturated", "error": f"queue admission wait exhausted {_fan_clock.admission_bound:.3f}s bound"}
        _remaining = (_fan_clock.admission_remaining() if _fan_clock.admitted_at(i) is None
                      else max(0.0, _fan_clock.deadline(i) - _time.monotonic()))
        if _remaining <= 0:
            dispatch.release(prov, use_name, sla_class=sla_class)
            return i, {"text": None, "lane": lane, "use_name": use_name, "model": model, "billed": False,
                       "reason": "dispatch_saturated", "error": f"queue admission wait exhausted {_fan_clock.admission_bound:.3f}s bound"}
        plan_place_released = False

        def release_lane_plan_place():
            nonlocal plan_place_released
            if not plan_place_released:
                dispatch.release(prov, use_name, sla_class=sla_class)
                plan_place_released = True

        _plan_release_token = _execution_accessors.bulk_paid_plan_release_context.set(
            release_lane_plan_place if _budget is not None else None)
        def _record_leg_admission():
            admitted = _fan_clock.record_fan_admission(i, _lane_deadline_s)
            if admitted and _leg_admission is not None:
                _leg_admission.set()
            return admitted

        _admission_token = _execution_accessors.bulk_fan_admission_context.set(
            (_fan_clock.task_deadlines(i).admission_deadline, _record_leg_admission, _fan_clock.task_deadlines(i)))
        _measured_token = _execution_accessors.measured_deadline_context.set(deadline_s == BULK_DELEGATE_DEFAULT_DEADLINE_S)
        try:
            _call_corpus_accessors.resolve_calls_set_context(intent=intent, who=_bulk_who)   # tag this worker thread's calls: intent + ORIGINATING caller
            # COST-AWARE: an EXPENSIVE arm's lane miss does not bill its pricey metered model unless the caller opted
            # into paid — the item then errors $0 and retries on a cheaper lane (see _allow_paid_expensive above).
            _eff_no_fallback = no_fallback or (not _allow_paid_expensive and _arm_fallback_pricey(lane, use_name))
            # `task` is the caller's task KEY when prompt_for/task_key are given (e.g. whole_job hands job IDs + a
            # prompt_for that maps id->prompt); resolve it to the real prompt, exactly as _run_task_on_api does. Without
            # this the lane path sent the KEY as the prompt (a job id like "rev-2" -> the model asked "clarify rev-2").
            _p = prompt_for(task) if callable(prompt_for) else task
            r = _execution_accessors.resolve_call(model, _p, system=system, reasoning=reasoning,   # sig=intent → the OUTPUT budget is this
                              sig=intent, intent=intent, timeout_s=_lane_deadline_s,   # call-class's measured p99; no_fallback
                              no_metered_fallback=_eff_no_fallback,              # → a lane miss errors, never a paid retry
                              schema=schema,                                     # STRUCTURED output: adapters folds the shape
                              #                                                    into the lane's prompt + validates locally,
                              #                                                    falling back to the API (strict) if off-shape
                              no_substitution=bool(tier or lanes),               # CONFINEMENT: tier= OR lanes= pins the
            #                                                                      arm — the bandit can NEVER swap it for a
            #                                                                      model OUTSIDE the requested set; the only
            #                                                                      fallback is THIS model's metered API,
            #                                                                      in-tier by construction
                              _internal_pin=bool(tier or lanes),                 # that confinement is a ROUTING pin, not an
            #                                                                      effort insistence → an un-honorable effort
            #                                                                      FLOORS (path-independent), never refuses
                              _coalesce_eligible=False,                          # explicit fan (connection-window-governed +
                              executor=executor,
            #                                                                      its own batch offload) → skip 4b coalescer
                              _route=record_route)                               # this fan IS a queue row when drain/submit
            #                                                                      set record_route=False → don't re-record
            # (receipt suppressed via set_context above, not the context manager)  each reply feeds that measurement
        except _gate.resolve_plan_quota_refusal() as e:
            if len(arms) == 1:
                return i, {"text": None, "lane": lane, "use_name": use_name, "model": model,
                           "billed": False, "reason": "call_raised", "error": str(e)}
            refusal = _shared_lane_quota_cost.handle_alternative_plan_share(
                error=e, lane=lane, model=model, eligible_lanes=len(arms))
            return i, {"text": None, "lane": lane, "use_name": use_name, "model": model,
                       "billed": False, "reason": "plan_share", **refusal}
        except _STOP_TYPES as e:
            from spendguard.manage.admission.spend_refusal_error import MeteredCallRefused, SpendGateRefused
            if isinstance(e, SpendGateRefused) and getattr(e, "reason", None) == "dispatch_saturated":
                return i, {"text": None, "lane": lane, "use_name": use_name, "model": model, "billed": False,
                           "reason": "dispatch_saturated", "error": str(e)}
            if isinstance(e, SpendGateRefused) and getattr(e, "reason", None) == "estimate_unavailable":
                return i, {"text": None, "lane": lane, "use_name": use_name, "model": model, "billed": False,
                           "reason": "estimate_unavailable", "error": str(e)}
            if no_fallback and isinstance(e, MeteredCallRefused):
                lane_refusal_record = _lane_gate_accessors.resolve_lane_refusal_record
                refusal, _ = lane_refusal_record(e, intent=intent, count=len(tasks), threshold=None,
                                                  signature=gate_sig, lane=lane)
                return i, {"text": None, "lane": lane, "use_name": use_name, "model": model, "billed": False,
                           "reason": "lane_miss", "refusal_class": refusal["reason_class"], "error": str(e)}
            raise                                            # a deliberate stop (refusal / deadline) propagates — it is
            #                                                  NOT downgraded to a textless row (_execution_accessors.resolve_call is not
            #                                                  supposed to raise these, but if one escapes, halt not hide)
        except Exception as e:
            # reason='call_raised' — _execution_accessors.resolve_call itself raised (it normally returns an error dict); a distinct cause
            # from a shape/empty/quota miss, so a caller can tell "the call machinery broke" from "the model missed".
            return i, {"text": None, "lane": lane, "use_name": use_name, "model": model, "billed": False,
                       "reason": "call_raised", "error": str(e)[:80]}
        finally:
            _execution_accessors.measured_deadline_context.reset(_measured_token)
            _execution_accessors.bulk_fan_admission_context.reset(_admission_token)
            _execution_accessors.bulk_paid_plan_release_context.reset(_plan_release_token)
            release_lane_plan_place()
        r = r if isinstance(r, dict) else {}
        # lane / use_name / model must all describe the SAME (actual) dispatch record. The result r carries the
        # provider + model + executor that ACTUALLY served — substitution and API fallback route through call(),
        # so r's base is the SUBSTITUTE's. Taking `lane` from r.executor while keeping `model` from the INTENDED
        # arm is what crossed the rows (lane:"gemini" with model:"openai:gpt-5.5"). Derive all three from r; keep
        # the intended arm only as PROVENANCE when a substitution/fallback moved the work.
        served_model = r.get("model") or use_name            # base sets model=raw (bare id); provider prefixes below
        served_prov = r.get("provider") or prov
        served_lane = r.get("executor") or ("api-fallback" if r.get("cost") else lane)
        if served_lane == "api":                             # the metered API served it — in a bulk fan-out that IS a
            served_lane = "api-fallback"                     # fallback from the intended lane; keep the descriptive label
        # STRUCTURED reason: adapters' code (empty/shape_miss/lane_error/quota) when it gave one; else, if this is an
        # error row with NO adapters reason, it is the refuse_billed=False path whose METERED fallback itself failed —
        # 'api_error'. A served row (text, no error) is reason=None. So NO error row is ever reason-less (from KNOWN
        # state — which branch produced it — not a judgement about the text).
        _row_reason = r.get("reason") or ("api_error" if r.get("error") else None)
        # Stamp the canonical vendor_call OUTCOME KIND (transport_error / overloaded / payload_rejected / refused /
        # unfunded / deadline_exceeded / truncated / empty / schema_violation / ok) so the durable queue can retry
        # CLASS-AWARE: lane_queue.settle re-enqueues only a TRANSIENT (RETRYABLE) outcome and fails a DETERMINISTIC one
        # fast. Derived by the ONE classifier the realtime chokepoint also uses, so batch and realtime never drift.
        from ... import vendor_call as _vc
        _outcome = _vc._classify(r)[0]
        row = {"text": (r.get("text") or None), "lane": served_lane, "use_name": served_model, "outcome": _outcome,
               "model": f"{served_prov}:{served_model}", "billed": bool(r.get("cost")), "cost": r.get("cost"),  # actual $ → D
               # `billed`=cost>0 (true for a costing key-lane too); THIS is the field to prove metered-API service —
               # a lane miss fell through to the paid provider. A $0 or costing LANE is served_by_metered_api=False.
               "served_by_metered_api": served_lane in ("api", "api-fallback"),
               # PARITY AUDIT: the reasoning tier REQUESTED + the effort the executor reports it APPLIED. On a LANE this
               # is the CLI's own scale (codex 'minimal'→'none', zai→thinking, gemini→id-suffix), which need NOT equal
               # the metered API's reasoning — so a served_by_metered_api=False row may diverge from the serial call.
               # A consistency-sensitive fan should PIN the model (model_for) to force the faithful metered runner.
               "reasoning": reasoning, "effort": r.get("effort"),
               # DECODED object when a schema was requested (adapters already parsed it) — so the demux scatters the
               # object, never a re-parse of `text`. None if it did not decode; cleared to None on an arity miss.
               "parsed": (r.get("parsed") if schema is not None else None),
               # reason: empty / shape_miss / lane_error / quota (from adapters) or api_error (metered fallback failed).
               # Structurally separable from a dispatch/arity miss so a caller routes by CAUSE, never by string-sniffing
               # `error`. None only when the row was SERVED (has text). See _row_reason above.
               "reason": _row_reason, "error": r.get("error")}
        if r.get("fell_from"):
            row["fell_from"] = r["fell_from"]
        if r.get("fallback_notice"):
            row["fallback_notice"] = r["fallback_notice"]
        if r.get("substituted_from") and f"{served_prov}:{served_model}" != f"{prov}:{use_name}":
            row["intended"] = f"{prov}:{use_name}"           # what the pick chose, before the substitution
            row["substituted_from"] = r["substituted_from"]
        # ITEM COMPLETENESS (arity): a shape-perfect packed envelope that silently DROPPED ids becomes a retried MISS,
        # never a $0 success with items lost. One shared contract with the vision runner (_arity_checked).
        return i, _arity_checked(row, task, expect_ids)

    def _run_task_on_lane(i, task, _fan_clock):
        from functools import partial

        _attempt_with_clock = partial(_attempt_on_lane, _fan_clock=_fan_clock)
        if _vision or _pinned:                         # VISION or a PINNED per-task-model matrix (text) → the governed,
            return _run_task_on_api(i, task, _fan_clock)           # no-substitution metered runner; hedging/bandit are lane-only
        task_arms = _task_carrying_arms(task)
        lane, use_name = _pick_arm(i, task_arms)       # DYNAMIC least-loaded (or static under SPENDGUARD_LANE_STATIC_DISPATCH)
        _ordered_arms = [(lane, use_name)] + [arm for arm in task_arms if arm != (lane, use_name)]
        if refuse_billed:
            if fan_hedging_enabled(_hedge_ms, task_arms):
                return run_hedged_lane_attempt(
                    i, task, lane, use_name, arms=task_arms, hedge_ms=_hedge_ms, intent=intent,
                    refuse_billed=refuse_billed, attempt_on_lane=_attempt_with_clock,
                    lane_deadline=_bulk_task_lane_deadline,
                    execution=_execution_accessors, dispatch=dispatch, reference_data=_reference_data_accessors,
                    futures=_cf, clock=_time, admission_bound=_fan_clock.admission_remaining(),
                    admitted_at=_fan_clock.admitted_at, task_deadlines=_fan_clock.task_deadlines(i))
            _ordered_arms = [(lane, use_name)] + [arm for arm in task_arms if arm != (lane, use_name)]
            _last_free_miss = None
            for _free_lane, _free_model in _ordered_arms:
                _already_admitted = _fan_clock.admitted_at(i) is not None
                _next_free_miss = _attempt_with_clock(i, task, _free_lane, _free_model, True)
                if (_already_admitted and (_next_free_miss[1] or {}).get("reason") == "dispatch_saturated"):
                    return _last_free_miss
                _last_free_miss = _next_free_miss
                if (_last_free_miss[1] or {}).get("reason") == "plan_share":
                    continue
                if ((_last_free_miss[1] or {}).get("text") or
                        (_last_free_miss[1] or {}).get("reason") == FAN_AMBIGUOUS_ADMISSION or
                        _fan_clock.admitted_at(i) is not None):
                    return _last_free_miss
            return _last_free_miss
        if not fan_hedging_enabled(_hedge_ms, arms):
            _last_attempt = None
            for _candidate_lane, _candidate_model in _ordered_arms:
                _last_attempt = _attempt_with_clock(i, task, _candidate_lane, _candidate_model, refuse_billed)
                if (_last_attempt[1] or {}).get("reason") != "plan_share":
                    return _last_attempt
            return _last_attempt
        return run_hedged_lane_attempt(
                    i, task, lane, use_name, arms=task_arms, hedge_ms=_hedge_ms, intent=intent,
                    refuse_billed=refuse_billed, attempt_on_lane=_attempt_with_clock,
            lane_deadline=_bulk_task_lane_deadline,
                    execution=_execution_accessors, dispatch=dispatch, reference_data=_reference_data_accessors,
                    futures=_cf, clock=_time, admission_bound=_fan_clock.admission_remaining(),
                    admitted_at=_fan_clock.admitted_at, task_deadlines=_fan_clock.task_deadlines(i))

    # The cap follows paid sends: settled cost plus estimates of sends whose actual bill is unknown.
    _budget = float(budget_usd) if budget_usd is not None else None
    _spent = 0.0
    _budget_condition = _settlement_threading.Condition()
    _budget_pending = {}
    _budget_waiters = {}
    _budget_final_refusal = False
    _budget_paid_seen = bool(_vision or _pinned)
    _budget_task_estimates = {}
    _budget_pre_reserved = {}
    _budget_uncertain = 0.0
    _budget_settled_costs = []
    _budget_intent_history = None
    _budget_output_tokens = None
    _budget_output_lock = _settlement_threading.Lock()

    def _historical_bulk_paid_cost_bound():
        nonlocal _budget_intent_history
        import sqlite3
        if _budget_intent_history is not None:
            return _budget_intent_history
        from pathlib import Path
        from contextlib import closing
        from spendguard.store.configuration import db_path, open_ledger_connection
        _budget_intent_history = 0.0
        path = Path(db_path())
        if path.exists():
            try:
                with closing(open_ledger_connection(path.resolve().as_uri() + "?mode=ro", uri=True, tune=False)) as db:
                    row = db.execute("SELECT MAX(cost) FROM calls WHERE intent=? AND cost>0", (intent,)).fetchone()
                    _budget_intent_history = float(row[0] or 0.0)
            except (OSError, ValueError, TypeError, sqlite3.Error):
                pass
        return _budget_intent_history

    def _paid_task_estimate(index):
        nonlocal _budget_output_tokens
        if index not in _budget_task_estimates:
            estimate = None
            from ... import pricing, provider_tokens
            with _budget_output_lock:
                if _budget_output_tokens is None:
                    _budget_output_tokens, _ = resolve_bulk_output_token_estimate(intent)
                output_tokens = _budget_output_tokens
            prompt = prompt_for(tasks[index]) if callable(prompt_for) else tasks[index]
            text = ((str(system) + "\n") if system else "") + str(prompt or "")
            if _vision or _pinned:
                model = (model_for(tasks[index]) if callable(model_for) else None) or vision_model
                if model:
                    provider = _execution_accessors.resolve_provider_for(model)
                    raw = model.split(":", 1)[-1]
                    successor, _ = resolve_delegate_served_model(provider, raw, None)
                    model = f"{provider}:{successor}"
                    input_tokens = None
                    image_token_estimate = 0
                    try:
                        input_tokens = provider_tokens.count_text(text, provider=provider, model=model)
                        if _vision:
                            images = _checkpoint_images.get(index)
                            if images is None:
                                supplied = list(images_for(tasks[index]) if callable(images_for) else (images_for or []))
                                images = [_execution_accessors.resolve__load_image(image) for image in supplied]
                                _checkpoint_images[index] = images
                            image_token_estimate = _execution_accessors.resolve__image_input_tokens(
                                images, provider, model, missing_dimensions_fallback=True)
                            input_tokens += image_token_estimate
                        estimate = pricing.realtime_cost(model, input_tokens, output_tokens, provider=provider)
                    except (OSError, ImportError, KeyError, TypeError, ValueError):
                        estimate = None
                    if estimate is None:
                        observed = max(_budget_settled_costs, default=0.0)
                        estimate = observed or _historical_bulk_paid_cost_bound()
                        if not estimate:
                            try:
                                card, _ = pricing.price_or_estimated_bound(model, provider)
                                if input_tokens is None:
                                    input_tokens = provider_tokens.count_text(text, provider=provider, model=model)
                                estimate = pricing.price_card_token_cost(
                                    card, input_tokens, output_tokens, 0, False, model=model)
                            except (OSError, ImportError, KeyError, TypeError, ValueError):
                                estimate = None
            else:
                try:
                    estimate, _, _ = _bulk_most_expensive_arm_estimate(
                        [prompt], arms, str(system or ""), output_tokens)
                except (ImportError, KeyError, TypeError, ValueError):
                    pass
                if estimate is None:
                    estimate = max(_budget_settled_costs, default=0.0) or _historical_bulk_paid_cost_bound()
                    if not estimate:
                        alternatives = []
                        for lane, use_name in arms:
                            provider = _reference_data_accessors.resolve_lane_provider(lane)
                            model = f"{provider}:{use_name}"
                            try:
                                card, _ = pricing.price_or_estimated_bound(model, provider)
                                input_tokens = provider_tokens.count_text(text, provider=provider, model=model)
                                alternatives.append(pricing.price_card_token_cost(
                                    card, input_tokens, output_tokens, 0, False, model=model))
                            except (ImportError, KeyError, TypeError, ValueError):
                                continue
                        estimate = max(alternatives, default=None)
            if estimate is None or estimate < 0:
                from spendguard.manage.admission import SpendGateRefused
                refusal = SpendGateRefused("bulk paid request has no catalog, job, or intent cost estimate")
                refusal.reason = "estimate_unavailable"
                raise refusal
            _budget_task_estimates[index] = estimate
        return _budget_task_estimates[index]

    def _budget_committed():
        return _spent + _budget_uncertain + sum(
            ticket["estimate"] for tickets in _budget_pending.values() for ticket in tickets)

    def _budget_has_settling_ticket():
        return any(ticket["active"] or owner not in _budget_waiters
                   for owner, tickets in _budget_pending.items() for ticket in tickets)

    def _budget_refusal_message(used, estimate):
        return f"bulk budget cap ${_budget}, used ${used}, estimate ${estimate} does not fit"

    def _budget_refused_row(used, estimate):
        return {"text": None, "lane": None, "use_name": None, "model": None,
                "billed": False, "cost": 0.0, "reason": "budget_exhausted",
                "error": _budget_refusal_message(used, estimate)}

    def _mark_bulk_budget_provider_finished(ticket):
        with _budget_condition:
            ticket["active"] = False
            _budget_condition.notify_all()

    def _reserve_paid_request(*, pre_reserve=False):
        nonlocal _budget_paid_seen, _budget_final_refusal
        if _budget is None:
            return None
        from spendguard.manage.admission import SpendGateRefused
        index = _execution_accessors.bulk_budget_task_index_context.get()
        if not pre_reserve:
            with _budget_condition:
                ticket = _budget_pre_reserved.pop(index, None)
                if ticket is not None:
                    return ticket
        estimate = _paid_task_estimate(index)
        with _budget_condition:
            _budget_paid_seen = True
            _budget_waiters[index] = _budget_waiters.get(index, 0) + 1
            try:
                while True:
                    used = _budget_committed()
                    if used + estimate <= _budget:
                        ticket = {"estimate": estimate, "sent": False, "active": True,
                                  "provider_finished": _mark_bulk_budget_provider_finished}
                        _budget_pending.setdefault(index, []).append(ticket)
                        if pre_reserve:
                            _budget_pre_reserved[index] = ticket
                        return ticket
                    # Waiting can change the answer only if another task or an in-flight request can settle.
                    can_settle = _budget_has_settling_ticket()
                    if not can_settle:
                        _budget_final_refusal = True
                    clock = _task_fan_clocks.get(index)
                    remaining = clock.admission_remaining() if clock is not None else 0.0
                    if not can_settle or remaining <= 0:
                        refusal = SpendGateRefused(_budget_refusal_message(used, estimate))
                        refusal.reason = "budget_exhausted"
                        raise refusal
                    _budget_condition.wait(timeout=remaining)
            finally:
                _budget_waiters[index] -= 1
                if not _budget_waiters[index]:
                    del _budget_waiters[index]

    def _release_unsent_paid_request(ticket):
        if ticket is None or ticket["sent"]:
            return
        index = _execution_accessors.bulk_budget_task_index_context.get()
        with _budget_condition:
            tickets = _budget_pending.get(index, [])
            if ticket in tickets:
                tickets.remove(ticket)
                if not tickets:
                    _budget_pending.pop(index, None)
                _budget_condition.notify_all()

    def _abandon_paid_task(index):
        nonlocal _budget_uncertain
        with _budget_condition:
            tickets = _budget_pending.pop(index, [])
            _budget_pre_reserved.pop(index, None)
            _budget_uncertain += sum(ticket["estimate"] for ticket in tickets if ticket["sent"])
            _budget_condition.notify_all()

    _task_fan_clocks = {}
    # A caller's explicit chunk_size bounds each work window. Each task settles and checkpoints independently.
    for c0 in range(0, len(todo), max(1, int(chunk_size))):
        chunk = todo[c0:c0 + max(1, int(chunk_size))]
        with _gate.resolve_governed_bulk()():                              # fan already governed (D)
            _fan_worker_count = min(_resource_thread_bound, len(chunk))
            _chunk_deadline_s = deadline_s
            if not (_vision or _pinned) and deadline_s == BULK_DELEGATE_DEFAULT_DEADLINE_S:
                _chunk_deadline_s = max(_bulk_task_lane_deadline(tasks[i], ln, model)
                                        for i in chunk for ln, model in arms)
            _hedged_plan = not (_vision or _pinned) and _hedge_ms > 0 and len(arms) > 1
            _attempt_count = len(arms) if refuse_billed and not (_vision or _pinned or _hedged_plan) else 1
            # Serial: arms × acquire-and-call; hedged: launch delays + one acquire-and-call.
            _launch_delay_s = max(0.0, _hedge_ms / 1000.0) * (len(arms) - 1) if _hedged_plan else 0
            _plan_deadline_s = _chunk_deadline_s * _attempt_count + _launch_delay_s / BULK_TASK_DEADLINE_PHASE_COUNT
            _task_bound_s = _bulk_task_coordinator_bound_s(_plan_deadline_s)

            def _task_clock_bounds(index, current_width, _attempt_count=_attempt_count,
                                   _launch_delay_s=_launch_delay_s):
                task_deadline = deadline_s
                if not (_vision or _pinned) and deadline_s == BULK_DELEGATE_DEFAULT_DEADLINE_S:
                    task_deadline = max(_bulk_task_lane_deadline(tasks[index], ln, model)
                                        for ln, model in arms)
                plan_deadline = task_deadline * _attempt_count + _launch_delay_s / BULK_TASK_DEADLINE_PHASE_COUNT
                capacity = _observed_bulk_chunk_capacity(
                    [index], tasks, arms, dispatch, _execution_accessors, model_for, vision_model,
                    metered_only, executor, _vision or _pinned)
                admission_bound = (_bulk_fan_coordinator_bound_s(plan_deadline, current_width, capacity)
                                   / BULK_COORDINATOR_SCHEDULING_MARGIN)
                return admission_bound, plan_deadline
            _fan_event = _th.Event()
            ex = _cf.ThreadPoolExecutor(max_workers=_fan_worker_count)
            _fan_pools = {ex: {"capacity": _fan_worker_count, "active": 0, "lost": 0}}
            _fan_future_pool = {}
            _fan_worker_wait_deadlines = {}
            _lost_worker_indices = set()
            _fan_timed_out = False
            _fan_deliberate_stop = None
            import contextvars
            def _run_and_stamp_task(index, task, fan_clock):
                fan_clock.begin_worker_admission()
                budget_token = _execution_accessors.bulk_budget_task_index_context.set(index)
                pre_ticket = None
                try:
                    if _budget is not None and (_vision or _pinned):
                        pre_ticket = _reserve_paid_request(pre_reserve=True)
                    result_index, row = _run_task_on_lane(index, task, fan_clock)
                except _STOP_TYPES as error:
                    reason = getattr(error, "reason", None)
                    if reason not in ("budget_exhausted", "estimate_unavailable"):
                        raise
                    result_index, row = index, {
                        "text": None, "lane": None, "use_name": None, "model": None,
                        "billed": False, "cost": 0.0, "reason": reason, "error": str(error)}
                finally:
                    _release_unsent_paid_request(pre_ticket)
                    with _budget_condition:
                        _budget_pre_reserved.pop(index, None)
                    _execution_accessors.bulk_budget_task_index_context.reset(budget_token)
                row.update(fan_clock.task_deadlines(index).timing_outcome(_time.monotonic()))
                if row.get("deadline_timing") == "past_grace":
                    row.update(text=None, outcome=_execution_accessors.DEADLINE_EXCEEDED,
                               reason="past_grace", error="task completed past execution grace")
                return result_index, row

            _fut_idx = {}

            def _settle_fan_future(fut, future_indices=_fut_idx, callback_bound=_task_bound_s):
                nonlocal _spent, _budget_uncertain
                try:
                    i, res = fut.result()
                except _STOP_TYPES:
                    raise                                    # a deliberate stop (spend refusal) HALTS the whole fan — never buried
                except Exception as _e:
                    # BELT-AND-SUSPENDERS ("no crashes EVER"): the per-task runners RETURN rows (a queue timeout is a
                    # dispatch_saturated row, not a raise). If anything UNEXPECTED still escapes one task, it becomes
                    # THAT task's miss row here, never an abort of the chunk/fan or a crash of the caller. Only a
                    # deliberate stop (caught just above) may stop the fan.
                    i, res = future_indices[fut], {"text": None, "lane": "?", "use_name": "?", "model": "?", "billed": False,
                                             "reason": "task_crashed", "error": f"{type(_e).__name__}: {str(_e)[:70]}"}
                results[i] = res
                with _budget_condition:
                    actual_cost = float(res.get("cost") or 0.0)
                    _spent += actual_cost
                    if actual_cost > 0:
                        _budget_settled_costs.append(actual_cost)
                    tickets = [ticket for ticket in _budget_pending.pop(i, []) if ticket["sent"]]
                    if tickets:
                        uncertain_tickets = tickets[:-1] if actual_cost > 0 else tickets
                        _budget_uncertain += sum(ticket["estimate"] for ticket in uncertain_tickets)
                    _budget_pre_reserved.pop(i, None)
                    _budget_condition.notify_all()
                try:
                    if settled_result_callback is not None:
                        _settle_callback_with_bound(settled_result_callback, i, res, callback_bound)
                finally:
                    _checkpoint(i, res)

            from functools import partial as _paid_partial
            _paid_wrapper = (_paid_partial(limit_bulk_paid_provider_send, _paid_send_semaphore,
                                           _reserve_paid_request, _release_unsent_paid_request)
                             if _paid_send_semaphore is not None or _budget is not None else None)
            _paid_send_token = _execution_accessors.bulk_paid_send_wrapper_context.set(_paid_wrapper)
            def coordinate_bulk_chunk_admission(
                    chunk=chunk, _fan_worker_count=_fan_worker_count,
                    _fut_idx=_fut_idx, _task_bound_s=_task_bound_s, c0=c0,
                    _paid_send_token=_paid_send_token, ex=ex,
                    _fan_pools=_fan_pools, _fan_future_pool=_fan_future_pool,
                    _fan_worker_wait_deadlines=_fan_worker_wait_deadlines,
                    _lost_worker_indices=_lost_worker_indices):
                nonlocal _fan_timed_out, _fan_deliberate_stop, _fan_event, _budget_final_refusal
                try:
                    _pending = {}
                    _next_chunk_task = iter(chunk)
                    _chunk_exhausted = False
                    _unknown_probe = 1
                    _last_width = None
                    _issued_count = 0

                    def available_bulk_fan_pool(_fan_pools=_fan_pools,
                                                _lost_worker_indices=_lost_worker_indices):
                        if _lost_worker_indices:
                            usable = sum(state["capacity"] - state["lost"] for state in _fan_pools.values())
                            needed = min(_fan_worker_count - usable, len(chunk) - _issued_count)
                            if needed > 0:
                                available = measured_bulk_thread_bound(needed, minimum=0)
                                if available > 0:
                                    replacement = _cf.ThreadPoolExecutor(max_workers=min(needed, available))
                                    _fan_pools[replacement] = {"capacity": min(needed, available), "active": 0, "lost": 0}
                                    return replacement
                        for pool, state in _fan_pools.items():
                            if state["active"] + state["lost"] < state["capacity"]:
                                return pool
                        return None

                    while _pending or not _chunk_exhausted:
                        if _fan_deliberate_stop is not None and not _pending:
                            break
                        _fan_event.clear()
                        if _requested_fan_width is not None:
                            _current_width = min(_fan_worker_count, int(_requested_fan_width))
                            _current_source = _width_source
                        elif _vision or _pinned:
                            _current_width = min(_fan_worker_count, LEGACY_PAID_FAN_WIDTH)
                            _current_source = _width_source
                        else:
                            _current_width, _current_source = bulk_plan_fan_width(
                                arms, dispatch, _fan_worker_count, _unknown_probe)
                        if _current_width != _last_width:
                            _last_width = _current_width
                            if stats is not None:
                                stats["fan_width"] = _current_width
                                stats["fan_width_source"] = _current_source
                            if len(_fut_idx) == 0:
                                _bulk_notify(f"bulk width {_current_width} from {_current_source}")
                        while len(_pending) < _current_width and not _chunk_exhausted and _fan_deliberate_stop is None:
                            _submit_pool = available_bulk_fan_pool()
                            if _submit_pool is None:
                                break
                            with _budget_condition:
                                _cap_committed = (_budget is not None and _budget_paid_seen
                                                  and _budget_committed() >= _budget)
                                _cap_spent = _budget is not None and _budget_paid_seen and _spent >= _budget
                                if (_cap_spent or (_cap_committed and not _pending)) and not _budget_pending:
                                    _budget_final_refusal = True
                            if _cap_committed and not _budget_final_refusal:
                                break
                            try:
                                i = next(_next_chunk_task)
                            except StopIteration:
                                _chunk_exhausted = True
                                break
                            _issued_count += 1
                            if _budget_final_refusal:
                                try:
                                    estimate = _paid_task_estimate(i)
                                except _STOP_TYPES:
                                    estimate = None
                                if estimate is not None:
                                    with _budget_condition:
                                        used = _budget_committed()
                                        cannot_fit = used + estimate > _budget
                                        can_settle = _budget_has_settling_ticket()
                                    if cannot_fit and not can_settle:
                                        row = _budget_refused_row(used, estimate)
                                        results[i] = row
                                        try:
                                            if settled_result_callback is not None:
                                                _settle_callback_with_bound(settled_result_callback, i, row, _task_bound_s)
                                        finally:
                                            _checkpoint(i, row)
                                        continue
                            _task_admission_bound, _task_execution_bound = _task_clock_bounds(i, _current_width)
                            _task_clock = FanAdmissionClock([i], admission_bound=_task_admission_bound,
                                                             execution_bound=_task_execution_bound,
                                                             monotonic=_time.monotonic,
                                                             admission_callback=admission_callback,
                                                             start_on_worker=True)
                            if not _fut_idx:
                                _fan_event = _task_clock.event
                            else:
                                _task_clock.event = _fan_event
                            _task_fan_clocks[i] = _task_clock
                            fut = _submit_pool.submit(contextvars.copy_context().run, _run_and_stamp_task,
                                                      i, tasks[i], _task_clock)
                            _fan_worker_wait_deadlines[fut] = FanAdmissionClock(
                                [], admission_bound=_task_clock.admission_bound,
                                execution_bound=_task_clock.execution_bound,
                                monotonic=_time.monotonic).admission_deadline
                            _fan_pools[_submit_pool]["active"] += 1
                            _fan_future_pool[fut] = _submit_pool
                            _fut_idx[fut] = i
                            _pending[fut] = i
                            fut.add_done_callback(lambda _fut, event=_fan_event: event.set())
                        for fut, i in list(_pending.items()):
                            if fut.done():
                                _pending.pop(fut)
                                _fan_pools[_fan_future_pool[fut]]["active"] -= 1
                                try:
                                    _settle_fan_future(fut)
                                except _STOP_TYPES as _deliberate_stop:
                                    if _fan_deliberate_stop is None:
                                        _fan_deliberate_stop = _deliberate_stop
                            else:
                                _task_clock = _task_fan_clocks[i]
                                _reason = _task_clock.expired(i)
                                if _reason is None and _time.monotonic() >= _fan_worker_wait_deadlines[fut]:
                                    with _task_clock.lock:
                                        if _task_clock.started is None:
                                            _task_clock.admitted[i] = _FAN_ADMISSION_REFUSED
                                            _reason = "dispatch_saturated"
                                if _reason:
                                    _pending.pop(fut)
                                    _fan_timed_out = True
                                    cancelled = fut.cancel()
                                    _pool_state = _fan_pools[_fan_future_pool[fut]]
                                    _pool_state["active"] -= 1
                                    if not cancelled:
                                        _pool_state["lost"] += 1
                                        _lost_worker_indices.add(i)
                                    _abandon_paid_task(i)
                                    res = {"text": None, "lane": None, "use_name": None, "model": None,
                                           "billed": False, "reason": _reason,
                                           "error": (f"queue admission wait exhausted {_task_clock.admission_bound:.3f}s bound"
                                                     if _reason == "dispatch_saturated" else
                                                     f"fan coordinator exceeded derived {_reason} bound")}
                                    if _reason != "dispatch_saturated":
                                        res["reason"] = "past_grace"
                                        res["outcome"] = _execution_accessors.DEADLINE_EXCEEDED
                                        res.update(_task_clock.task_deadlines(i).timing_outcome(_time.monotonic()))
                                        res["elapsed_observed_s"] = res.pop("elapsed_s")
                                        res["deadline_timing"] = "past_grace"
                                    results[i] = res
                                    try:
                                        if settled_result_callback is not None:
                                            _settle_callback_with_bound(settled_result_callback, i, res, _task_bound_s)
                                    finally:
                                        _checkpoint(i, res)
                        if _requested_fan_width is None and not (_vision or _pinned):
                            _all_admitted = _pending and all(
                                _task_fan_clocks[i].admitted_at(i) is not None for i in _pending.values())
                            if _all_admitted and any(capacity is None for capacity in fan_lane_capacities(arms, dispatch).values()):
                                _unknown_probe += 1
                                if _unknown_probe <= _fan_worker_count and not _chunk_exhausted:
                                    continue
                        if _pending:
                            _next = min(min(_task_fan_clocks[i].deadline(i), _fan_worker_wait_deadlines[fut])
                                        if _task_fan_clocks[i].started is None else _task_fan_clocks[i].deadline(i)
                                        for fut, i in _pending.items())
                            _fan_event.wait(max(0.0, _next - _time.monotonic()))
                        elif not _chunk_exhausted and available_bulk_fan_pool() is None:
                            _stuck = sorted(_lost_worker_indices)
                            for i in _next_chunk_task:
                                res = {"text": None, "lane": None, "use_name": None, "model": None,
                                       "billed": False, "reason": "worker_capacity_exhausted",
                                       "error": f"no replacement worker fits; stuck calls at task indices {_stuck}",
                                       "stuck_calls": _stuck}
                                results[i] = res
                                try:
                                    if settled_result_callback is not None:
                                        _settle_callback_with_bound(settled_result_callback, i, res, _task_bound_s)
                                finally:
                                    _checkpoint(i, res)
                            _chunk_exhausted = True
                finally:
                    _execution_accessors.bulk_paid_send_wrapper_context.reset(_paid_send_token)
                    # Normal chunks still drain completely. A timed-out chunk never joins a wedged worker; Python cannot
                    # preempt it, and admitted calls remain uncancelled so any eventual billing is recorded by the ledger.
                    for pool in _fan_pools:
                        pool.shutdown(wait=not _fan_timed_out)
            coordinate_bulk_chunk_admission()
            if _fan_deliberate_stop is not None:
                raise _fan_deliberate_stop
    # on_miss="batch": the lanes ran with NO realtime fallback; take the MISS SET (rows with no text) as ONE group
    # and degrade it toward BATCH, not per-task realtime. With batch_submit, submit the whole remainder ONCE and
    # mark those rows queued_batch (async — never block on the 24h window); without it, mark them batch_eligible so
    # the caller routes them to its own batch path. A DELIBERATE stop from the submit HALTS (never hidden); any other
    # submit failure leaves the misses batch_eligible with a loud notice (never silently "queued" when it wasn't).
    if on_miss == "batch":
        if batch_submit is None:
            # DEFAULT batch leg (the "wire the batch decision to a real submission" path): if a batch model is
            # resolvable — this call's `batch_model=` or config advisor.batch_model — submit the overflow to the
            # OpenAI /v1/chat/completions Batch API (~half realtime) via submit_chat_tasks, which estimate-firsts and
            # request-caps inside guarded_submit (`batch_cap=` / advisor.batch_cap_usd = the optional $ ceiling). No
            # batch model → batch_submit stays None → misses fall through to batch_eligible below: an uncapped
            # auto-submit never happens by omission. A submit ERROR (incl. a non-OpenAI model) RAISES here so the
            # existing handler records the admitted submission as unknown, with a loud notice.
            from ... import config as _config
            _bm = batch_model or _config._cfg_get("advisor", "batch_model", None)
            if _bm:
                _bcap = batch_cap if batch_cap is not None else _config._cfg_get("advisor", "batch_cap_usd", None)
                from ... import submit as _submit_mod

                def batch_submit(_miss, _m=_bm, _cap=_bcap, _sm=_submit_mod):
                    _r = _sm.submit_chat_tasks(_miss, _m, system=system, schema=schema,
                                               intent=intent, cap_dollars=_cap)
                    if _r.get("error"):
                        raise RuntimeError(_r["error"])   # admitted submission outcome is unknown
                    return _r.get("batch_id")
        miss_idx = [i for i in range(len(tasks)) if not (results[i] or {}).get("text")
                    and (results[i] or {}).get("outcome") != _execution_accessors.DEADLINE_EXCEEDED
                    and i in _task_fan_clocks and _task_fan_clocks[i].admitted_at(i) is None]
        if miss_idx:
            handle, _submitted, _batch_failed = None, False, False
            if callable(batch_submit):
                try:
                    miss_idx = [i for i in miss_idx if _task_fan_clocks[i].record_fan_admission(i)]
                    if miss_idx:
                        handle = batch_submit([tasks[i] for i in miss_idx])
                        _submitted = True
                except _STOP_TYPES:
                    raise
                except Exception as _e:
                    _batch_failed = True
                    _bulk_notify(f"on_miss=batch: batch_submit raised ({type(_e).__name__}: {str(_e)[:60]}) — "
                                 f"{len(miss_idx)} admitted miss(es) have an unknown submission outcome")
            for i in miss_idx:
                row = dict(results[i] or {})
                if _submitted:
                    row["reason"], row["batch"] = "queued_batch", handle
                elif _batch_failed:
                    row["reason"] = "batch_submission_failed_after_admission"
                else:
                    row["reason"] = "batch_eligible"
                results[i] = row
    if stats is not None and _ck_failures[0]:                # a degraded RESUME guarantee rides stats, not just a notice
        stats["checkpoint_failures"] = _ck_failures[0]
    return _finalize(results)


def _bulk_most_expensive_arm_estimate(distinct_tasks, arms, system, out_tok):
    """Price each task at its most expensive arm; unknown prices invalidate the estimate."""
    from ... import pricing, provider_tokens
    unpriced, total, selected_models = set(), 0.0, set()
    for task in distinct_tasks or [None]:
        costs = []
        for lane, use_name in arms:
            provider = _reference_data_accessors.resolve_lane_provider(lane)
            model = f"{provider}:{use_name}"
            text = ((system + "\n") if system else "") + (str(task) if task is not None else "")
            in_tok = provider_tokens.count_text(text, provider=provider, model=model)
            try:
                cost = pricing.realtime_cost(model, in_tok, out_tok, provider=provider)
                if cost is None:
                    raise ValueError("missing realtime price")
                costs.append((float(cost), model))
            except (KeyError, TypeError, ValueError):
                unpriced.add(model)
        if task is not None and costs:
            maximum = max(cost for cost, _ in costs)
            total += maximum
            selected_models.update(model for cost, model in costs if cost == maximum)
    return (None if unpriced else total), sorted(unpriced), sorted(selected_models)


def estimate_fan(tasks, intent, system=None, lanes=None, tier=None, out_est=None):
    """ZERO-SPEND preview of a bulk_delegate fan — the estimate-first discipline for the LANE path. bulk_delegate
    itself just runs; this answers "what would it cost / where would it land" BEFORE a single call is made. Returns
    a plan dict, never touches a lane or an API:
      · n_tasks / n_distinct — total vs DISTINCT calls (identical tasks share one content key → one real call), so
        the dedup win is visible before running;
      · arms — the (lane, model) set the fan WOULD spread across, resolved the SAME way bulk_delegate resolves it
        (tier= → each lane's right-sized model; else the bandit's GOOD lanes for this intent), reserved lanes
        filtered out identically; or `viable=False` + a reason when none is available (no spend either way);
      · est_metered_usd_worst — an estimate pricing each distinct task at its most expensive arm's metered API.
        Input tokens are counted from task and system text; output tokens are estimated from measured p99,
        caller input, or a configured nominal. The result is not a spend ceiling or generation limit.
        `metered_most_expensive_arm_estimate_basis` identifies the selected models and output estimate basis.
    Mirrors crossllm's "budget_usd is None → estimate only, never spends" pattern for the lane fan."""
    import hashlib as _hl
    from ... import lane_economics, provider_tokens
    tasks = list(tasks)
    n_tasks = len(tasks)
    # DISTINCT calls: identical (system+task+intent) collapse to one content key — the same identity bulk_delegate's
    # resume uses — so the preview counts the calls that will actually run, not the raw list length.
    seen = set()
    for t in tasks:
        h = _hl.sha256((str(system) + "\x00" + str(t) + "\x00" + str(intent)).encode("utf-8", "replace"))
        seen.add(h.hexdigest()[:24])
    n_distinct = len(seen)

    # ARMS — resolved identically to bulk_delegate (tier group models, else the intent's good lanes), then the SAME
    # reserved-lane filter. A refusal here is a $0 "this fan can't run as asked" answer, not an error.
    if tier:
        _pool = _lane_gate_effective_pool(lanes)
        _declared = [(ln, m) for ln in _pool
                     if (m := _reference_data_accessors.resolve_lane_model_for_tier(ln, tier))]
        ceiling_arms = _declared
        arms = [(ln, m) for ln, m in _declared if not _execution_accessors.resolve__lane_cooling(ln)]
        if not arms:
            reason = "tier_undeclared" if not _declared else "all_lanes_cooling"
            note = (_tier_excluded_lane_details(_pool, tier) if not _declared else
                    f"--tier {tier!r}: every declared lane is cooling — nothing to estimate.")
            return {"viable": False, "reason": reason, "n_tasks": n_tasks, "n_distinct": n_distinct, "arms": [],
                    "est_metered_usd_worst": 0.0, "note": note}
    else:
        arms = _bulk_arms(intent, lanes=lanes)
        ceiling_arms = arms
        if not arms:
            return {"viable": False, "reason": "no_viable_lane", "n_tasks": n_tasks, "n_distinct": n_distinct,
                    "arms": [], "est_metered_usd_worst": 0.0,
                    "note": "no viable lane (set advisor.lane_models; check `spendguard lanes`) — nothing to estimate."}
    with lane_economics.prompt_reservation_scope():
        _reserved = sorted(ln for ln in {a[0] for a in arms} if lane_economics.prompt_lane_reserved(ln))
        if _reserved:
            arms = [a for a in arms if a[0] not in _reserved]
        if not arms:
            return {"viable": False, "reason": "all_lanes_reserved", "n_tasks": n_tasks, "n_distinct": n_distinct,
                    "arms": [], "est_metered_usd_worst": 0.0,
                    "note": f"every viable lane is reserved ({'; '.join(lane_economics.prompt_reservation_explanation(ln) for ln in _reserved)}) — nothing to estimate."}

    # OUTPUT tokens — the intent's MEASURED p99 (never a literal nobody picked); fall back to a caller value, then a
    # config nominal, recording which basis was used so the estimate is auditable.
    out_tok, out_basis = resolve_bulk_output_token_estimate(intent, out_est=out_est)

    # Plan values follow the round-robin allocation; the estimate considers every arm for every task.
    distinct_tasks, seen2 = [], set()
    for t in tasks:
        k = _hl.sha256((str(system) + "\x00" + str(t) + "\x00" + str(intent)).encode("utf-8", "replace")).hexdigest()[:24]
        if k not in seen2:
            seen2.add(k); distinct_tasks.append(t)
    _sys = str(system or "")
    lane_values = {}
    for j, t in enumerate(distinct_tasks):
        ln, use_name = arms[j % len(arms)]
        prov = _reference_data_accessors.resolve_lane_provider(ln)
        model = f"{prov}:{use_name}"
        _txt = (_sys + "\n" + str(t)) if _sys else str(t)
        in_tok = provider_tokens.count_text(_txt, provider=prov, model=model)   # PROVIDER-AWARE (real BPE × factor)
        lane_value = _reference_data_accessors.resolve_use_name_cost(use_name, in_tok, out_tok, lane=ln)
        row = lane_values.setdefault(ln, {"lane": ln, "basis": out_basis, "estimated_plan_value_usd": 0.0})
        if lane_value is None:
            row["basis"], row["estimated_plan_value_usd"] = "unknown", None
        elif row["estimated_plan_value_usd"] is not None:
            row["estimated_plan_value_usd"] += lane_value
    est, unpriced_models, priced_models = _bulk_most_expensive_arm_estimate(distinct_tasks, ceiling_arms, _sys, out_tok)
    estimate_basis = (f"Each distinct task uses its most expensive priced arm: {', '.join(priced_models) or 'none'}. "
                      f"Output size is estimated at {out_tok} tokens ({out_basis}); it is not a generation limit.")
    from ... import dispatch
    lane_capacities = fan_lane_capacities(arms, dispatch)
    _shared_lane_quota_cost = _lane_balance_quota_cost()
    quota = _shared_lane_quota_cost.quota_preflight(
        _shared_lane_quota_cost.planned_round_robin_lane_calls(n_distinct, [arm[0] for arm in arms], lane_capacities),
        intent=intent, auth_over_quota=True, lane_capacities=lane_capacities)
    return {"viable": True, "reason": None, "intent": intent, "n_tasks": n_tasks, "n_distinct": n_distinct,
            "lanes": [ln for ln, _ in arms],
            "arms": [f"{_reference_data_accessors.resolve_lane_provider(ln)}:{m}" for ln, m in arms],
            "quota": quota, "lane_plan_values": list(lane_values.values()),
            "est_metered_usd_worst": est, "metered_most_expensive_arm_estimate_basis": estimate_basis, "n_unpriced": len(unpriced_models), "unpriced_models": unpriced_models, "out_tok": out_tok, "out_basis": out_basis,
            "note": f"Plan value is estimated separately for {len(arms)} lane(s); most-expensive-arm metered estimate {est} if all {n_distinct} distinct "
                    f"tasks fell to the metered API (out={out_tok} tok, {out_basis})"
                    + (f"; unpriced models: {', '.join(unpriced_models)}" if unpriced_models else "")}


def _metered_substitute(subs, primary_spec):
    """Cheapest AFFORDABLE confirmed metered substitute for an intent, or None. A 'provider:model' spec counts as
    METERED here when its provider has NO subscription lane (_execution_accessors.resolve__LANES()) — so it can only be served by the paid
    API — and is a provider we can actually call (_execution_accessors.PROVIDERS). Ranked by route_utility.rank_metered
    (cheapest-per-token that still has prepay first; an exhausted sunk-pool balance surfaces available=False and is
    skipped, never picked). route_decision is prompt-free, so the ranking uses a config NOMINAL call size
    (ROUTE_EST_IN/OUT) — a stable unit-price PROXY for WHICH cheap substitute to pick; the real call is billed
    exactly by the provider. Free lanes are always preferred UPSTREAM of this; it is the reactive last hop before
    paying full price on the ORIGINAL model, and it never leaves the user-CONFIRMED substitute set."""
    metered = [s for s in subs
               if s != primary_spec
               and not _execution_accessors.resolve__LANES().get(s.split(":", 1)[0], (None,))[0]      # no subscription lane → paid API only
               and s.split(":", 1)[0] in _execution_accessors.PROVIDERS]                    # …and a provider we can actually call
    if not metered:
        return None
    from . import route_utility
    nin = int(config._cfg_get("advisor", "route_est_in", None) or ROUTE_EST_IN_DEFAULT)
    nout = int(config._cfg_get("advisor", "route_est_out", None) or ROUTE_EST_OUT_DEFAULT)
    ranked = route_utility.rank_metered(metered, nin, nout)                     # cheapest-affordable first; rest surfaced
    return next((r for r in ranked if r["available"]), None)


def _intent_listed(intent, entries):
    """Is `intent` covered by a bandit allow/deny list? Exact name, or a PREFIX entry ending in ':' or '*'.

    WHY A PREFIX IS REQUIRED, not a nicety. Both lists were exact-match (`intent in entries`), which silently
    cannot express a FAMILY of intents whose names are generated per work item. honestreview's cross-vendor
    consensus panel labels every call `review:<filename>`, so denying it would have meant enumerating every file in
    every repo forever — i.e. the sanctioned "DENY an intent that genuinely needs the primary model" channel did not
    exist for the one caller that most needs it.

    MEASURED 2026-08-29, warden S1 wave 1: with `bandit_mode=optout` and an empty denylist, the bandit substituted
    `openai:gpt-5.5` for gemini (9x), zai (7x), moonshot (7x) and anthropic (7x). The panel's report still printed
    `anth=ok,moon=ok,gemi=ok` per file, so a FIVE-VENDOR consensus was really one model agreeing with itself while
    every count in the output claimed otherwise. Substituting the model is exactly right for work that needs AN
    answer and exactly wrong for work where WHICH MODEL ANSWERED is the measurement.

    Matching a trailing ':'/'*' is parsing a known shape, not deciding meaning."""
    for e in (entries or []):
        e = str(e)
        if e.endswith("*") and str(intent).startswith(e[:-1]):
            return True
        if e.endswith(":") and str(intent).startswith(e):
            return True
        if str(intent) == e:
            return True
    return False


def _effective_bandit_denylist():
    """Reader-side self-heal: source-credited pins remain effective if an external writer replaces the list."""
    configured = config._cfg_get("advisor", "bandit_denylist", None) or []
    credited = config._cfg_get("advisor", "bandit_denylist_sources", None) or {}
    return sorted(set(configured) | set(credited))


def bandit_list_coverage():
    """Which bandit allow/deny-list entries are UNMATCHED — they match NO intent recorded in the calls ledger. This
    is a FACT, not a verdict: the determination runs the SAME _intent_listed the router uses (exact / trailing ':'
    or '*' prefix) against the DISTINCT recorded intents, so an unmatched entry is one the router would never act on
    given what has actually been seen. It may be a typo, a stale name, OR an intent not yet run — which of those is
    for the operator to judge; the guard's job is only to make the absence VISIBLE (two unmatched denylist entries
    once sat in a live config and nothing said so — axis-4). {list_key: {entries, unmatched, seen_n, read_ok}} per
    configured list; unmatched is None when the ledger could not be read. Read-only, $0 — surfaced by `spendguard doctor`."""
    import sqlite3
    from spendguard.store.spend_search.ledger_read_contracts import LedgerReadError
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_known_call_intents as read_known_call_intents
    seen, read_ok = [], True
    try:
        seen = [row[0] for row in read_known_call_intents(include_internal=True)]
    except (sqlite3.Error, LedgerReadError):
        # ONLY a sqlite read failure is handled here (a config deliberate-stop from db_path() propagates). A read
        # FAILURE is not "no intents recorded" — flagging every entry DEAD then would cry wolf. 'cannot tell' !=
        # 'all dead': report read_ok=False, dead=None, and let the surface say "could not check", not invent a finding.
        read_ok = False
    out = {}
    for key in ("bandit_denylist", "bandit_intents"):
        entries = list(config._cfg_get("advisor", key, None) or [])
        if not entries:
            continue
        out[key] = {"entries": entries, "seen_n": len(seen), "read_ok": read_ok,
                    "sources": config._cfg_get("advisor", f"{key}_sources", None) or {},  # who REGISTERED each (register_critical)
                    "unmatched": ([e for e in entries if not any(_intent_listed(it, [e]) for it in seen)] if read_ok else None)}
    return out


def register_critical(patterns, source=None):
    """Register no-substitution VENDOR-CRITICAL intent patterns into advisor.bandit_denylist — the SANCTIONED way for a
    CONSUMER (e.g. warden) to keep its cross-vendor-panel pins in spendguard's config so they can't DRIFT from the
    consumer's own declaration. The REAL guarantee stays the per-call `no_substitution=True`; this belt-and-suspenders
    layer is now drift-proof AND attributable: `source` is recorded per pattern in advisor.bandit_denylist_sources, so
    `doctor` reads a not-yet-run REGISTERED pin as "registered by <source>" rather than flagging it as a possible typo.
    Idempotent — merge + sort + dedup; re-registering the same pattern is a no-op. Returns the merged denylist."""
    pats = sorted({p.strip() for p in (patterns or []) if p and p.strip()})
    cur = list(config._cfg_get("advisor", "bandit_denylist", None) or [])
    if not pats:
        return cur
    merged = sorted(set(cur) | set(pats))

    def _merge_pins(d):
        d = dict(d or {})
        adv = dict(d.get("advisor") or {})
        adv["bandit_denylist"] = merged
        if source:
            src = dict(adv.get("bandit_denylist_sources") or {})
            for p in pats:
                src[p] = source                          # last writer wins per pattern; a re-register just re-stamps it
            adv["bandit_denylist_sources"] = src
        d["advisor"] = adv
        return d
    config.update_json(config.CONFIG_JSON, _merge_pins, reason="register-critical",
                       required=True)   # CONFIG_JSON holds irreplaceable settings: a corrupt file RAISES (human repairs),
    #                                     never a silent decline this caller would report as a merged pin
    config.cfg_invalidate()                              # so the very next read (this process) sees the merged list
    return merged


def route_decision(intent, model, reactive=False, excluded=None, prompt=None, system=None):
    """(substitute_spec or None, why) — the routing brain, PURE (registry + utilisation only, no LLM; the agentic
    proposer fills the registry separately). Default OFF: an intent with no CONFIRMED substitute yields (None, …), so
    every existing call is unchanged.

    EFFECTIVE UTILISATION, not merely failover: the goal is to keep ALL the paid plans usefully used, so PROACTIVELY
    route an intent's work to the LEAST-utilised acceptable substitute whenever that plan sits more than
    `advisor.lane_balance_margin` BELOW the primary's utilisation (fill idle capacity; the margin stops thrashing
    once plans are balanced). REACTIVE (reactive=True): the primary lane just FAILED — take the least-utilised
    available substitute regardless of the margin, before the metered API. NEVER routes onto a cooling lane, nor
    onto one that cannot carry `prompt` whole."""
    from spendguard.generate.execution import lane_carries_prompt
    if not intent:
        return None, "no intent set — nothing to key substitutes on"
    excluded = set(excluded or ())
    subs = substitutes_for(intent)
    if not subs:
        # BANDIT (advisor.lane_bandit, default OFF): with no CONFIRMED substitute, let the LEARNED router pick a
        # cross-provider arm to shed to — equal-start across the delegate lanes, then the learned winner. This is how
        # hot claude-code work moves onto the idle lanes on the MAIN path. GATED to an explicit ALLOWLIST
        # (advisor.bandit_intents) so it only ever redirects intents the user has marked SAFE to run on another
        # model — never work that needs a specific model (e.g. a gpt-5-mini batch). META intents stay caged; never
        # the primary's own lane; never a cooling arm. Quality is LEARNED from bake-offs (`delegate` / `--bakeoff`);
        # this side just EXPLOITS what's known + explores untried. Empty allowlist ⇒ main-path routing stays inert.
        try:
            from ...advisor import META as _META
        except Exception:
            _META = "spendguard"
        _bandit_on = str(config._cfg_get("advisor", "lane_bandit", False)).strip().lower() in ("1", "true", "yes", "on")
        # ELIGIBILITY — two modes. `allowlist` (default, conservative): shed ONLY intents the user marked safe in
        # advisor.bandit_intents. `optout` (advisor.bandit_mode=optout): shed EVERY intent EXCEPT META and an explicit
        # advisor.bandit_denylist — the "use the idle plans by default" posture. Either way the arms EXCLUDE the primary
        # (claude) lane and choose_arm picks the LEARNED-best substitute (or explores an untried one), so quality stays
        # governed by the bake-off learning; DENY an intent that genuinely needs the primary model.
        _mode = str(config._cfg_get("advisor", "bandit_mode", "allowlist")).strip().lower()
        if _mode == "optout":
            _eligible = not _intent_listed(intent, _effective_bandit_denylist())
        else:
            _eligible = _intent_listed(intent, config._cfg_get("advisor", "bandit_intents", None))
        if _bandit_on and not str(intent).startswith(_META) and _eligible:
            try:
                from ... import lane_bandit, lane_economics
                _prim_lane = _execution_accessors.resolve__LANES().get(_execution_accessors.resolve_provider_for(model), (None,))[0]
                # exclude the primary lane AND any prompt-metered lane whose self-use cap is reached (reserve its
                # stops-dead prompt budget for real coding rather than spend it on discretionary bandit work)
                _arms = [a for a in _reference_data_accessors.resolve_arms(
                    config._cfg_get("advisor", "delegate_lanes", None))
                         if a[0] != _prim_lane and not lane_economics.prompt_lane_reserved(a[0])
                         and f"{_reference_data_accessors.resolve_lane_provider(a[0])}:{a[1]}" not in excluded
                         and lane_carries_prompt(a[0], prompt, system)]
                _arm = lane_bandit.choose_arm(intent, _arms)
                if _arm:
                    return (f"{_reference_data_accessors.resolve_lane_provider(_arm[0])}:{_arm[1]}",
                            f"bandit → {_arm[0]} ({_arm[1]})")
            except Exception:
                pass
        return None, "no confirmed substitute for this intent (propose+confirm first)"
    prov = _execution_accessors.resolve_provider_for(model)
    util = {l["lane"]: l for l in lane_utilization()["lanes"]}
    primary_lane = _execution_accessors.resolve__LANES().get(prov, (None,))[0]
    _pu = (util.get(primary_lane) or {}).get("utilization")
    pu = float(_pu) if _pu is not None else 0.0
    # rank the acceptable, available substitutes by recent CALL VOLUME — LEAST-LOADED first (spread evenly across
    # the free plans; ranking by $-utilisation alone piled every overflow onto the cheapest-$ lane while its plan
    # quota was being spent). $-utilisation is the tiebreaker.
    ranked = []
    for spec in subs:
        if spec in excluded:
            continue
        slane = _execution_accessors.resolve__LANES().get(spec.split(":", 1)[0], (None,))[0]
        if not slane or slane == primary_lane or _execution_accessors.resolve__lane_cooling(slane):   # skip unknown/self/cooling lanes
            continue
        if not lane_carries_prompt(slane, prompt, system):
            continue
        _s = util.get(slane) or {}
        _su = _s.get("utilization")
        ranked.append((_s.get("calls_recent", 0), float(_su) if _su is not None else 0.0, spec, slane))
    if not ranked:
        # No FREE substitute LANE available (all cooling / same plan / none configured). REACTIVE ONLY: before the
        # caller pays FULL price on the ORIGINAL model's metered API, take the cheapest AFFORDABLE confirmed METERED
        # substitute (route_utility.rank_metered) — still inside the user-confirmed set, still surfaced/recorded by
        # the caller. Proactive never pays to fill idle plans, so it stops here.
        if reactive:
            _m = _metered_substitute(subs, model)
            if _m:
                return _m["target"], (f"primary lane {primary_lane} FAILED, no idle plan → cheapest metered "
                                      f"substitute {_m['target']} ({_m['why']})")
        return None, "no available substitute lane right now (all cooling, or same plan as primary)"
    ranked.sort(key=lambda t: (t[0], t[1]))
    _cr, su, spec, slane = ranked[0]
    if reactive:
        return spec, f"primary lane {primary_lane} FAILED → {spec} on {slane} ({su:.1f}x used)"
    margin = _utilization_ratio_setting("lane_balance_margin", 0.5)
    if pu - su >= margin:
        return spec, f"balance: {primary_lane} {pu:.1f}x vs idle {slane} {su:.1f}x → {spec} (fill idle plan)"
    return None, f"plans already balanced ({primary_lane} {pu:.1f}x vs best {slane} {su:.1f}x, margin {margin})"


def format_utilization():
    """One line per lane for `spendguard lanes --balance` and the router's rationale. Pure est-VALUE (plan usage) —
    split from billed $ per the cost-display rule, and explicitly NOT the provider's quota."""
    u = lane_utilization()
    approx = "" if all(l["fee_exact"] for l in u["lanes"]) else \
        "   (per-lane fee = plan total ÷ lanes; set subscription.lane_plans for exact)"
    star = "*" if u["fee_is_default"] else ""
    head = f"per-plan UTILISATION this month — est-value ÷ plan fee{star}; NOT billed, NOT provider quota:{approx}"
    lines = [head]
    label = {"hot": "🔥 HOT  — shed FROM", "idle": "💤 IDLE — absorb overflow", "warm": "·  ok"}
    for l in u["lanes"]:
        util = f"{l['utilization']:.2f}x" if l["utilization"] is not None else "n/a"
        stale = "" if l["fresh"] else "  (STALE cache — run `spendguard receipt` to refresh)"
        lines.append(f"  {l['lane']:12s} ({l['provider']:9s})  est-value ${l['est_value_month']:>9.2f} / "
                     f"${l['plan_fee']:>6.0f} = {util:>7}  {label[l['state']]}{stale}")
    return "\n".join(lines)


# ── the AGENTIC "model proposes" step (authorization = model proposes, you confirm once). A cheap judge decides which
#    idle-lane CANDIDATE models are acceptable substitutes for an INTENT; the result is recorded PENDING, never used
#    until Ash confirms. Acceptability is a MEANING judgement → an LLM decides it, never a keyword (CLAUDE.md). ──
_PROPOSE_SYS = ("You route LLM work across paid subscription plans to use idle capacity without hurting quality. "
                "Given an INTENT (what the task does), the PRIMARY model in use, and CANDIDATE substitute models on "
                "other (idle) plans, decide which candidates are ACCEPTABLE substitutes — a model whose output would "
                "be GOOD ENOUGH for THIS intent. Be conservative: exclude a candidate if the intent plausibly needs "
                "capability it may lack (deep reasoning, long context, a specific modality). Return only the "
                "acceptable candidate ids, exactly as given.")
_PROPOSE_SCHEMA = {"type": "object", "additionalProperties": False,
                   "properties": {"acceptable": {"type": "array", "items": {"type": "string"}},
                                  "rationale": {"type": "string"}},
                   "required": ["acceptable", "rationale"], "nonempty": ["rationale"]}
_PROPOSE_OUT = 800               # OUTPUT budget for the proposal (a short id list + rationale) — NAMED, not a bare literal


def candidate_models():
    """Substitute candidates = a representative model per IDLE lane, from config `advisor.lane_models` {lane: model}
    (e.g. {"codex":"gpt-5.5","gemini":"gemini-3.7-flash-high","zai-coding":"glm-4.6"}). No hardcoded model list — the
    user declares which model each plan offers; unset → no candidates (the proposer says so)."""
    lm = config._cfg_get("advisor", "lane_models", None) or {}
    idle = set(idle_lanes())
    if not isinstance(lm, dict):
        return []
    return [f"{prov}:{lm[lane]}" for prov, (lane, _m) in _execution_accessors.resolve__LANES().items()
            if lane in idle and lm.get(lane)]


def propose_substitutes(intent, primary_model, candidates=None):
    """AGENTIC 'model proposes' step: a cheap judge (advisor.judge_model) decides which idle-lane candidate models are
    acceptable substitutes for `intent`, RECORDED AS PENDING for Ash to confirm (never auto-used). Caged as the
    meta intent so its own tiny spend is attributed. Returns {acceptable, rationale, pending}."""
    cands = candidate_models() if candidates is None else list(candidates)
    if not cands:
        return {"acceptable": [], "rationale": "no idle-lane candidate models configured (set advisor.lane_models)",
                "pending": pending_for(intent)}
    from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
    judge = config._cfg_get("advisor", "judge_model", None) or config.advisor_judge_model()
    prompt = (f"INTENT: {intent}\nPRIMARY model (currently used): {primary_model}\n"
              f"CANDIDATE substitute models on idle plans: {cands}\n\n"
              f"Which of the candidates are acceptable substitutes for this intent? Return {{acceptable, rationale}}.")
    with _call_corpus_accessors.resolve_calls_context(intent="spendguard:substitute"):
        # no_substitution: the proposal is RECORDED as proposed_by=judge below — the bandit must not serve a different
        # model than the judge we attribute the decision to (measurement-identity integrity)
        r = _execution_accessors.resolve_call(judge, prompt, system=_PROPOSE_SYS, schema=_PROPOSE_SCHEMA, max_tokens=_PROPOSE_OUT,
                          no_substitution=True)
    from ... import output_contract
    obj, _ = output_contract.as_obj_lenient((r or {}).get("text") or "")   # lenient: malformed judge reply → (None,False), never raises
    acceptable = [c for c in cands if isinstance(obj, dict) and c in (obj.get("acceptable") or [])]  # only real candidate ids
    rationale = (obj.get("rationale") if isinstance(obj, dict) else "") or ""
    if acceptable:
        record_proposal(intent, primary_model, acceptable, proposed_by=judge)
    return {"acceptable": acceptable, "rationale": rationale[:500], "pending": pending_for(intent)}


# ── Stage 3: PROMPT ADAPTATION for a substitute model. The mechanical schema dialect is already handled downstream
#    (adapters.json_schema_request). This is the SEMANTIC layer: agentically rewrite the SYSTEM instruction for the
#    target model WITHOUT changing the task, recorded per (intent, target) so dispatch reuses it mechanically. It
#    composes with the eval gate — an adapted prompt on a new model is a new sig, so it still must pass its own
#    test+eval before it can scale, which is the honest guarantee that adaptation didn't quietly change the task. ──
_ADAPT_SYS = ("You adapt an existing SYSTEM prompt so it works well on a DIFFERENT model, WITHOUT changing the task. "
              "Keep every instruction, constraint, and output requirement identical in MEANING; only adjust phrasing "
              "or format conventions a different model family follows. Do NOT add, drop, or soften any requirement. "
              "If no change is warranted, return the original and changed=false.")
_ADAPT_SCHEMA = {"type": "object", "additionalProperties": False,
                 "properties": {"adapted_system": {"type": "string"}, "changed": {"type": "boolean"},
                                "note": {"type": "string"}},
                 "required": ["adapted_system", "changed", "note"], "nonempty": ["adapted_system"]}
_ADAPT_OUT = 2000                # OUTPUT budget — an adapted system can be as long as the original; NAMED, not a literal


def adapted_system_for(intent, target_model):
    """The RECORDED adapted system for (intent, target_model), or None. Mechanical — dispatch reads this, never an LLM."""
    a = ((_registry().get(intent) or {}).get("adapt") or {}).get(target_model)
    return a.get("system") if isinstance(a, dict) else None


def adapt_system(intent, target_model, system, model=None):
    """AGENTIC (Stage 3): rewrite `system` for `target_model` without changing the task, and RECORD it per
    (intent, target) so dispatch reuses it mechanically. Explicit step (run at confirm time or on demand), never in
    the hot path. Returns {adapted_system, changed, note}. A no-op that records the original when there is no system."""
    system = system or ""
    judge = model or config._cfg_get("advisor", "judge_model", None) or config.advisor_judge_model()
    if not system.strip():
        result = {"adapted_system": "", "changed": False, "note": "no system prompt to adapt"}
    else:
        from ... import output_contract
        from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
        prompt = (f"TARGET model: {target_model}\nINTENT: {intent}\n\nSYSTEM PROMPT TO ADAPT:\n{system}\n\n"   # WHOLE
                  # prompt — adapting a version truncated at 8000 chars drops the tail of the instructions; an
                  # over-window prompt is refused loudly by _execution_accessors.resolve_call, never clipped.
                  f"Adapt it for the target model WITHOUT changing the task. Return {{adapted_system, changed, note}}.")
        with _call_corpus_accessors.resolve_calls_context(intent="spendguard:adapt"):
            r = _execution_accessors.resolve_call(judge, prompt, system=_ADAPT_SYS, schema=_ADAPT_SCHEMA, max_tokens=_ADAPT_OUT)
        obj, _ = output_contract.as_obj_lenient((r or {}).get("text") or "")   # lenient: malformed reply → (None,False), never raises
        result = (obj if isinstance(obj, dict) and obj.get("adapted_system")
                  else {"adapted_system": system, "changed": False, "note": "adaptation unparseable — kept original"})

    def _store_adaptation(d):
        e = d.setdefault(intent, {})
        e.setdefault("adapt", {})[target_model] = {"system": result["adapted_system"],
                                                    "changed": bool(result.get("changed")),
                                                    "note": str(result.get("note") or "")[:300], "by": judge}
    config.update_json(_registry_path(), _store_adaptation, reason="lane-substitute-adapt",
                       quarantine_unparseable=True)   # rebuildable registry: recover a corrupt file, never a silent decline
    return result


from . import routing_accessors

routing_accessors.set__lane_fee_resolver(_lane_fee)
routing_accessors.set_lane_utilization_resolver(lane_utilization)
routing_accessors.set_bulk_delegate_resolver(bulk_delegate)
routing_accessors.set_queue_plan_drain_width_resolver(queue_plan_drain_width)
lane_fan_estimate = estimate_fan
routing_accessors.set_lane_fan_estimate_resolver(estimate_fan)


# Work-class signatures and estimate/test/eval for subscription lane fans.
import contextlib
import contextvars
import json

from spendguard.manage.admission import admission_accessors as _lane_gate_accessors
from spendguard.manage.admission.spend_refusal_error import GateBlocked, GateEvalCouldNotRun
from spendguard.store.reference_data import reference_data_accessors

LANE_FAN_MODEL = "subscription-lane-fan"
_lane_gate_test_active = contextvars.ContextVar("lane_gate_test_active", default=False)


def _lane_gate_effective_pool(lanes):
    return list(lanes or config._cfg_get("advisor", "delegate_lanes", None) or reference_data_accessors.resolve_lanes())


def resolve_lane_gate_judge(eval_model=None, *, read_only=False):
    """Resolve the pinned or catalog-default eval judge."""
    from spendguard.manage.admission import gate_eval_model
    model = gate_eval_model(eval_model, read_only=True) if read_only else gate_eval_model(eval_model)
    return model, "effective"


def recorded_lane_gate_judge_state(model, *, include_details=False):
    """Read recorded lane observations and candidate models without probing."""
    from datetime import datetime, timedelta, timezone
    from spendguard.analyze.measurement import LANE_HEALTH_FRESHNESS_HOURS, health_reds
    from spendguard.platform import platform_accessors

    lanes = _reference_data_accessors.resolve_lanes()
    try:
        reds = health_reds(read_only=True, resources=[("lane", lane) for lane in lanes], include_success=True)
    except Exception as error:
        raise RuntimeError(f"health store unreadable: {error}") from error
    try:
        provider = _execution_accessors.resolve_provider_for(model)
    except ValueError:
        provider = None
    judge_lane = None
    candidates = []
    state, timestamp, details = None, "", {}
    for lane in lanes:
        ok, observed = platform_accessors.resolve__last_probe_ok(lane, strict=True)
        lane_provider = _reference_data_accessors.resolve_lane_provider(lane)
        event = next((row for row in reds if (row.get("kind"), row.get("resource")) == ("lane", lane)), None)
        def observed_time(value):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                return parsed if parsed.tzinfo is not None else None
            except (AttributeError, TypeError, ValueError):
                return None
        now = datetime.now(timezone.utc)
        probe_time = observed_time(observed)
        event_time = observed_time(event.get("ts")) if event else None
        event_failure = event and event.get("reachable", 0) == 0
        if (event_failure and event_time is None) or (ok is False and probe_time is None):
            use_event = bool(event_failure and event_time is None)
            ready, recorded_at = False, event.get("ts") if use_event else observed
            status, fresh = False, False
        else:
            use_event = event_time is not None and (probe_time is None or event_time >= probe_time)
            recorded_at = event.get("ts") if use_event else observed
            latest_time = event_time if use_event else probe_time
            fresh = latest_time is not None and timedelta(0) <= now - latest_time <= timedelta(hours=LANE_HEALTH_FRESHNESS_HOURS)
            event_reachable = event.get("reachable") if use_event else None
            status = (bool(event_reachable) if event_reachable in (0, 1) else None) if use_event else ok
            ready = status if type(status) is bool and (fresh or status is False) else None
        if lane_provider == provider:
            judge_lane, state, timestamp = lane, ready, recorded_at
            details = {"status": status, "fresh": fresh, "recorded": event is not None or ok is not None or bool(observed),
                       "reason": event.get("reason") if use_event and event_failure else None}
        if ready:
            models = set(_reference_data_accessors.resolve_lane_model_ids(lane) or [])
            base = _reference_data_accessors.resolve_configured_base(lane)
            if base:
                models.add(base)
            unserved = set(_reference_data_accessors.resolve_lane_unserved_ids(lane) or [])
            excluded = [(m, "unserved" if m in unserved else "cooling") for m in sorted(models)
                        if m in unserved or _execution_accessors.resolve__lane_model_cooling(lane, m)]
            if lane_provider == "gemini":
                from spendguard.manage.admission.spend_refusal_error import LaneUnavailableRefusal
                for candidate in sorted(models - {m for m, _ in excluded}):
                    try:
                        _execution_accessors.resolve__compose_gemini_reasoning(candidate, None)
                    except LaneUnavailableRefusal:
                        excluded.append((candidate, "unserved"))
            available = sorted(models - {m for m, _ in excluded})
            candidates.append((lane, available, excluded) if excluded else (lane, available))
    result = (judge_lane, state, timestamp, candidates)
    return (*result, details) if include_details else result


def format_recorded_judge_candidates(candidates):
    """Format recorded-ready lanes and the models they serve."""
    return "; ".join(
        f"{entry[0]}: {', '.join(entry[1]) or 'no recorded models'}" +
        (" (excluded: " + ", ".join(f"{model} {reason}" for model, reason in entry[2]) + ")"
         if len(entry) > 2 else "") for entry in candidates) or "none"


FAN_AMBIGUOUS_ADMISSION = "broker_connection_lost_after_admission"


def lane_bulk_work_signature(intent, system=None, lanes=None, tier=None, refuse_billed=False, schema=None,
                             reasoning=None, metered_only=False, images=False, template_id=None,
                             template_version=None, vision_model=None, pinned_model=None, effective_arms=None,
                             eval_model=None, *, quality_bar=None, _legacy_pool_models=False, _legacy_pinned_scope=False):
    """Bind shared instructions and routing configuration, not individual chunks, to the gate."""
    import hashlib
    if pinned_model and not (_legacy_pool_models or _legacy_pinned_scope):
        work = {"intent": intent, "system": system, "schema": schema, "reasoning": reasoning,
                "images": images, "vision_model": vision_model, "pinned_model": pinned_model, "eval_model": eval_model}
        if quality_bar is not None:
            work["quality_bar"] = quality_bar.strip()
        work_digest = hashlib.sha256(json.dumps(work, sort_keys=True, default=str).encode()).hexdigest()
        return _lane_gate_accessors.resolve_sig(f"{LANE_FAN_MODEL}:{work_digest}", template_id=template_id,
                                                template_version=template_version)
    pool = sorted(_lane_gate_effective_pool(lanes))
    models = (pinned_model if pinned_model and not _legacy_pool_models else
              {lane: reference_data_accessors.resolve_lane_model_for_tier(lane, tier) for lane in pool}
              if tier else sorted(effective_arms if effective_arms is not None else _bulk_arms(intent, lanes=pool)))
    work = {"intent": intent, "system": system, "lanes": pool, "tier": tier,
            "models": models, "refuse_billed": refuse_billed, "schema": schema, "reasoning": reasoning,
            "metered_only": metered_only, "images": images, "vision_model": vision_model, "pinned_model": pinned_model,
            "eval_model": eval_model}
    if _legacy_pool_models or _legacy_pinned_scope:
        work.pop("eval_model")
    work_digest = hashlib.sha256(json.dumps(work, sort_keys=True, default=str).encode()).hexdigest()
    return _lane_gate_accessors.resolve_sig(f"{LANE_FAN_MODEL}:{work_digest}", template_id=template_id,
                                            template_version=template_version)


@contextlib.contextmanager
def _lane_gate_preview_scope():
    token = _lane_gate_test_active.set(True)
    try:
        yield
    finally:
        _lane_gate_test_active.reset(token)


def require_lane_bulk_gate(intent, count, system, lanes, tier, refuse_billed, schema, gate_sig, reasoning=None,
                           metered_only=False, images=False, template_id=None, template_version=None,
                           callable_work=False, vision_model=None, pinned_model=None, effective_arms=None,
                           eval_model=None):
    """Enforce that a fresh signature belongs to this exact lane work class."""
    if (_lane_gate_test_active.get() and count <= _lane_gate_accessors.resolve_preview_max()
            or _lane_gate_accessors.resolve_mode() == "off" or count < _lane_gate_accessors.resolve_preview_max()):
        return
    judge, _basis = resolve_lane_gate_judge(eval_model)
    submitted_status = _lane_gate_accessors.resolve_gate_status(gate_sig) if pinned_model and gate_sig else None
    quality_bar = submitted_status.get("eval_bar") if submitted_status else None
    expected = lane_bulk_work_signature(intent, system, lanes, tier, refuse_billed, schema, reasoning,
                                        metered_only, images, template_id, template_version, vision_model, pinned_model,
                                        effective_arms, judge, quality_bar=quality_bar)
    accepted = {expected}
    if pinned_model:
        accepted.add(lane_bulk_work_signature(intent, system, lanes, tier, refuse_billed, schema, reasoning,
                                              metered_only, images, template_id, template_version, vision_model,
                                              pinned_model, effective_arms))
        accepted.add(lane_bulk_work_signature(intent, system, lanes, tier, refuse_billed, schema, reasoning,
                                              metered_only, images, template_id, template_version, vision_model,
                                              pinned_model, effective_arms, judge))
        for legacy_options in ({"_legacy_pool_models": True}, {"_legacy_pinned_scope": True}):
            accepted.add(lane_bulk_work_signature(intent, system, lanes, tier, refuse_billed, schema, reasoning,
                                                 metered_only, images, template_id, template_version, vision_model,
                                                 pinned_model, effective_arms, **legacy_options))
    if callable_work and not (template_id and template_version):
        status = {"fresh": False, "reason": "callable work requires template_id and template_version"}
    else:
        status = (submitted_status or _lane_gate_accessors.resolve_gate_status(gate_sig)) if gate_sig in accepted else {
            "fresh": False, "reason": "signature missing or belongs to a different lane work class"}
        if gate_sig in accepted and not status.get("fresh"):
            for other in accepted - {gate_sig}:
                other_status = _lane_gate_accessors.resolve_gate_status(other)
                if other_status.get("fresh"):
                    status = other_status
                    break
    if status.get("fresh"):
        return
    _lane_gate_accessors.resolve__log_block(gate_sig or "lane-bulk", "lanes", count, None,
                        "blocked" if _lane_gate_accessors.resolve_mode() == "block" else "would-block")
    if _lane_gate_accessors.resolve_mode() == "block":
        error = GateBlocked(f"REFUSED: {count} tasks fanned onto lanes for {intent!r} without a fresh gate "
                            f"({status.get('reason')}). Run spendguard lanes --bulk {intent} --gate "
                            "with the same inputs and --quality-bar, then pass --gate-sig with its signature.")
        error.intent, error.count, error.threshold = intent, count, _lane_gate_accessors.resolve_preview_max()
        error.signature, error.gate_status = gate_sig, status
        raise error


def _lane_gate_sample_indexes(tasks, signature, limit):
    """Rank complete task contents with a work-class and whole-job digest."""
    import hashlib

    encoded = [json.dumps(task, sort_keys=True, default=str) for task in tasks]
    job = json.dumps(sorted(encoded), ensure_ascii=True)
    seed = hashlib.sha256((signature + job).encode()).digest()
    ranked = sorted(range(len(tasks)), key=lambda index: (
        hashlib.sha256(seed + encoded[index].encode()).digest(), encoded[index]))
    return sorted(ranked[:limit])


def _preflight_lane_gate_judge(model, *, deadline=None):
    """Require the exact judge to have a ready, admissible subscription lane."""
    from spendguard import platform
    from spendguard.manage.admission import admission_accessors as plan_admission
    from spendguard.manage.admission.spend_refusal_error import LaneUnavailableRefusal, SpendGateRefused

    try:
        provider = _execution_accessors.resolve_provider_for(model)
        lane = _execution_accessors.resolve__lane_for(provider)
        if not lane:
            raise LaneUnavailableRefusal("No ready subscription lane serves the eval judge.")
        raw_model = model.split(":", 1)[-1]
        if lane[0] == "gemini":
            _execution_accessors.resolve__compose_gemini_reasoning(raw_model, None)
        _execution_accessors.resolve_expire_judge_lane_marks(lane[0])
        if _execution_accessors.resolve__lane_model_cooling(lane[0], raw_model):
            raise LaneUnavailableRefusal("The eval judge model is cooling on its lane.")
        if raw_model in set(_reference_data_accessors.resolve_lane_unserved_ids(lane[0]) or []):
            raise LaneUnavailableRefusal("The eval judge model is marked unserved on its lane.")
        ready = plan_admission.resolve__ready(lane[0])
        _, _, recorded_at, _, details = recorded_lane_gate_judge_state(model, include_details=True)
        if not details.get("fresh"):
            refreshed = platform.probe_eval_judge_readiness(lane[0], deadline=deadline)
            if not refreshed.get("ok"):
                raise LaneUnavailableRefusal(
                    f"Lane readiness stale since {recorded_at or 'never measured'}; "
                    f"re-probe failed: {refreshed.get('error') or 'not ready'}.")
            ready = plan_admission.resolve__ready(lane[0])
        if not ready:
            raise LaneUnavailableRefusal("No ready subscription lane serves the eval judge.")
        _shared_lane_quota_cost = _lane_balance_quota_cost()
        _shared_lane_quota_cost.apply_anthropic_avoidance([lane[0]])
        from spendguard.advisor import META
        costs = _shared_lane_quota_cost.measured_lane_token_cost(f"{META}:eval")
        projected = (costs.get(lane[0]) or {}).get("tokens_per_call")
        if projected is not None:
            _shared_lane_quota_cost.enforce_single_call_plan_fraction(
                lane[0], projected, token_costs={lane[0]: costs[lane[0]]})
    except (SpendGateRefused, ValueError) as error:
        refusal_type = type(error) if isinstance(error, SpendGateRefused) else LaneUnavailableRefusal
        try:
            candidates = format_recorded_judge_candidates(recorded_lane_gate_judge_state(model)[3])
        except Exception as evidence_error:
            candidates = f"unavailable ({type(evidence_error).__name__})"
        refusal = refusal_type(f"Eval judge {model!r} is inadmissible: {error} Choose a ready subscription judge with "
                               f"--eval-model or configure gate.eval_model. Recorded READY candidates: {candidates}.")
        refusal.blocked_party = "eval_judge"
        refusal.judge_model = model
        refusal.remedy_config_key = "gate.eval_model"
        refusal.remedy_cli_option = "--eval-model"
        raise refusal from error


def lane_bulk_gate_plan(tasks, intent, system=None, lanes=None, tier=None, refuse_billed=False,
                        quality_bar=None, schema=None, eval_model=None, reasoning=None, metered_only=False,
                        images_for=None, vision_model=None, model_for=None, prompt_for=None,
                        template_id=None, template_version=None, pinned_model=None):
    """Describe the gate preview and its costs without executing a lane or judge."""
    LaneBulkInputError = _lane_gate_accessors.resolve_lane_bulk_input_error()
    from spendguard.manage.admission.spend_refusal_error import LaneUnavailableRefusal
    if not refuse_billed:
        raise LaneBulkInputError("lane gate preview requires --refuse-billed")
    if not tasks or not (quality_bar or "").strip():
        raise LaneBulkInputError("lane gate needs tasks and a stated quality bar")
    if images_for is not None:
        raise LaneBulkInputError("image_fan_text_judge_unsupported: a text judge cannot assess image evidence")
    if (callable(prompt_for) or callable(model_for)) and not (template_id and template_version):
        raise LaneBulkInputError("callable work requires template_id and template_version")
    if refuse_billed and metered_only:
        raise LaneBulkInputError("refuse_billed conflicts with metered_only")
    from spendguard.manage.routing import routing_accessors
    judge, _basis = resolve_lane_gate_judge(eval_model)
    estimate = routing_accessors.resolve_lane_fan_estimate(tasks, intent, system=system, lanes=lanes, tier=tier)
    if not estimate.get("viable"):
        raise LaneUnavailableRefusal(f"Lane fan estimate is not viable: {estimate.get('reason')}")
    lane_values = estimate.get("lane_plan_values", [])
    lane_cost = (sum(row["estimated_plan_value_usd"] for row in lane_values)
                 if lane_values and all(row["estimated_plan_value_usd"] is not None for row in lane_values) else None)
    signature = lane_bulk_work_signature(intent, system, lanes, tier, refuse_billed, schema, reasoning,
                                        metered_only, images_for is not None, template_id, template_version,
                                        vision_model, pinned_model, eval_model=judge,
                                        quality_bar=quality_bar if pinned_model else None)
    sample_indexes = _lane_gate_sample_indexes(tasks, signature, _lane_gate_accessors.resolve_preview_max())
    return {"signature": signature, "sampled_task_indexes": sample_indexes, "sample_size": len(sample_indexes),
            "signature_scope": "Binds intent, shared system instruction, pinned model or lane pool and routing options, "
                               "schema, reasoning, image and model settings, eval judge, pinned evaluation bar, and template identity/version; "
                               "does not bind individual task contents. Different task files in this work class "
                               "share authorization within gate.freshness_hours.",
            "lanes": estimate.get("lanes", []), "eval_model": judge,
            "billed_usd_by_refuse_billed_policy": 0.0, "estimated_lane_plan_value_usd": lane_cost,
            "estimated_lane_plan_value_by_lane": lane_values,
            "metered_most_expensive_arm_estimate_usd": (None if images_for is not None or callable(model_for)
                                               or callable(prompt_for) else estimate.get("est_metered_usd_worst")),
            "metered_estimate_unpriced_models": estimate.get("unpriced_models", []),
            "metered_most_expensive_arm_estimate_basis": (None if images_for is not None or callable(model_for)
                                                          or callable(prompt_for) else estimate.get("metered_most_expensive_arm_estimate_basis"))}


def _lane_sample_execution_failure(rows):
    """Summarize preview calls that did not produce usable text."""
    from collections import Counter
    failures = Counter((row["output"].get("reason") or "transport_failure") for row in rows
                       if row["output"].get("text") is None or row["output"].get("error")
                       or row["output"].get("billed"))
    if not failures:
        return ""
    counts = ", ".join(f"{count}/{len(rows)} {reason}" for reason, count in sorted(failures.items()))
    label = "sample did not run" if sum(failures.values()) == len(rows) else "sample excluded"
    return f"{label}: {counts}"


def lane_bulk_gate_workflow(tasks, intent, system=None, lanes=None, tier=None, refuse_billed=False,
                            quality_bar=None, schema=None, eval_model=None, reasoning=None, metered_only=False,
                            images_for=None, vision_model=None, model_for=None, prompt_for=None,
                            template_id=None, template_version=None, pinned_model=None, deadline=None):
    """Run the existing gate over a real lane preview, refusing all metered fallbacks."""
    plan = lane_bulk_gate_plan(tasks, intent, system, lanes, tier, refuse_billed, quality_bar, schema, eval_model,
                               reasoning, metered_only, images_for, vision_model, model_for, prompt_for,
                               template_id, template_version, pinned_model)
    judge, signature = plan["eval_model"], plan["signature"]
    sample_indexes = plan["sampled_task_indexes"]
    if deadline is None:
        _preflight_lane_gate_judge(judge)
    else:
        _preflight_lane_gate_judge(judge, deadline=deadline)
    from spendguard.manage.routing import routing_accessors
    from spendguard.manage.admission.spend_refusal_error import SpendGateRefused
    preview = [tasks[index] for index in sample_indexes]
    prompts = [prompt_for(task) if callable(prompt_for) else task for task in preview]
    indexed_preview = list(enumerate(preview))
    excluded_failure = ""
    with _lane_gate_accessors.resolve_gated_batch(signature, LANE_FAN_MODEL) as job:
        job.note_estimate(plan["estimated_lane_plan_value_usd"], len(tasks))
        def run_preview(_n):
            nonlocal excluded_failure
            with _lane_gate_preview_scope():
                outputs = routing_accessors.resolve_bulk_delegate(indexed_preview, intent, system=system, lanes=lanes, tier=tier,
                                                  refuse_billed=True, schema=schema, reasoning=reasoning,
                                                  images_for=images_for,
                                                  vision_model=vision_model,
                                                  model_for=(lambda item: model_for(item[1])) if callable(model_for) else model_for,
                                                  prompt_for=lambda item: prompts[item[0]],
                                                  template_id=template_id, template_version=template_version,
                                                  pinned_model=pinned_model)
                rows = [{"task": task, "prompt": prompt, "output": output} for task, prompt, output in
                        zip(preview, prompts, outputs, strict=True)]
                excluded_failure = _lane_sample_execution_failure(rows)
                return [row for row in rows if row["output"].get("text") is not None
                        and not row["output"].get("error") and not row["output"].get("billed")]
        def verify_preview(rows):
            return bool(rows) if rows else (False, excluded_failure)
        sample = job.test(len(preview), run_preview, verify_fn=verify_preview)
        if not sample:
            job.record_unjudgeable_sample(quality_bar, judge, intent, len(preview), excluded_failure)
            error = GateEvalCouldNotRun(f"Lane gate eval could not run: {excluded_failure}")
            error.intent, error.count, error.threshold = intent, len(tasks), _lane_gate_accessors.resolve_preview_max()
            error.signature, error.gate_status = signature, _lane_gate_accessors.resolve_gate_status(signature)
            raise error
        try:
            verdict = job.eval(quality_bar, sample=sample, model=judge, no_metered_fallback=True, shared_context=system,
                               intent=intent, n_sampled=len(preview), n_judged=len(sample),
                               n_excluded=len(preview) - len(sample))
        except SpendGateRefused as exc:
            cause = f"judge call error: {type(exc).__name__}: {exc}"
            if getattr(exc, "retry_after", None) is not None:
                cause += f"; retry after retry_after: {exc.retry_after}"
            verdict = {"pass": None, "rationale": cause, "failure": cause}
    status = _lane_gate_accessors.resolve_gate_status(signature)
    if not status.get("fresh") or not verdict.get("pass"):
        reason = status.get("reason") or verdict.get("rationale")
        if verdict.get("failure"):
            try:
                candidates = format_recorded_judge_candidates(recorded_lane_gate_judge_state(judge)[3])
                reason = f"{reason}; pin a judge with catalog facts and a ready lane; recorded READY candidates: {candidates}"
            except Exception as error:
                reason = f"{reason}; judge candidates unavailable: {type(error).__name__}: {error}"
        if excluded_failure:
            reason = f"{reason}; {excluded_failure}"
        refusal = GateEvalCouldNotRun if verdict.get("pass") is None else GateBlocked
        error = refusal(f"Lane gate did not pass: {reason}")
        error.intent, error.count, error.threshold = intent, len(tasks), _lane_gate_accessors.resolve_preview_max()
        error.signature, error.gate_status = signature, status
        raise error
    return {**plan, "gate_status": status, "sample_excluded": excluded_failure}
