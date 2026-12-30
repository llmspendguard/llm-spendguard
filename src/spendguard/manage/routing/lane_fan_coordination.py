"""Coordinate hedged lane attempts and deadline settlement for bulk fans."""

from dataclasses import dataclass, field


def _fan_runtime_dependencies():
    """Supply the coordinator's clock and futures implementation.

    The futures namespace is concurrent.futures with ThreadPoolExecutor rebound
    to the package's ONE pool factory, so every fan/hedge pool is exit-bounded:
    workers are daemon and the interpreter never joins them at shutdown."""
    import concurrent.futures
    import time
    from types import SimpleNamespace
    from spendguard.store.configuration import new_package_exit_bounded_executor

    return time, SimpleNamespace(
        **{**vars(concurrent.futures),
           "ThreadPoolExecutor": new_package_exit_bounded_executor})


HEDGE_AMBIGUOUS_ADMISSION = "broker_connection_lost_after_admission"


def run_hedged_lane_attempt(i, task, lane, use_name, *, arms, hedge_ms, intent, refuse_billed,
                            attempt_on_lane, lane_deadline, execution,
                            dispatch, reference_data, futures, clock, admission_bound=0, admitted_at=None,
                            task_deadlines):
    import contextvars
    import threading
    from spendguard.analyze.measurement import record_decision

    ordered = [(lane, use_name)] + [arm for arm in arms if arm != (lane, use_name)]
    pool = futures.ThreadPoolExecutor(max_workers=len(ordered))
    window = max(0.0, float(hedge_ms) / 1000.0)
    started = clock.monotonic()
    pending = {}
    fallback = None
    admitted_fallback = None
    next_arm = 0
    launched = 0
    next_launch = started
    try:
        while pending or next_arm < len(ordered):
            now = clock.monotonic()
            if next_arm < len(ordered) and (not pending or now >= next_launch):
                ln, model = ordered[next_arm]
                if next_arm and (execution.resolve__lane_cooling(ln) or dispatch.lane_free(ln) <= 0):
                    next_arm += 1
                    continue
                if next_arm:
                    record_decision(intent=intent, requested_model=f"{lane}:{use_name}",
                                    chosen_model=f"{ln}:{model}", counterfactual_usd=None,
                                    actual_usd=None, saved_usd=0, basis="hedge", why="free lane hedge")
                leg_admission = threading.Event()
                future = pool.submit(contextvars.copy_context().run, attempt_on_lane,
                                     i, task, ln, model, True if next_arm else refuse_billed,
                                     _leg_admission=leg_admission)
                pending[future] = (ln, leg_admission)
                launched += 1
                next_arm += 1
                next_launch = clock.monotonic() + window
            if not pending:
                continue
            now = clock.monotonic()
            ceiling = task_deadlines.execution_deadline or task_deadlines.admission_deadline
            wait_until = min(ceiling, next_launch) if next_arm < len(ordered) else ceiling
            done, _ = futures.wait(pending, timeout=max(0.0, wait_until - now),
                               return_when=futures.FIRST_COMPLETED)
            for future in done:
                completed_lane, leg_admission = pending.pop(future)
                result = future.result()
                if (result[1] or {}).get("reason") == HEDGE_AMBIGUOUS_ADMISSION:
                    return result
                if (result[1] or {}).get("text"):
                    if launched > 1:
                        row = dict(result[1])
                        row["hedged"] = True
                        row["hedge_peer"] = lane if completed_lane != lane else ordered[1][0]
                        return result[0], row
                    return result
                # Only an admitted leg's outcome can settle an admitted task.
                if leg_admission.is_set():
                    admitted_fallback = admitted_fallback or result
                fallback = fallback or result
            ceiling = task_deadlines.execution_deadline or task_deadlines.admission_deadline
            if clock.monotonic() >= ceiling:
                break
        if admitted_fallback is not None:
            return admitted_fallback
        if fallback is not None and (admitted_at is None or admitted_at(i) is None):
            return fallback
        return i, {"text": None, "lane": lane, "use_name": use_name,
                   "model": f"{reference_data.resolve_lane_provider(lane)}:{use_name}",
                   "billed": False, "reason": "hedge_coordinator_timeout",
                   "error": "hedge coordinator exceeded derived %.3fs ceiling" % (ceiling - started)}
    finally:
        pool.shutdown(wait=False)


