"""A caller's deadline reaches the process that waits, on EVERY plan route, up to one declared ceiling.

The routes come from the lane registry, never from a list here. The stand-ins sit at the bottom of each kind of
wait (child process, HTTP open, warm daemon), so a lane added later is measured through whichever one it uses. A lane
that reaches none of them is reported as NOT EVALUATED and fails the run: it is not a pass.
No model, network, vendor program or sleep is involved.
"""
from _pytest_fixture_bridge import align_test_startup_home
TEST_HOME = align_test_startup_home(prefix="sg-plan-route-deadline-")
import os
os.environ["SPENDGUARD_LANE_QUEUE_DEADLINE_S"] = "0"     # a failed lane is not held for recovery: nothing here sleeps

import contextlib
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.request
from unittest.mock import patch

from spendguard.generate.execution import adapters, vendor_call
from spendguard.interface import crossllm
from spendguard.manage.token_operations import kimi_daemon, process_group_reaper, token_operations_accessors
from spendguard.platform.lanes import _import_executor_module
from spendguard.store.configuration import config
from spendguard.store.reference_data import lane_registry

OLD_ROUTE_CAP_S = 300.0          # the default of every executor: what cuts a call that states no timeout
LONGER_THAN_DEFAULT_S = 900.0
DECLARED_CEILING_S = 700.0       # one lane's own ceiling, set through the settings file
ABOVE_ANY_CEILING_S = 5000.0
SIZED_FROM_MEASUREMENT_S = 600.0
START_UP_ALLOWANCE_S = 200.0     # time the call may spend before the wait starts; generous for a loaded machine
STAND_IN_MODEL = "stand-in-model"
PROMPT = "deadline stand-in"
REAL_PROCESS = subprocess.Popen


def lane_program(name):
    """The executor module a lane declares, loaded the way the product loads it."""
    return _import_executor_module({"exec": "generate.execution." + name})


def whole_request_http_answer(request, text):
    """An HTTP plan's reply whose usage says it read the whole request (one token per byte, never too few)."""
    return io.BytesIO(json.dumps({"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                                  "usage": {"input_tokens": len(request.data), "output_tokens": 1}}).encode())


class StandInWaits:
    """Record what each kind of wait was given: (kind, seconds the wait will last)."""

    def __init__(self):
        self.seen = []
        self.graced = []
        self.program = pathlib.Path(tempfile.mkdtemp(prefix="sg-stand-in-bin-")) / "stand-in"
        self.program.write_text("")

    def _record_daemon(self, kind, timeout, deadlines):
        outcome = deadlines.timing_outcome(time.monotonic())
        assert outcome, "the call was not admitted before the daemon wait"
        self.seen += [(kind, timeout), (kind + " clock", outcome["estimate_s"])]
        self.graced.append(deadlines.execution_deadline - deadlines.task_admitted_at)
        return {"text": "served", "error": None}

    def codex_daemon_turn(self, prompt, *, timeout, admission_callback, task_deadlines, **kwargs):
        assert admission_callback() is not False
        return self._record_daemon("codex daemon", timeout, task_deadlines)

    def kimi_daemon_turn(self, prompt, *, timeout, admit_prompt, task_deadlines, **kwargs):
        admit_prompt(lambda *args: None)
        return self._record_daemon("kimi daemon", timeout, task_deadlines)

    def http_open(self, opener, request, data=None, timeout=None):
        self.seen.append(("http", timeout))
        return whole_request_http_answer(request, "served")

    def child_process(self, command, *args, **kwargs):
        if command[0] != str(self.program):          # background upkeep starting its own helper, not a lane
            return REAL_PROCESS(command, *args, **kwargs)
        recorder = self

        class StandInChild:
            pid, returncode = None, 0

            def communicate(self, input=None, timeout=None):
                recorder.seen.append(("child process", timeout))
                raise subprocess.TimeoutExpired(command, timeout)

            def wait(self, timeout=None):
                return 0
        return StandInChild()

    @contextlib.contextmanager
    def installed(self, module):
        with contextlib.ExitStack() as stack:
            for name, value in (("_bin", str(self.program)), ("_key", "stand-in-key"),
                                ("_grok_model_alias", STAND_IN_MODEL)):
                if hasattr(module, name):
                    stack.enter_context(patch.object(module, name, return_value=value))
            for target, name, value in (
                    (process_group_reaper.subprocess, "Popen", self.child_process),
                    (config, "lane_exec_env", lambda program, keep=(): config.lane_plan_env(keep=keep)),
                    (process_group_reaper, "record_owned_lane_group", lambda *a, **k: None),
                    (process_group_reaper, "reap_process_group_bounded", lambda *a, **k: True),
                    (token_operations_accessors, "resolve_run_warm", self.codex_daemon_turn),
                    (kimi_daemon, "run_warm", self.kimi_daemon_turn),
                    (urllib.request.OpenerDirector, "open",
                     lambda opener, request, data=None, timeout=None: self.http_open(opener, request, data, timeout))):
                stack.enter_context(patch.object(target, name, value))
            yield self


def write_advisor_settings(**settings):
    path = pathlib.Path(config.CONFIG_JSON)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"advisor": {"executor": "pool", **settings},
                                "routing": {"avoid_claude_lane": False}}))
    config.cfg_invalidate()


