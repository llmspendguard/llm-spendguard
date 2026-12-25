"""A call slower than the 300 s default finishes ONCE when its caller allowed for it, on every plan route.

The routes come from the lane registry. Each stand-in "takes" SLOW_CALL_S on a clock the test moves, answers only if
the wait it was given is long enough, and lets the queue reclaim expired leases while the call is still running.
Nothing here sleeps, calls a model, or opens a connection.
"""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-slow-plan-route-")

import contextlib
import datetime
import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import test_plan_route_deadline_reaches_every_lane as route_deadlines
from spendguard.generate.execution import adapters, vendor_call
from spendguard.interface import crossllm
from spendguard.manage.routing import lane_balance
from spendguard.manage.token_operations import codex_daemon, lane_queue
from spendguard.store.configuration import config
from spendguard.store.reference_data import lane_registry

SLOW_CALL_S = 372.0
STATED_TIMEOUT_S = 900.0
SLOWER_THAN_CEILING_S = 2500.0
ABOVE_CEILING_S = 5000.0
UNSTATED_DAEMON_CLOCK_S = adapters.LANE_MIN_TIMEOUT_S * 1.3      # the admission bound plus the default 30% grace
MEASURED = (600.0, "measured:model(n=5)")
HANDSHAKE_LIMIT_S = 60.0                                         # only a broken test waits this long
ANSWER = "served"


class MovableClock:
    """Real time plus an offset that only the test moves."""

    def __init__(self):
        self.offset = 0.0
        self.real_monotonic = time.monotonic
        self.moved = threading.Condition()

    def monotonic(self):
        return self.real_monotonic() + self.offset

    def utcnow(self):
        return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=self.offset)

    def move(self, seconds):
        with self.moved:
            self.offset += seconds
            self.moved.notify_all()

    @contextlib.contextmanager
    def installed(self):
        with patch.object(time, "monotonic", self.monotonic), patch.object(lane_queue, "_utcnow", self.utcnow):
            yield self


class SlowStandIn(route_deadlines.StandInWaits):
    """Each kind of wait lasts `call_s` on the movable clock, or is cut when it was given less."""

    def __init__(self, clock, call_s):
        super().__init__()
        self.clock, self.call_s = clock, call_s
        self.starts, self.reclaimed = [], []

    def run(self, kind, limit_s):
        self.starts.append(kind)
        self.clock.move(min(limit_s, self.call_s))
        self.reclaimed.append(lane_queue.reclaim_expired_leases(now=self.clock.utcnow()))
        return limit_s >= self.call_s

    def daemon(self, kind, deadlines):
        if self.run(kind, deadlines.execution_deadline - self.clock.monotonic()):
            return {"text": ANSWER, "error": None}
        return {"text": None, "error": f"{kind} deadline expired", "timed_out": True}

    def codex_daemon_turn(self, prompt, *, timeout, admission_callback, task_deadlines, **kwargs):
        assert admission_callback() is not False
        return self.daemon("codex daemon", task_deadlines)

    def kimi_daemon_turn(self, prompt, *, timeout, admit_prompt, task_deadlines, **kwargs):
        admit_prompt(lambda *args: None)
        return self.daemon("kimi daemon", task_deadlines)

    def http_open(self, opener, request, data=None, timeout=None):
        if not self.run("http", timeout):
            raise TimeoutError("stand-in read timed out")
        return route_deadlines.whole_request_http_answer(request, ANSWER)

    def child_process(self, command, *args, **kwargs):
        if command[0] != str(self.program):
            return route_deadlines.REAL_PROCESS(command, *args, **kwargs)
        stand_in = self

        class SlowChild:
            pid, returncode = None, 0

            def communicate(self, input=None, timeout=None):
                if not stand_in.run("child process", timeout):
                    raise subprocess.TimeoutExpired(command, timeout)
                # One reply holding the field each lane's program answers in.
                return json.dumps({"status": "SUCCESS", "response": ANSWER, "result": ANSWER, "role": "assistant",
                                   "content": ANSWER, "usage": {}}) + "\n", ""

            def wait(self, timeout=None):
                return 0
        return SlowChild()


def route_modes(row):
    """Each way a lane can run a call: a warm daemon and a fresh process where it has both, recorded or not."""
    module = route_deadlines.lane_program(row["exec"])
    warm_choices = (True, False) if hasattr(module, "_warm_model_eligible") else (None,)
    return [(module, warm, queued) for warm in warm_choices for queued in (True, False)]


def queue_rows(intent):
    with contextlib.closing(lane_queue._queue_readonly_preview_connection()) as connection:
        return connection.execute("SELECT state,attempts FROM lane_queue WHERE intent=?", (intent,)).fetchall()


