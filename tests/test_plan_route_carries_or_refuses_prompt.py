"""A plan route carries the whole prompt, or is refused with the numbers before anything is started.

Program routes run a real stand-in executable, so the arguments and the input are the ones a vendor program would get.
"""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-plan-route-carries-")

import ast
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import spendguard
from spendguard.interface import mcp_server
from spendguard.analyze.learning import lane_bandit
from spendguard.analyze.measurement import lane_servability
from spendguard.generate.execution import (adapters, antigravity_exec, codex_exec, grok_exec, kimi_exec, lane_health,
                                            subscription_exec, zai_exec, zcode_exec)
from spendguard.interface import cli
from spendguard.interface.capability_registry import CAPABILITIES
from spendguard.manage.admission import plan_admission
from spendguard.manage.routing import best_value, lane_balance
from spendguard.manage.token_operations import delegate_router, resource_state, token_operations_accessors
from spendguard.store.configuration import config
from spendguard.store.reference_data import lane_registry

OVER_LIMIT = "prompt_over_carrying_limit"
CUT_CATEGORY = "prompt_not_consumed_whole"
AGY_CUTS_A_MESSAGE_AT = 192_000          # bytes, observed; deliberately not read from the setting under test
SMALL_LIMIT = 3_000                      # bytes; a route limit well below LONG_TEXT
CONVERSATION = "0f0f0f0f-stand-in"
LONG_TEXT = "".join(f"Line {n}: the committee reviewed the plan.\n" for n in range(400))
MANY_BYTE_TEXT = "".join(f"{n} caf\u00e9 \u2713 \u65e5\u672c\u8a9e \U0001f600 " for n in range(14_000))
LANE_MODELS = {"claude-code": "anthropic:claude-haiku-4-5", "codex": "openai:gpt-5.5",
               "gemini": "gemini:gemini-3.7-flash-medium", "zai-coding": "zai:glm-5.2",
               "kimi-code": "moonshot:kimi-k3", "grok": "xai:grok-5"}
PROGRAMS = {"claude-code": subscription_exec, "codex": codex_exec, "gemini": antigravity_exec,
            "zai-coding": zcode_exec, "kimi-code": kimi_exec, "grok": grok_exec}
CAPABILITY = "lane_carried_size"
COMMAND = "lane-carried-size"

# Records what it was given; `consume` bytes of each message are read, and the reply repeats what was read.
STAND_IN_PROGRAM = '''#!{python}
import json, pathlib, sys
settings = json.loads(pathlib.Path({settings!r}).read_text())
arguments, streamed = sys.argv[1:], "--input-format" in sys.argv
if streamed:
    messages = [json.loads(line)["message"]["content"][0]["text"] for line in sys.stdin.read().splitlines()]
else:
    messages = [arguments[arguments.index(flag) + 1] for flag in ("-p", "--prompt") if flag in arguments][:1]
with open(settings["log"], "a") as log:
    log.write(json.dumps({{"arguments": arguments, "messages": messages}}) + "\\n")
read, cut_row = [], []
for number, message in enumerate(messages):
    whole = message.encode()
    limit = settings["consume"] if settings["only_message"] in (None, number) else None
    read.append(whole[:limit].decode(errors="ignore"))
    cut = len(whole) - len(read[-1].encode())
    note = f"\\n<truncated {{cut}} bytes>\\n\\nNOTE: The output was truncated because it was too long." if cut else ""
    cut_row.append(json.dumps({{"type": "USER_INPUT", "content": read[-1] + note}}))
if settings["transcript"]:
    path = pathlib.Path(settings["transcript"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\\n".join(cut_row) + "\\n")
def usage(texts):
    size = sum(len(text.encode()) for text in texts)
    return size // settings["bytes_per_token"] if settings["honest_usage"] else sum(map(len, messages)) * 4
def agy(texts, turns):
    tokens = usage(texts)
    return {{"conversation_id": {conversation!r}, "status": "SUCCESS", "response": "".join(texts),
        "num_turns": turns, "usage": {{
        "input_tokens": tokens, "output_tokens": 4, "thinking_tokens": 0, "total_tokens": tokens + 4}}}}
if streamed:
    print(json.dumps({{"event": "init", "conversation_id": {conversation!r}}}))
    for number in range(len(read)):
        print(json.dumps({{"event": "result", "result": agy(read[:number + 1], number + 1)}}))
    for number in range(settings["extra_turns"]):
        print(json.dumps({{"event": "result", "result": agy(read, len(read) + number + 1)}}))
elif settings["lane"] == "gemini":
    print(json.dumps(agy(read, 1 + settings["extra_turns"])))
elif settings["lane"] == "claude-code":
    print(json.dumps({{"result": "".join(read), "usage": {{"input_tokens": usage(read), "output_tokens": 4}}}}))
else:
    print("".join(read))
'''