@contextlib.contextmanager
def lane_ready_to_answer():
    """The lane's health records are out of scope here; only the deadline is under test."""
    with (patch.object(adapters, "_lane_too_big", return_value=False),
          patch.object(adapters, "_lane_cooling", return_value=False),
          patch.object(adapters, "_lane_model_cooling", return_value=False)):
        yield


def call_route(row, timeout_s, sized=None):
    """Call one lane through the public adapter. Returns (stand-ins, the deadline fields the caller was told).

    A lane that picks between a warm daemon and a fresh process is called both ways; both must tell the same."""
    module = lane_program(row["exec"])
    if not hasattr(module, "_warm_model_eligible"):
        return call_route_once(row, module, timeout_s, sized)
    both = []
    for warm in (True, False):
        with patch.object(module, "_warm_model_eligible", return_value=warm):
            both.append(call_route_once(row, module, timeout_s, sized))
    (warm_waits, warm_told), (cold_waits, cold_told) = both
    assert {kind for kind, _ in warm_waits.seen}.isdisjoint(kind for kind, _ in cold_waits.seen), both
    assert warm_told == cold_told, both
    warm_waits.seen += cold_waits.seen
    return warm_waits, warm_told


def call_route_once(row, module, timeout_s, sized):
    waits = StandInWaits()
    sizing = (patch.object(vendor_call, "time_budget", return_value=sized) if sized else contextlib.nullcontext())
    with waits.installed(module), lane_ready_to_answer(), sizing:
        try:
            told = adapters.call(f"{row['provider']}:{STAND_IN_MODEL}", PROMPT, timeout_s=timeout_s,
                                 intent="plan-route-deadline", no_substitution=True, no_metered_fallback=True)
        except (adapters._admission_refusal_errors.LaneRetryableRefusal,
                adapters._admission_refusal_errors.LaneUnavailableRefusal) as refusal:
            told = vars(refusal)
    return waits, {name: told.get(name) for name in
                   ("requested_deadline_s", "applied_deadline_s", "deadline_basis", "deadline_ceiling_s")}


def every_registered_route(check):
    """Run `check` for each registered lane, reporting failures and unevaluated lanes apart from passes."""
    failed, not_evaluated = [], []
    for row in lane_registry.LANES:
        try:
            waits = check(row)
            if not waits.seen:
                not_evaluated.append(row["lane"])
        except AssertionError as failure:
            failed.append(f"{row['lane']}: {failure}")
    summary = f"{len(lane_registry.LANES)} lanes, failed={failed}, NOT EVALUATED={not_evaluated}"
    print(f"  {check.__name__}: {summary}")
    assert not failed and not not_evaluated, summary