def settle_expired_fan_futures(future_indices, ceiling_s, settle_future, results, checkpoint, callback):
    # Preserve a result that crossed the deadline concurrently; only genuinely unfinished tasks become
    # coordinator-timeout rows. Every row is checkpointed exactly like an ordinary runner result.
    for fut, i in future_indices.items():
        if results[i] is not None:
            continue
        if fut.done():
            settle_future(fut)
            continue
        fut.cancel()  # Only an unstarted task can be cancelled; running calls still settle independently.
        res = {"text": None, "lane": None, "use_name": None, "model": None, "billed": False,
               "reason": "fan_coordinator_timeout",
               "error": "fan coordinator exceeded derived %.3fs ceiling" % ceiling_s}
        results[i] = res
        checkpoint(i, res)
        if callback is not None:
            callback(i, res)



def fan_hedging_enabled(hedge_ms, arms):
    """Whether the configured delay and lane count allow hedging."""
    return hedge_ms > 0 and len(arms) > 1


def fan_lane_capacities(arms, dispatch):
    """Read each selected lane's explicit or observed dispatch capacity."""
    return {lane: dispatch._lane_window_current(f"lane:{lane}", dispatch._configured_lane_capacity(lane))
            for lane, _ in arms}


_FAN_ADMISSION_REFUSED = object()
TASK_DEADLINE_GRACE_DEFAULT = 0.3
TASK_DEADLINE_GRACE_MIN = 0.2
TASK_DEADLINE_GRACE_MAX = 0.5


def configured_task_deadline_grace():
    import math
    import os
    from spendguard.store.configuration import reclaim_config_value

    value = float(os.environ.get("SPENDGUARD_TASK_DEADLINE_GRACE", reclaim_config_value(
        "advisor", "task_deadline_grace", TASK_DEADLINE_GRACE_DEFAULT)))
    if not math.isfinite(value) or not TASK_DEADLINE_GRACE_MIN <= value <= TASK_DEADLINE_GRACE_MAX:
        raise ValueError("task deadline grace must be between 0.2 and 0.5")
    return value


@dataclass(frozen=True)
class TaskDeadlines:
    """Read-only task clock; admission publishes execution state exactly once."""

    admission_deadline: float
    _execution_state: tuple | None = field(default=None, repr=False, compare=False)
    grace: float = field(default_factory=configured_task_deadline_grace)

    def publish_admission(self, admitted_at, estimate):
        self.publish_remote_admission(admitted_at, admitted_at + self.graced_budget(estimate), estimate, self.grace)

    def graced_budget(self, estimate):
        return estimate * (1 + self.grace)

    def timing_outcome(self, completed_at):
        if self._execution_state is None:
            return {}
        estimate = self._execution_state[2]
        elapsed = max(0.0, completed_at - self.task_admitted_at)
        timing = ("within_estimate" if elapsed <= estimate else
                  "within_grace" if completed_at <= self.execution_deadline else "past_grace")
        return {"estimate_s": estimate, "elapsed_s": elapsed, "deadline_timing": timing}

    def publish_remote_admission(self, admitted_at, execution_deadline, estimate=None, grace=None):
        """Publish the owner clock state on a broker-side replica once."""
        import math

        effective_grace = self.grace if grace is None else grace
        if not math.isfinite(effective_grace) or not TASK_DEADLINE_GRACE_MIN <= effective_grace <= TASK_DEADLINE_GRACE_MAX:
            raise ValueError("invalid remote task deadline grace")
        if estimate is None:
            estimate = (execution_deadline - admitted_at) / (1 + effective_grace)
        state = (admitted_at, execution_deadline, estimate)
        if self._execution_state is not None:
            if self._execution_state != state or self.grace != effective_grace:
                raise ValueError("task admission state already published")
            return
        object.__setattr__(self, "grace", effective_grace)
        object.__setattr__(self, "_execution_state", state)

    @property
    def task_admitted_at(self):
        return None if self._execution_state is None else self._execution_state[0]

    @property
    def execution_deadline(self):
        return None if self._execution_state is None else self._execution_state[1]