def run_slow_call(row, module, warm, queued, timeout_s, call_s=SLOW_CALL_S):
    """(stand-in, result, seconds the clock moved, queue rows) for one call through the public adapter."""
    clock = MovableClock()
    stand_in = SlowStandIn(clock, call_s)
    intent = f"slow-{row['lane']}-{warm}-{queued}-{timeout_s}-{call_s}"
    pick_warm = (patch.object(module, "_warm_model_eligible", return_value=warm) if warm is not None
                 else contextlib.nullcontext())
    with (clock.installed(), stand_in.installed(module), route_deadlines.lane_ready_to_answer(), pick_warm,
          patch.object(vendor_call, "time_budget", return_value=MEASURED),
          patch.object(adapters, "_route_through_queue_enabled", return_value=queued)):
        try:
            result = dict(adapters.call(f"{row['provider']}:{route_deadlines.STAND_IN_MODEL}", route_deadlines.PROMPT,
                                        timeout_s=timeout_s, intent=intent, no_substitution=True,
                                        no_metered_fallback=True))
        except (adapters._admission_refusal_errors.LaneRetryableRefusal,
                adapters._admission_refusal_errors.LaneUnavailableRefusal) as refusal:
            result = {**vars(refusal), "text": None}
    return stand_in, result, clock.offset, queue_rows(intent)


def on_every_route(check):
    """Run `check` for every lane and mode; a lane whose stand-in never started is NOT EVALUATED, never a pass."""
    route_deadlines.write_advisor_settings()
    failed, not_evaluated, evaluated = [], [], 0
    for row in lane_registry.LANES:
        for module, warm, queued in route_modes(row):
            label = f"{row['lane']} warm={warm} queued={queued}"
            try:
                started = check(row, module, warm, queued)
            except AssertionError as failure:
                failed.append(f"{label}: {failure}")
            else:
                evaluated += bool(started)
                not_evaluated += [] if started else [label]
    summary = f"{len(lane_registry.LANES)} lanes, {evaluated} evaluated, failed={failed}, NOT EVALUATED={not_evaluated}"
    print(f"  {check.__name__}: {summary}")
    assert not failed and not not_evaluated, summary


def on_daemon(stand_in):
    return stand_in.starts[0].endswith("daemon")


def slow_call_ran_exactly_once(stand_in, rows, queued, state):
    assert len(stand_in.starts) == 1, f"started {stand_in.starts}"
    touched = [outcome for outcome in stand_in.reclaimed if any(outcome.get(name) for name in
                                                              ("reclaimed_to_pending", "failed_exhausted", "error"))]
    assert not touched, f"the queue took the row from a live call: {touched}"
    assert rows == ([(state, 1)] if queued else []), rows


def test_stated_timeout_lets_a_slow_call_finish_once():
    def slow_call_finishes(row, module, warm, queued):
        stand_in, result, moved, rows = run_slow_call(row, module, warm, queued, STATED_TIMEOUT_S)
        assert result.get("text") and ANSWER in result["text"] and not result.get("error"), result.get("error")
        assert moved == SLOW_CALL_S, moved
        slow_call_ran_exactly_once(stand_in, rows, queued, "done")
        assert (result["applied_deadline_s"], result["deadline_basis"]) == (STATED_TIMEOUT_S, "caller_timeout"), result
        if on_daemon(stand_in):          # a daemon call may use its grace; the queue row must outlast that too
            late, result, _, rows = run_slow_call(row, module, warm, queued, STATED_TIMEOUT_S, STATED_TIMEOUT_S * 1.1)
            assert result.get("text") == ANSWER, result
            slow_call_ran_exactly_once(late, rows, queued, "done")
        return stand_in.starts
    on_every_route(slow_call_finishes)


def test_timeout_above_the_ceiling_is_cut_there_and_says_so():
    ceiling = config.BULK_LANE_DEADLINE_CEILING_S

    def ceiling_cuts_and_is_named(row, module, warm, queued):
        stand_in, result, moved, rows = run_slow_call(row, module, warm, queued, ABOVE_CEILING_S, SLOWER_THAN_CEILING_S)
        assert not result.get("text"), result
        # A warm daemon is given the ceiling plus its declared grace; every other wait ends at the ceiling.
        assert ceiling - route_deadlines.START_UP_ALLOWANCE_S < moved <= ceiling * (1.3 if on_daemon(stand_in) else 1), moved
        slow_call_ran_exactly_once(stand_in, rows, queued, "failed")
        told = [result[name] for name in ("requested_deadline_s", "applied_deadline_s", "deadline_basis",
                                          "deadline_ceiling_s")]
        assert told == [ABOVE_CEILING_S, ceiling, "lane_ceiling_clamped", ceiling], told
        return stand_in.starts
    on_every_route(ceiling_cuts_and_is_named)