def assert_waits_match(waits, expected):
    for kind, seconds in waits.seen:
        assert expected - START_UP_ALLOWANCE_S < seconds <= expected, f"{kind} waits {seconds}s, expected {expected}s"
    for seconds in waits.graced:
        assert seconds >= expected, f"the daemon clock stops at {seconds}s, before {expected}s"


def test_longer_caller_deadline_reaches_every_wait():
    write_advisor_settings()

    def longer_deadline_is_honoured(row):
        waits, told = call_route(row, LONGER_THAN_DEFAULT_S)
        assert_waits_match(waits, LONGER_THAN_DEFAULT_S)
        assert told == {"requested_deadline_s": LONGER_THAN_DEFAULT_S, "applied_deadline_s": LONGER_THAN_DEFAULT_S,
                        "deadline_basis": "caller_timeout", "deadline_ceiling_s": None}, told
        return waits
    every_registered_route(longer_deadline_is_honoured)


def check_ceiling_on_every_route(ceiling):
    def ceiling_is_applied_and_named(row):
        waits, told = call_route(row, ABOVE_ANY_CEILING_S)
        assert_waits_match(waits, ceiling)
        assert told == {"requested_deadline_s": ABOVE_ANY_CEILING_S, "applied_deadline_s": ceiling,
                        "deadline_basis": "lane_ceiling_clamped", "deadline_ceiling_s": ceiling}, told
        return waits
    every_registered_route(ceiling_is_applied_and_named)


def test_default_ceiling_limits_every_route():
    write_advisor_settings()
    check_ceiling_on_every_route(config.BULK_LANE_DEADLINE_CEILING_S)


def test_each_route_ceiling_is_settable():
    write_advisor_settings(lane_deadline_ceilings_s=dict.fromkeys(lane_registry.all_lanes(), DECLARED_CEILING_S))
    check_ceiling_on_every_route(DECLARED_CEILING_S)


def test_no_timeout_is_cut_at_the_executor_default():
    """A call that states no timeout behaves as it did before a stated one was honoured past the default."""
    write_advisor_settings()

    def default_limits_the_sized_deadline(row):
        waits, told = call_route(row, None, sized=(SIZED_FROM_MEASUREMENT_S, "measured:model(n=5)"))
        waits.graced = [seconds for seconds in waits.graced if seconds > OLD_ROUTE_CAP_S]
        assert not waits.graced, f"a daemon clock lasts {waits.graced}s with no stated timeout"
        assert_waits_match(waits, OLD_ROUTE_CAP_S)
        assert told["applied_deadline_s"] == OLD_ROUTE_CAP_S and told["requested_deadline_s"] is None, told
        assert told["deadline_basis"] == "lane_cap_clamped", told
        return waits
    every_registered_route(default_limits_the_sized_deadline)


def test_no_timeout_and_no_measurement_keeps_the_lane_floor():
    write_advisor_settings()

    def lane_floor_is_unchanged(row):
        module = lane_program(row["exec"])
        floor = float(getattr(module, "MIN_TIMEOUT_S", adapters.LANE_MIN_TIMEOUT_S))
        waits, told = call_route(row, None, sized=(None, "unknown"))
        assert_waits_match(waits, floor)
        assert told["applied_deadline_s"] == floor and told["deadline_basis"] == "lane_floor", told
        return waits
    every_registered_route(lane_floor_is_unchanged)


def test_executor_defaults_are_read_from_the_declared_setting():
    """A fresh process, because an executor reads its default when it loads."""
    declared = {lane: OLD_ROUTE_CAP_S + position for position, lane in enumerate(lane_registry.all_lanes(), start=1)}
    write_advisor_settings(lane_default_timeouts_s=declared)
    report = ("import inspect, json; from spendguard.platform.lanes import _import_executor_module\n"
              "from spendguard.store.reference_data import lane_registry\n"
              "print(json.dumps([[r['lane'], name, inspect.signature(_import_executor_module({'exec': 'generate.execution.' + name}).run_prompt)"
              ".parameters['timeout'].default] for r in lane_registry.LANES "
              "for name in {r['exec'], r.get('agentic_exec') or r['exec']}]))")
    child = subprocess.run([sys.executable, "-c", report], capture_output=True, text=True, env=dict(os.environ))
    assert child.returncode == 0, child.stderr
    rows = json.loads(child.stdout.splitlines()[-1])
    assert {lane for lane, _, _ in rows} == set(declared)
    assert [row for row in rows if row[2] != declared[row[0]]] == [], rows