class StandInProgram:
    """One executable for one lane; `runs()` is what each start of it received."""

    def __init__(self, directory, lane, consume=None, only_message=None, honest_usage=True, transcript=None,
                 bytes_per_token=4, extra_turns=0):
        self.log, settings = Path(directory, f"{lane}.log"), Path(directory, f"{lane}.json")
        settings.write_text(json.dumps({"log": str(self.log), "lane": lane, "consume": consume,
                                        "only_message": only_message, "honest_usage": honest_usage,
                                        "bytes_per_token": bytes_per_token,
                                        "extra_turns": extra_turns,
                                        "transcript": transcript and str(transcript)}))
        self.path = Path(directory, f"{lane}-stand-in")
        self.path.write_text(STAND_IN_PROGRAM.format(python=sys.executable, settings=str(settings),
                                                     conversation=CONVERSATION))
        self.path.chmod(0o755)

    def runs(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []


def agy_messages_without_notes(messages):
    return "".join(message.removesuffix(antigravity_exec.AGY_MORE_TEXT_NOTE).removesuffix(
        antigravity_exec.AGY_LAST_TEXT_NOTE) for message in messages)


def configured(**values):
    """Settings for one test, on top of what the scratch home holds: configured(lane_carrying={...})."""
    original = config._cfg_get

    def read(section, name, default=None):
        return values.get(section, {}).get(name, original(section, name, default))
    return patch.object(config, "_cfg_get", side_effect=read)


def message_limits(limits):
    return configured(lane_carrying={"message_limit_bytes": limits})


class PlanRouteCarriesOrRefuses(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        for lane in lane_registry.all_lanes():
            resource_state.clear_size_ceiling(resource_state.lane_key(lane))
        self.enterContext(patch.object(config, "lane_exec_env", side_effect=lambda *_a, **_k: dict(os.environ)))
        self.enterContext(patch.object(adapters, "_authoritative_lane_auth_status", return_value=None))
        self.enterContext(patch.object(kimi_exec, "_daemon_enabled", return_value=False))
        self.enterContext(patch.object(grok_exec, "_grok_model_alias", return_value="stand-in"))
        self.enterContext(configured(routing={"avoid_claude_lane": False}))
        self.unexpected = []
        self.enterContext(patch.object(codex_exec, "_daemon_enabled", return_value=True))
        self.enterContext(patch.object(token_operations_accessors, "resolve_run_warm", self.record("codex")))
        self.enterContext(patch.object(zai_exec, "_key", return_value="stand-in"))
        self.enterContext(patch.object(zai_exec, "_open_zai_url", self.record("zai-coding")))

    def record(self, name):
        def started(*_args, **_kwargs):
            self.unexpected.append(name)
            raise ConnectionError("this stand-in must not be reached")
        return started

    def install(self, lane, **options):
        program = StandInProgram(self.directory, lane, **options)
        self.enterContext(patch.object(PROGRAMS[lane], "_bin", return_value=str(program.path)))
        return program

    def measure(self, lane, *arguments, **options):
        self.addCleanup(lambda: resource_state.record_measured_lane_carriage(lane, {}))
        return lane_servability.measure_lane_carried_size(lane, *arguments, **options)

    @staticmethod
    def send(lane, prompt, **options):
        return adapters.call(LANE_MODELS[lane], prompt, executor=lane, no_metered_fallback=True, auth_over_quota=True,
                             **options)

    def assert_refused(self, result, sent_bytes, limit_bytes):
        self.assertIsNone(result["text"])
        self.assertEqual(result["reason"], OVER_LIMIT, result.get("error"))
        self.assertIn(f"{sent_bytes} bytes", result["error"])
        self.assertIn(str(limit_bytes), result["error"])
        self.assertTrue(result["carrying_limit_source"])

    # (a) and (b): Gemini over its limit
    def test_gemini_carries_a_long_prompt_in_several_messages(self):
        program = self.install("gemini", bytes_per_token=1)      # these characters are short in tokens per byte
        result = self.send("gemini", MANY_BYTE_TEXT)
        self.assertIsNone(result["error"])
        [run] = program.runs()
        self.assertGreater(len(MANY_BYTE_TEXT.encode()), 2 * AGY_CUTS_A_MESSAGE_AT)
        self.assertLess(max(len(message.encode()) for message in run["messages"]), AGY_CUTS_A_MESSAGE_AT)
        self.assertEqual(len(run["messages"]), result["prompt_messages"])
        self.assertGreater(result["prompt_messages"], 2)
        self.assertEqual(agy_messages_without_notes(run["messages"]), MANY_BYTE_TEXT)
        self.assertEqual(result["prompt_consumption"], "verified_whole")
        self.assertNotIn(MANY_BYTE_TEXT[:20], " ".join(run["arguments"]))

    def test_gemini_split_never_breaks_a_character(self):
        text = "a\u00e9\u2713\U0001f600" * 7
        for limit in range(4, 40):
            with self.subTest(limit=limit):
                pieces = antigravity_exec.split_text_at_byte_limit(text, limit)
                self.assertEqual(b"".join(piece.encode() for piece in pieces), text.encode())
                self.assertLessEqual(max(len(piece.encode()) for piece in pieces), limit)

    def test_gemini_prompt_under_the_limit_keeps_the_single_message_call(self):
        program = self.install("gemini")
        result = self.send("gemini", LONG_TEXT)
        [run] = program.runs()
        self.assertEqual((run["messages"], result["prompt_messages"], result["error"]), ([LONG_TEXT], 1, None))
        self.assertNotIn("stream-json", run["arguments"])

    def test_gemini_message_cut_according_to_usage_is_a_typed_failure(self):
        self.install("gemini", consume=40, only_message=None)
        result = self.send("gemini", MANY_BYTE_TEXT)
        self.assertEqual((result["text"], result["reason"]), (None, CUT_CATEGORY))

    def test_gemini_message_cut_according_to_its_transcript_is_a_typed_failure(self):
        home = Path(self.directory, "agy-home")
        transcript = home / "brain" / CONVERSATION / ".system_generated/logs/transcript_full.jsonl"
        self.install("gemini", consume=40, only_message=1, honest_usage=False, transcript=transcript)
        with patch.dict(lane_registry.lane_spec("gemini"), creds=(str(home / "token"),)):
            result = self.send("gemini", MANY_BYTE_TEXT)
        self.assertEqual((result["text"], result["reason"]), (None, CUT_CATEGORY))
        self.assertIn("agy's own record", result["error"])

    def test_two_turns_with_a_large_token_total_still_fail_when_the_transcript_reports_a_cut(self):
        from spendguard.analyze.cost_estimation import smallest_tokenizer_count
        prompt = "x" * (SMALL_LIMIT + 1)
        home = Path(self.directory, "agy-home")
        transcript = home / "brain" / CONVERSATION / ".system_generated/logs/transcript_full.jsonl"
        program = self.install("gemini", consume=40, only_message=1, honest_usage=False, transcript=transcript)
        with message_limits({"gemini": SMALL_LIMIT}), patch.dict(
                lane_registry.lane_spec("gemini"), creds=(str(home / "token"),)):
            result = self.send("gemini", prompt)
        self.assertEqual(len(program.runs()[0]["messages"]), 2)
        self.assertGreater(result["in_tok"], smallest_tokenizer_count(prompt, "gemini"))
        self.assertIn("reason", result, result)
        self.assertEqual((result["text"], result["reason"]), (None, CUT_CATEGORY))

    def test_extra_reported_gemini_turn_makes_the_completion_not_verifiable(self):
        prompt = "x" * (SMALL_LIMIT + 1)
        program = self.install("gemini", bytes_per_token=1, extra_turns=1)
        with message_limits({"gemini": SMALL_LIMIT}):
            result = self.send("gemini", prompt)
        self.assertEqual(len(program.runs()[0]["messages"]), 2)
        self.assertIn("vendor_turns", result, result)
        self.assertEqual(result["vendor_turns"], result["prompt_messages"] + 1)
        self.assertEqual(result["prompt_consumption"], "not_verifiable")
        self.assertIsNone(result["error"])

    def test_one_message_with_extra_reported_turn_is_not_verifiable(self):
        program = self.install("gemini", bytes_per_token=1, extra_turns=1)
        result = self.send("gemini", "short request")
        self.assertEqual(len(program.runs()[0]["messages"]), 1)
        self.assertEqual(result["vendor_turns"], result["prompt_messages"] + 1)
        self.assertEqual(result["prompt_consumption"], "not_verifiable")
        self.assertIsNone(result["error"])

    # (c): one message only
    def test_route_without_several_messages_is_refused_before_the_call(self):
        lanes = sorted(set(lane_registry.all_lanes()) - {"gemini"})
        programs = {lane: self.install(lane) for lane in lanes}
        for lane in lanes:
            with self.subTest(lane=lane), message_limits({lane: SMALL_LIMIT}):
                self.assert_refused(self.send(lane, LONG_TEXT), len(LONG_TEXT.encode()), SMALL_LIMIT)
                self.assertEqual(programs[lane].runs(), [])
        self.assertEqual(self.unexpected, [])
        self.assertEqual([lane for lane in lanes if lane_registry.lane_spec(lane)["several_messages"]], [])

    def test_system_text_counts_toward_the_limit(self):
        with message_limits({"grok": SMALL_LIMIT}):
            program = self.install("grok")
            self.assertIsNone(self.send("grok", "x" * (SMALL_LIMIT - 10))["error"])
            result = self.send("grok", "x" * (SMALL_LIMIT - 10), system="Be short, please.")
        self.assert_refused(result, SMALL_LIMIT - 10 + 2 + len("Be short, please."), SMALL_LIMIT)
        self.assertEqual(len(program.runs()), 1)

    # (e): the operating system's limit on arguments
    def test_argument_above_the_system_limit_is_refused_before_the_call(self):
        prompt = "word " * (os.sysconf("SC_ARG_MAX") // 5 + 1)
        agentic = {"codex": codex_exec._run_agentic_codex_exec_inner, "zai-coding": zcode_exec.run_prompt,
                   "kimi-code": kimi_exec.run_prompt, "grok": grok_exec.run_prompt, "gemini": antigravity_exec.run_prompt}
        covered = 0
        for row in lane_registry.LANES:
            lane, program = row["lane"], self.install(row["lane"])
            if row["completion_prompt_argument"] and not row["several_messages"]:
                covered += 1
                with self.subTest(lane=lane, work="completion"):
                    result = self.send(lane, prompt)
                    self.assert_refused(result, len(prompt), result["carrying_limit_bytes"])
                    expected_limit = ("program argument and environment limit" if row.get("program_limit")
                                      else "operating system limit")
                    self.assertIn(expected_limit, result["error"])
            if row["agentic_prompt_argument"] and not row["several_messages"]:
                covered += 1
                with self.subTest(lane=lane, work="agentic"):
                    options = {} if lane == "codex" else {"agentic": True}
                    result = agentic[lane](prompt, cwd=self.directory, **options)
                    if lane == "codex":
                        self.assertEqual(result["carrying_limit_unit"], "characters")
                        self.assertIn(f"{result['prompt_chars']} characters", result["error"])
                        self.assertEqual(result["carrying_limit_chars"],
                                         lane_registry.lane_spec(lane)["program_limit"]["value"])
                    else:
                        self.assert_refused(result, result["prompt_bytes"], result["carrying_limit_bytes"])
                    self.assertGreaterEqual(result["prompt_bytes"], len(prompt))
            self.assertEqual(program.runs(), [])
            if row["several_messages"]:                # carried another way: never as an argument
                self.assertIsNone(self.send(lane, prompt)["error"])
                self.assertLess(sum(map(len, program.runs()[0]["arguments"])), SMALL_LIMIT)
        self.assertEqual(covered, 7)

    # (d): every chooser asks the same question
    def small_and_ready(self, small):
        """Every lane ready, `small` unable to carry LONG_TEXT, gemini left out of the several-message exception."""
        stack = contextlib.ExitStack()
        stack.enter_context(patch.dict(lane_registry.lane_spec("gemini"), several_messages=False))
        for target, name, replacement in (
                (plan_admission, "_ready", lambda _lane: True),
                (adapters, "_lane_cooling", lambda *_a, **_k: False)):
            stack.enter_context(patch.object(target, name, side_effect=replacement))
        stack.enter_context(configured(
            lane_carrying={"message_limit_bytes": {small: SMALL_LIMIT}},
            advisor={"lane_models": {lane: model.split(":", 1)[1] for lane, model in LANE_MODELS.items()},
                     "delegate_lanes": None, "lane_bandit": True, "bandit_mode": "optout"}))
        return stack

    def chosen_lanes(self, chooser, small, prompt):
        """The lanes one chooser would use for `prompt`, when only `small` and one other lane are candidates."""
        other = "grok" if small != "grok" else "codex"
        primary = next(lane for lane in LANE_MODELS if lane not in (small, other))
        arms = [(small, LANE_MODELS[small].split(":", 1)[1]), (other, LANE_MODELS[other].split(":", 1)[1])]
        specs = [LANE_MODELS[small], LANE_MODELS[other]]
        called = []

        def lane_of(model):
            return adapters._LANES.get(adapters.provider_for(model), (None,))[0] if model else None

        def answer(model, *_args, **_kwargs):
            called.append(lane_of(model))
            return {"text": "answer", "error": None, "in_tok": 1, "out_tok": 1, "model": model}

        def rank_small_first(rows, **_kwargs):
            return [{**row, "available": True} for row in sorted(rows, key=lambda row: row["lane"] != small)]

        def advised(*_args, **_kwargs):
            return {"top": [{"id": spec, "meets_bar": True, "why": "stand-in"} for spec in specs], "ranked_from": 2}

        from spendguard.analyze.learning import advisor
        from spendguard.manage.routing import route_utility
        from spendguard.store.reference_data import reference_data_accessors
        with contextlib.ExitStack() as stack:
            for target, name, replacement in (
                    (route_utility, "rank_lanes", rank_small_first), (advisor, "recommend_models", advised),
                    (lane_balance, "substitutes_for", lambda _intent: specs), (adapters, "call", answer),
                    (reference_data_accessors, "resolve_arms", lambda *_a, **_k: arms),
                    (lane_bandit, "should_bakeoff", lambda *_a, **_k: False),
                    (lane_bandit, "choose_arm", lambda _intent, offered: offered[0] if offered else None),
                    (lane_bandit, "bakeoff_judge", lambda *_a, **_k: (None, None)),
                    (lane_bandit, "_run_arm", lambda arm, *_a, **_k: (called.append(arm[0]), ("answer", 1))[1]),
                    (lane_balance, "_bulk_arms", lambda *_a, **_k: arms),
                    (best_value, "_evidence_fingerprint", lambda _intent: None),      # no verdict kept between cases
                    (plan_admission, "lane_risk", lambda lane: {"lane": lane, "at_risk": lane == primary, "capped": True})):
                stack.enter_context(patch.object(target, name, side_effect=replacement))
            return chooser(self, LANE_MODELS[primary], prompt, stack, called, lane_of)

    def choose_alternative(self, _model, prompt, _stack, _called, _lane_of):
        picked = plan_admission._best_ready_alt_lane(None, prompt=prompt)
        return [picked[0]] if picked else []

    def choose_admission(self, model, prompt, _stack, _called, _lane_of):
        return [plan_admission.decide(model, "t:choose", prompt=prompt).get("lane")]

    def choose_meta_model(self, model, prompt, _stack, _called, lane_of):
        return [lane_of(plan_admission.ready_meta_model(model, prompt))]

    def choose_delegate(self, _model, prompt, _stack, called, _lane_of):
        lane_balance.delegate(prompt)
        return called

    def choose_quality_equivalent(self, model, prompt, _stack, _called, lane_of):
        return [lane_of(spec) for spec in lane_balance.quality_equivalent_free_substitutes("t:choose", model, prompt=prompt)]

    def choose_route(self, model, prompt, stack, _called, lane_of):
        stack.enter_context(patch.object(lane_balance, "lane_utilization", return_value={"lanes": []}))
        return [lane_of(lane_balance.route_decision("t:choose", model, reactive=True, prompt=prompt)[0])]

    def choose_route_bandit(self, model, prompt, stack, _called, lane_of):
        stack.enter_context(patch.object(lane_balance, "substitutes_for", return_value=[]))
        return [lane_of(lane_balance.route_decision("t:choose", model, prompt=prompt)[0])]

    def choose_bulk(self, _model, prompt, _stack, called, _lane_of):
        _stack.enter_context(patch.dict(os.environ, {"SPENDGUARD_LANE_STATIC_DISPATCH": "1"}))     # one after the other
        lane_balance.bulk_delegate([prompt] * 4, "t:choose", force=True, max_workers=1, hedge_ms=0)
        return called

    def choose_bandit(self, _model, prompt, _stack, called, _lane_of):
        lane_bandit.bandit_call("t:choose", prompt)
        return called

    def choose_bakeoff(self, _model, prompt, _stack, called, _lane_of):
        lane_bandit.run_bakeoff("t:choose", prompt)
        return called

    def choose_best_value(self, model, prompt, _stack, _called, lane_of):
        return [lane_of(best_value.select_model_effort("t:choose", model, prompt=prompt)["model"])]

    def choose_best_value_advised(self, model, prompt, stack, _called, lane_of):
        stack.enter_context(patch.object(plan_admission, "_best_ready_alt_lane", return_value=None))
        return [lane_of(best_value.select_model_effort("t:choose", model, prompt=prompt)["model"])]

    def choose_delegate_plan(self, _model, prompt, stack, _called, _lane_of):
        offered = []

        def classify(text, **_kwargs):
            line = next(line for line in text.splitlines() if line.startswith("CONFIGURED PLAN NAMES: "))
            offered.extend(json.loads(line.split(": ", 1)[1]))
            return {"error": "stand-in"}
        stack.enter_context(patch.object(lane_balance, "delegate", side_effect=classify))
        delegate_router.classify_task(prompt)
        return offered

    # function that asks the question -> how to drive it
    CHOOSERS = {
        "_best_ready_alt_lane": choose_alternative, "decide": choose_admission, "ready_meta_model": choose_meta_model,
        "delegate": choose_delegate, "quality_equivalent_free_substitutes": choose_quality_equivalent,
        "route_decision": (choose_route, choose_route_bandit), "bulk_delegate": choose_bulk,
        "bandit_call": choose_bandit, "run_bakeoff": choose_bakeoff,
        "select_model_effort": (choose_best_value, choose_best_value_advised), "classify_task": choose_delegate_plan}

    def test_every_chooser_skips_a_route_that_cannot_carry_the_prompt(self):
        for name, choosers in self.CHOOSERS.items():
            for chooser in choosers if isinstance(choosers, tuple) else (choosers,):
                for small in LANE_MODELS:
                    with self.subTest(chooser=name, how=chooser.__name__, small=small), self.small_and_ready(small):
                        self.assertNotIn(small, self.chosen_lanes(chooser, small, LONG_TEXT))
                        if chooser is not type(self).choose_bakeoff:     # with a short text the same lane is a candidate
                            self.assertIn(small, self.chosen_lanes(chooser, small, "short"))

    def test_the_chooser_list_is_complete(self):
        asking = set()
        for path in Path(spendguard.__file__).parent.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for function in tree.body:
                if isinstance(function, ast.FunctionDef) and any(
                        isinstance(node, ast.Call) and getattr(node.func, "id", None) == "lane_carries_prompt"
                        for node in ast.walk(function)):
                    asking.add(function.name)
        not_choosers = {"judge_lane_prompt_fits": "answers for one model that is already chosen",
                        "_call_once": "decides whether the paid API answers after the lane was chosen"}
        self.assertEqual(asking - set(not_choosers), set(self.CHOOSERS))

    def test_named_vendor_is_refused_and_not_moved(self):
        for lane in ("grok", "claude-code"):
            with self.subTest(lane=lane), configured(
                    lane_carrying={"message_limit_bytes": {lane: SMALL_LIMIT}},
                    advisor={"lane_models": {name: model.split(":", 1)[1] for name, model in LANE_MODELS.items()}}):
                programs = {name: self.install(name) for name in LANE_MODELS}
                self.assert_refused(self.send(lane, LONG_TEXT), len(LONG_TEXT), SMALL_LIMIT)
                self.assertEqual({name for name, program in programs.items() if program.runs()}, set())
                self.assertEqual(self.unexpected, [])
                refused = lane_balance.delegate(LONG_TEXT, lanes=[lane], refuse_billed=True)
                self.assertIn(str(SMALL_LIMIT), refused["error"])
                self.assertEqual({name for name, program in programs.items() if program.runs()}, set())

    # (f): the measuring capability
    def test_measuring_only_estimates_until_confirmed(self):
        program = self.install("claude-code")
        report = self.measure("claude-code", 60_000, 6,
                                                            model=LANE_MODELS["claude-code"])
        self.assertEqual((report["status"], report["prompt_bytes"], report["planted_codes"]), ("estimate", 60_000, 6))
        self.assertGreater(report["estimated_input_tokens"], 1_000)
        self.assertGreater(report["api_price_equivalent_usd"], 0)
        self.assertNotEqual(report["estimated_plan_price_usd"], 0)
        self.assertEqual(program.runs(), [])
        self.assertEqual(resource_state.measured_lane_carriage("claude-code"), {})

    def test_confirmed_measurement_records_the_size_the_program_carries(self):
        carried, size, codes = 50_000, 120_000, 24
        for lane in ("claude-code", "gemini"):
            with self.subTest(lane=lane):
                program = self.install(lane, consume=carried)
                report = self.measure(lane, size, codes, model=LANE_MODELS[lane],
                                                                    confirm=True)
                self.assertEqual(report["status"], "cut", report)
                [run] = program.runs()
                self.assertEqual(sum(len(message.encode()) for message in run["messages"]), size)
                found = report["measurement"]
                self.assertEqual((found["bytes_sent"], found["messages"], found["codes_found"], found["last_code_found"]),
                                 (size, 1, 9, 9))
                self.assertGreater(found["vendor_reported_input_tokens"], 0)
                self.assertLessEqual(found["message_limit_bytes"], carried)
                self.assertGreater(found["message_limit_bytes"], carried - size // codes)
                stored = resource_state.measured_lane_carriage(lane)
                self.assertEqual(stored, found)
                limit, source = lane_health.lane_message_limit(lane)
                self.assertEqual(limit, found["message_limit_bytes"])
                self.assertIn(found["measured_at"], source)
        self.assert_refused(self.send("claude-code", "word " * 11_000), 55_000, limit_bytes=resource_state
                            .measured_lane_carriage("claude-code")["message_limit_bytes"])

    def test_route_without_a_vendor_count_is_measured_by_its_codes(self):
        self.install("grok", consume=30_000)
        report = self.measure("grok", 60_000, 6, model=LANE_MODELS["grok"], confirm=True)
        found = report["measurement"]
        self.assertEqual((report["status"], found["prompt_consumption"], found["limit_evidence"]),
                         ("cut", "not_verifiable", "planted codes only"))
        self.assertIsNone(found["vendor_reported_input_tokens"])
        self.assertLessEqual(lane_health.lane_message_limit("grok")[0], 30_000)

    def test_confirmed_measurement_that_arrives_whole_sets_no_limit(self):
        self.install("claude-code")
        report = self.measure("claude-code", 60_000, 6, model=LANE_MODELS["claude-code"],
                                                            confirm=True)
        self.assertEqual((report["status"], report["measurement"]["carried_bytes"]), ("carried_whole", 60_000))
        self.assertEqual(lane_health.lane_message_limit("claude-code"), (None, "not measured"))

    def test_later_measurement_keeps_the_limit_it_says_nothing_about(self):
        self.addCleanup(lambda: resource_state.record_measured_lane_carriage("gemini", {}))
        resource_state.record_measured_lane_carriage("gemini", {"message_limit_bytes": 40_000,
                                                                "message_limit_measured_at": "2026-01-02"})
        self.install("gemini")
        self.assertEqual(self.measure("gemini", 60_000, 6, model=LANE_MODELS["gemini"])["message_limit_bytes"], 40_000)
        with message_limits({"gemini": 40_000}):            # over several messages: the limit of one still stands
            report = self.measure("gemini", 60_000, 6, model=LANE_MODELS["gemini"], confirm=True)
        self.assertEqual((report["status"], report["measurement"]["messages"]), ("carried_whole", 2))
        self.assertEqual(lane_health.lane_message_limit("gemini"), (40_000, "measured 2026-01-02"))
        self.measure("gemini", 60_000, 6, model=LANE_MODELS["gemini"], confirm=True)       # one message carried more
        self.assertNotIn("message_limit_bytes", resource_state.measured_lane_carriage("gemini"))

    def test_reply_that_leaves_codes_out_without_a_cut_records_nothing(self):
        self.install("claude-code", consume=30_000, honest_usage=False)
        report = self.measure("claude-code", 60_000, 6, model=LANE_MODELS["claude-code"],
                                                            confirm=True)
        self.assertEqual(report["status"], "inconclusive")
        self.assertEqual(resource_state.measured_lane_carriage("claude-code"), {})

    def test_measuring_is_one_registration_on_three_surfaces(self):
        [capability] = [item for item in CAPABILITIES if item.semantic_id == CAPABILITY]
        self.assertTrue(spendguard.CAPABILITY_API_COVERAGE.get(capability.id))
        self.assertTrue(mcp_server.CAPABILITY_MCP_COVERAGE.get(capability.id))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.main([COMMAND, "--route", "grok", "--prompt-bytes", "20000", "--planted-codes", "4",
                             "--model", LANE_MODELS["grok"]])
        self.assertFalse(code)
        self.assertEqual(json.loads(output.getvalue())["status"], "estimate")

    def test_exact_text_carriage_agrees_on_python_cli_and_mcp(self):
        [capability] = [item for item in CAPABILITIES if item.semantic_id == CAPABILITY]
        [tool_name] = mcp_server.CAPABILITY_MCP_COVERAGE[capability.id]
        for lane in ("codex", "kimi-code"):
            with self.subTest(lane=lane), message_limits({lane: SMALL_LIMIT}):
                for offset in (-1, 0, 1):
                    text = "é" * (SMALL_LIMIT // len("é".encode()) + offset)
                    expected = lane_health.decide_lane_prompt_carriage(lane, text, model=LANE_MODELS[lane])
                    path = Path(self.directory, "prompt.txt")
                    path.write_text(text, encoding="utf-8")
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        code = cli.main([COMMAND, "--route", lane, "--model", LANE_MODELS[lane],
                                         "--text-file", str(path)])
                    self.assertFalse(code)
                    cli_answer = json.loads(output.getvalue())
                    standard_input_output = io.StringIO()
                    with patch.object(sys, "stdin", io.StringIO(text)), contextlib.redirect_stdout(standard_input_output):
                        standard_input_code = cli.main([COMMAND, "--route", lane, "--model", LANE_MODELS[lane],
                                                        "--text-file", "-"])
                    self.assertFalse(standard_input_code)
                    standard_input_answer = json.loads(standard_input_output.getvalue())
                    rpc = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": tool_name, "arguments": {
                            "route": lane, "model": LANE_MODELS[lane], "text": text}}})
                    self.assertFalse(rpc["result"]["isError"], rpc)
                    mcp_answer = rpc["result"]["structuredContent"]
                    for answer in (cli_answer, standard_input_answer, mcp_answer):
                        self.assertEqual((answer["would_travel_as"], answer["reason"], answer["prompt_bytes"],
                                          answer["limit_bytes"], answer["limit_unit"]),
                                         (expected.how, expected.limit_source, expected.prompt_bytes,
                                          expected.limit_bytes, expected.limit_unit))

    # (g): no direct message measurement; the route may still have a program limit
    def test_unmeasured_message_limit_retains_known_route_limit(self):
        unmeasured = [row["lane"] for row in lane_registry.LANES if row["message_limit_bytes"] is None]
        self.assertGreater(len(unmeasured), 0)
        for lane in unmeasured:
            with self.subTest(lane=lane):
                self.assertEqual(lane_health.lane_message_limit(lane), (None, "not measured"))
                decision = lane_health.decide_lane_prompt_carriage(lane, "word")
                ceiling = lane_health.lane_route_prompt_ceiling(lane, sample="word")
                self.assertEqual(decision.limit_source, ceiling.source)
                if ceiling.value is not None and ceiling.unit != "characters":
                    self.assertEqual(decision.limit_bytes, ceiling.value)
                    self.assertEqual(decision.limit_unit, "bytes")
                report = self.measure(lane, 20_000, 4, model=LANE_MODELS[lane])
                self.assertEqual((report["message_limit_bytes"], report["message_limit_source"],
                                  report["last_measurement"]), (None, "not measured", "not measured"))


if __name__ == "__main__":
    unittest.main()