class FanAdmissionClock:
    """Track each task's admission and execution deadlines separately."""

    def __init__(self, indices, *, admission_bound, execution_bound, monotonic, admission_deadline=None,
                 admission_callback=None, start_on_worker=False):
        import threading

        self.monotonic = monotonic
        self.started = None if start_on_worker else monotonic()
        self.admission_bound = admission_bound
        self.execution_bound = execution_bound
        self.admitted = dict.fromkeys(indices)
        self.admission_deadline = (self.started + admission_bound if admission_deadline is None and not start_on_worker
                                   else admission_deadline)
        self._task_clocks = {index: TaskDeadlines(self.admission_deadline) for index in self.admitted}
        self.event = threading.Event()
        self.lock = threading.Lock()
        self._admission_in_progress = set()
        self.admission_callback = admission_callback

    def begin_worker_admission(self):
        """Start the admission budget when a submitted task obtains a worker."""
        with self.lock:
            if self.started is not None:
                return
            self.started = self.monotonic()
            self.admission_deadline = self.started + self.admission_bound
            self._task_clocks = {index: TaskDeadlines(self.admission_deadline) for index in self.admitted}
        self.event.set()

    def record_fan_admission(self, index, execution_bound=None):
        with self.lock:
            state = self.admitted[index]
            if state is not None or index in self._admission_in_progress:
                return False
            if self.monotonic() >= self.admission_deadline:
                self.admitted[index] = _FAN_ADMISSION_REFUSED
                self.event.set()
                return False
            self._admission_in_progress.add(index)
        try:
            durable = self.admission_callback is None or self.admission_callback(index)
        except BaseException:
            with self.lock:
                self._admission_in_progress.remove(index)
            raise
        with self.lock:
            self._admission_in_progress.remove(index)
            now = self.monotonic()
            if not durable or self.admitted[index] is not None or now >= self.admission_deadline:
                self.admitted[index] = _FAN_ADMISSION_REFUSED
                self.event.set()
                return False
            # The frozen object has one internal publication, guarded by this CAS lock.
            self._task_clocks[index].publish_admission(now, self.execution_bound if execution_bound is None else execution_bound)
            self.admitted[index] = now
        self.event.set()
        return True

    def admitted_at(self, index):
        with self.lock:
            state = self.admitted[index]
            return None if state is _FAN_ADMISSION_REFUSED else state

    def task_deadlines(self, index):
        return self._task_clocks[index]

    def deadline(self, index):
        with self.lock:
            if self.started is None:
                return float("inf")
            state = self.admitted[index]
            task_clock = self._task_clocks[index]
            return (task_clock.admission_deadline if state is None or state is _FAN_ADMISSION_REFUSED
                    else task_clock.execution_deadline)

    def admission_remaining(self):
        return max(0.0, self.admission_deadline - self.monotonic())

    def expired(self, index):
        with self.lock:
            if self.started is None:
                return None
            state = self.admitted[index]
            if state is _FAN_ADMISSION_REFUSED:
                return "dispatch_saturated"
            task_clock = self._task_clocks[index]
            deadline = (task_clock.admission_deadline if state is None else task_clock.execution_deadline)
            if self.monotonic() < deadline:
                return None
            if state is None:
                self.admitted[index] = _FAN_ADMISSION_REFUSED
                return "dispatch_saturated"
            return "fan_coordinator_timeout"