def test_agentic_executors_pass_the_caller_deadline_to_the_wait():
    """Lanes whose repository work runs in a separate program (declared agentic_exec)."""
    write_advisor_settings()
    separate = [row for row in lane_registry.LANES if row.get("agentic_exec")]
    assert separate, "the registry no longer declares a separate agentic executor; remove this case"
    for row in separate:
        module = lane_program(row["agentic_exec"])
        waits = StandInWaits()
        with waits.installed(module):
            module.run_prompt(PROMPT, timeout=LONGER_THAN_DEFAULT_S, agentic=True, cwd=TEST_HOME)
        assert waits.seen == [("child process", LONGER_THAN_DEFAULT_S)], (row["lane"], waits.seen)


def answering_and_timing_out_routes():
    """The lane whose stand-in answers successfully over HTTP, and one whose child process times out."""
    kinds = {}
    for row in lane_registry.LANES:
        waits, _ = call_route(row, LONGER_THAN_DEFAULT_S)
        kinds.setdefault(waits.seen[0][0], row)
    return kinds["http"], kinds["child process"]


def ask_through_command_json(vendor):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        crossllm.cmd([PROMPT, "--vendors", vendor, "--deadline", str(ABOVE_ANY_CEILING_S), "--refuse-billed", "--json"])
    text = output.getvalue()
    return json.loads(text[text.index("{\n"):])["results"][0]


def surfaces_for(row):
    """One result row for the same over-the-ceiling call, from each surface that offers it."""
    from spendguard.interface.capability_registry import CAPABILITIES
    from spendguard.interface.capability_surface_generation import capture_capability_tool_call

    ask_variant = next(variant for capability in CAPABILITIES if capability.semantic_id == "ask"
                       for variant in capability.variants if variant.result_serializer == "ask_result_as_dict")
    vendor = f"{row['provider']}:{STAND_IN_MODEL}"
    arguments = {"vendors": [vendor], "deadline_s": ABOVE_ANY_CEILING_S, "refuse_billed": True}
    return {
        "vendor_call": lambda: vendor_call.call(row["provider"], STAND_IN_MODEL, PROMPT, no_metered_fallback=True,
                                                deadline_s=ABOVE_ANY_CEILING_S, attempts=1).as_row(),
        "ask": lambda: crossllm.ask(PROMPT, **arguments).as_dict()["results"][0],
        "ask, first answer": lambda: crossllm.ask(PROMPT, mode="first", **arguments).as_dict()["results"][0],
        "ask --json": lambda: ask_through_command_json(vendor),
        "MCP tool": lambda: tool_result(capture_capability_tool_call(ask_variant, {"prompt": PROMPT, **arguments})),
    }


def check_surfaces_agree(row, answers):
    ceiling = config.BULK_LANE_DEADLINE_CEILING_S
    clamped = {"requested_deadline_s": ABOVE_ANY_CEILING_S, "applied_deadline_s": ceiling,
               "deadline_basis": "lane_ceiling_clamped", "deadline_ceiling_s": ceiling}
    module = lane_program(row["exec"])
    with (StandInWaits().installed(module), lane_ready_to_answer(),
          patch.object(vendor_call.random, "uniform", return_value=0.0),      # retry at once, without sleeping
          patch.object(crossllm, "_preflight_partition", side_effect=lambda vendors: (vendors, [])),
          patch.object(crossllm, "_estimate_metered", return_value=(0.0, [], []))):
        assert call_route(row, ABOVE_ANY_CEILING_S)[1] == clamped
        for surface, ask_surface in surfaces_for(row).items():
            result_row = ask_surface()
            assert (result_row["kind"] == "ok") is answers, (surface, result_row)
            assert {name: result_row[name] for name in clamped} == clamped, (surface, row["lane"], result_row)