def test_unstated_timeout_is_cut_as_before():
    """These numbers are what a caller with no timeout got before a stated one was honoured past the default."""
    default = route_deadlines.OLD_ROUTE_CAP_S

    def default_still_cuts(row, module, warm, queued):
        stand_in, result, moved, rows = run_slow_call(row, module, warm, queued, None)
        assert not result.get("text"), result
        limit = UNSTATED_DAEMON_CLOCK_S if on_daemon(stand_in) else default
        assert limit - route_deadlines.START_UP_ALLOWANCE_S < moved <= limit, (moved, limit)
        assert len(stand_in.starts) == 1, stand_in.starts
        assert (result["applied_deadline_s"], result["deadline_basis"]) == (default, "lane_cap_clamped"), result
        return stand_in.starts
    on_every_route(default_still_cuts)


def test_fans_without_a_deadline_are_cut_as_before():
    """`ask` and bulk_delegate size the call themselves when their caller states no deadline."""
    route_deadlines.write_advisor_settings()
    row, _ = route_deadlines.answering_and_timing_out_routes()
    vendor = f"{row['provider']}:{route_deadlines.STAND_IN_MODEL}"
    fans = {
        "ask": lambda: crossllm.ask(route_deadlines.PROMPT, vendors=[vendor], refuse_billed=True, preflight=False),
        "bulk_delegate": lambda: lane_balance.bulk_delegate(
            [route_deadlines.PROMPT], "slow-unstated-fan", lanes=[row["lane"]], refuse_billed=True, on_miss="error",
            model_for=lambda _task: vendor)}
    for name, fan in fans.items():
        with (route_deadlines.StandInWaits().installed(route_deadlines.lane_program(row["exec"])) as waits,
              route_deadlines.lane_ready_to_answer(),
              patch.object(vendor_call.random, "uniform", return_value=0.0),
              patch.object(lane_balance, "_bulk_sized_lane_deadline", return_value=MEASURED[0]),
              patch.object(vendor_call, "time_budget", return_value=MEASURED)):
            outcome = fan()
        assert waits.seen, f"{name}: NOT EVALUATED, the lane never started: {outcome}"
        route_deadlines.assert_waits_match(waits, route_deadlines.OLD_ROUTE_CAP_S)


class ClockDrivenEvent:
    """threading.Event whose timed wait follows the movable clock, so a heartbeat beats when the test moves time."""
    clock = None
    waiting = {}

    def __init__(self):
        self.stopped = False

    def set(self):
        with self.clock.moved:
            self.stopped = True
            self.clock.moved.notify_all()

    def wait(self, timeout):
        moved = self.clock.moved
        with moved:
            due = self.clock.offset + timeout
            self.waiting[self] = due
            moved.notify_all()
            moved.wait_for(lambda: self.stopped or self.clock.offset >= due, HANDSHAKE_LIMIT_S)
            del self.waiting[self]
            return self.stopped


def test_drained_rows_stay_owned_while_a_slow_group_runs():
    """A leased batch runs its groups one after another; no row may return to the queue while its drainer lives."""
    clock, ran = MovableClock(), []
    ClockDrivenEvent.clock, ClockDrivenEvent.waiting = clock, {}
    heartbeats = SimpleNamespace(Event=ClockDrivenEvent, Thread=threading.Thread)

    def let_time_pass(seconds):
        """Move time only as far as the next heartbeat, and wait for that heartbeat to finish before moving on."""
        target = clock.offset + seconds
        while clock.offset < target:
            step = target - clock.offset
            if hasattr(lane_queue, "keep_queue_claims_owned"):
                with clock.moved:
                    assert clock.moved.wait_for(lambda: ClockDrivenEvent.waiting, HANDSHAKE_LIMIT_S), "no heartbeat"
                    step = min(step, min(ClockDrivenEvent.waiting.values()) - clock.offset)
                    assert step > 0, "a heartbeat is due but did not run"
            clock.move(step)
            if hasattr(lane_queue, "keep_queue_claims_owned"):
                with clock.moved:
                    assert clock.moved.wait_for(lambda: any(due > clock.offset for due in
                                                            ClockDrivenEvent.waiting.values()), HANDSHAKE_LIMIT_S)
            lane_queue.reclaim_expired_leases(now=clock.utcnow())

    def slow_group(tasks, intent, *, admission_callback, **kwargs):
        ran.extend(tasks)
        for index in range(len(tasks)):
            assert admission_callback(index), "the row was no longer owned when its call was about to start"
        let_time_pass(SLOW_CALL_S)
        return [{"text": ANSWER, "lane": lane_registry.all_lanes()[0]} for _ in tasks]

    with lane_queue._queue_op() as connection:       # rows of earlier cases are not this drainer's work
        connection.execute("DELETE FROM lane_queue")
        connection.commit()
    planner_off = {"queue_planner_tick": 0, "queue_planner_poll": 0}
    with (patch.object(lane_queue, "threading", heartbeats, create=True),
          patch.object(lane_queue, "_utcnow", clock.utcnow),
          patch.object(lane_queue.routing_accessors, "resolve_bulk_delegate", side_effect=slow_group),
          patch.object(lane_queue, "_qcfg", side_effect=lambda name, default: planner_off.get(name, default)),
          patch.object(lane_queue, "_require_queue_gate", return_value=None)):
        for system in ("first group", "second group", "third group"):
            assert lane_queue.enqueue("slow-drain", f"task of the {system}", system=system, gate_sig="stand-in")
        drained = lane_queue.drain(batch=3, idle_rounds=1, idle_sleep=0, max_iters=6, load_ceiling=float("inf"))
    assert sorted(ran) == sorted(set(ran)) and len(ran) == 3, f"tasks started: {ran}"
    assert drained["done"] == 3 and not drained.get("lost_lease"), drained
    assert queue_rows("slow-drain") == [("done", 1)] * 3, queue_rows("slow-drain")


def silent_codex_turn(**options):
    """(result, retired workers) of a pool turn that shows no progress for as long as a slow call takes."""
    checked = threading.Event()

    def seconds_silent():
        if finished.is_set():
            return 0.0
        checks.append(True)
        if len(checks) > 1:              # the pool looked, and let the turn go on
            checked.set()
        return SLOW_CALL_S

    def silent_turn(**_options):
        checked.wait(HANDSHAKE_LIMIT_S)
        finished.set()
        return {"text": ANSWER, "thread": "stand-in", "error": None}

    checks, finished, retired = [], threading.Event(), []
    worker = SimpleNamespace(run_warm=silent_turn, seconds_since_last_activity=seconds_silent, _keep_warm=False,
                             _environment_overrides={})
    settings = {"max_waiters": 0, "request_read_timeout_s": 1.0, "recycle_on_timeout": True, "lease_idle_s": 0.01,
                "lease_max_s": config.BULK_LANE_DEADLINE_CEILING_S}
    pool_settings = {"size": 1, "isolate_homes": False, "health_interval_s": 1.0, "respawn_backoff_s": 1.0}
    with (patch.object(config, "codex_daemon_pool_settings", return_value=pool_settings),
          patch.object(config, "codex_daemon_admission_settings", return_value=settings)):
        pool = codex_daemon._CodexDaemonPool(lambda: worker, size=1)
        with patch.object(pool, "_pool_start_recovery", side_effect=lambda one, retire=False: retired.append(one)):
            result = pool.pool_run_warm("silent turn", **options)
        checked.set()
    return result, retired


def test_silent_codex_turn_lasts_as_long_as_its_caller_allowed():
    result, retired = silent_codex_turn(timeout=STATED_TIMEOUT_S, sandbox="read-only")
    assert result.get("text") == ANSWER and not retired, result
    # No stated timeout, a short one, or a turn that writes files: silence still ends the turn, as before.
    for options in ({}, {"timeout": route_deadlines.OLD_ROUTE_CAP_S},
                    {"timeout": STATED_TIMEOUT_S, "sandbox": "workspace-write"}):
        result, retired = silent_codex_turn(**options)
        assert result["error"] == "codex lease no-progress deadline expired" and retired, (options, result)


def main():
    failures = []
    for case in (test_stated_timeout_lets_a_slow_call_finish_once,
                 test_timeout_above_the_ceiling_is_cut_there_and_says_so,
                 test_unstated_timeout_is_cut_as_before,
                 test_fans_without_a_deadline_are_cut_as_before,
                 test_drained_rows_stay_owned_while_a_slow_group_runs,
                 test_silent_codex_turn_lasts_as_long_as_its_caller_allowed):
        try:
            case()
            print(f"[OK] {case.__name__}")
        except Exception as failure:
            failures.append(case.__name__)
            print(f"[FAIL] {case.__name__}: {type(failure).__name__}: {str(failure)[:1500]}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