def test_every_surface_tells_the_caller_the_same_deadline():
    write_advisor_settings()
    answering, timing_out = answering_and_timing_out_routes()
    check_surfaces_agree(answering, True)
    check_surfaces_agree(timing_out, False)


def tool_result(payload):
    return (payload["result"] if "result" in payload else payload)["results"][0]


def test_ask_deadline_is_stated_or_named_as_a_default():
    """Measurement may lengthen a stated deadline, never shorten it; an unstated one is not called the caller's."""
    write_advisor_settings()
    row, _ = answering_and_timing_out_routes()
    module = lane_program(row["exec"])
    measured_short = (OLD_ROUTE_CAP_S, "measured:model(n=9)")
    for stated, expected in ((LONGER_THAN_DEFAULT_S, (LONGER_THAN_DEFAULT_S, "caller_timeout")),
                             (None, (OLD_ROUTE_CAP_S, "measured_latency"))):
        with (StandInWaits().installed(module) as waits, lane_ready_to_answer(),
              patch.object(vendor_call, "time_budget", return_value=measured_short)):
            result = crossllm.ask(PROMPT, vendors=[f"{row['provider']}:{STAND_IN_MODEL}"], deadline_s=stated,
                                  refuse_billed=True, preflight=False).results[0]
        assert result.requested_deadline_s == stated, result.as_row()
        assert result.deadline_basis == expected[1], result.as_row()
        assert expected[0] - START_UP_ALLOWANCE_S < result.applied_deadline_s <= expected[0], result.as_row()
        assert_waits_match(waits, expected[0])


def test_measured_budget_uses_the_route_ceiling():
    """The advisor proposes, and the guard demands, no more than the route's own ceiling (here above the default)."""
    raised = config.BULK_LANE_DEADLINE_CEILING_S * 2
    write_advisor_settings(lane_deadline_ceilings_s=dict.fromkeys(lane_registry.all_lanes(), raised))
    slow = {"n": 9, "p99": raised * 2, "p95": raised * 2}
    from spendguard.manage.admission import admission_accessors
    with lane_ready_to_answer(), patch.object(admission_accessors, "resolve_latency", return_value=slow):
        for row in lane_registry.LANES:
            assert vendor_call.time_budget(row["provider"], STAND_IN_MODEL)[0] == raised, row["lane"]


def test_unusable_seconds_are_refused_by_name():
    for bad in ("soon", 0, -5, True):
        for setting, reader in (("lane_deadline_ceilings_s", config.lane_deadline_ceiling_s),
                                ("lane_default_timeouts_s", config.lane_default_timeout_s)):
            lane = lane_registry.all_lanes()[0]
            write_advisor_settings(**{setting: {lane: bad}})
            try:
                reader(lane)
            except config.ConfigurationReadError as refusal:
                assert setting in str(refusal) and lane in str(refusal)
            else:
                raise AssertionError(f"{setting} accepted {bad!r}")


def main():
    failures = []
    for case in (test_longer_caller_deadline_reaches_every_wait,
                 test_default_ceiling_limits_every_route,
                 test_each_route_ceiling_is_settable,
                 test_no_timeout_is_cut_at_the_executor_default,
                 test_no_timeout_and_no_measurement_keeps_the_lane_floor,
                 test_executor_defaults_are_read_from_the_declared_setting,
                 test_agentic_executors_pass_the_caller_deadline_to_the_wait,
                 test_every_surface_tells_the_caller_the_same_deadline,
                 test_ask_deadline_is_stated_or_named_as_a_default,
                 test_measured_budget_uses_the_route_ceiling,
                 test_unusable_seconds_are_refused_by_name):
        try:
            case()
            print(f"[OK] {case.__name__}")
        except Exception as failure:
            failures.append(case.__name__)
            print(f"[FAIL] {case.__name__}: {type(failure).__name__}: {str(failure)[:1500]}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
