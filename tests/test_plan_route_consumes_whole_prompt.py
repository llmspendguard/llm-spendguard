"""Every plan route proves that the vendor consumed the whole prompt, or says that it cannot tell.

Each registered lane runs through the shared call path with a stand-in for its vendor program or HTTP endpoint.
A stand-in answers with the end of the text it received, so a cut anywhere before it is visible in the answer.
"""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-plan-route-whole-prompt-")

import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from spendguard.analyze.cost_estimation import provider_tokens
from spendguard.generate.execution import (adapters, antigravity_exec, codex_exec, grok_exec, kimi_exec, lane_health,
                                            subscription_exec, vendor_call, zai_exec, zcode_exec)
from spendguard.interface import crossllm
from spendguard.manage.routing import lane_balance
from spendguard.manage.token_operations import kimi_daemon, resource_state, token_operations_accessors
from spendguard.store.configuration import config
from spendguard.store.reference_data import lane_registry
from spendguard.store.spend_search.ledger_read import (RECENT_CALL_READ_COLUMNS, LedgerSQLReadRequest, read_ledger_event,
                                                       read_ledger_sql, read_recent_calls)

REPORTED, ESTIMATED = "reported", "estimated"
VERIFIED, CUT, UNVERIFIABLE = "verified_whole", "not_consumed_whole", "not_verifiable"
CUT_CATEGORY = "prompt_not_consumed_whole"
END_MARKER = "END-MARKER-7f3a \u2713"
LONG_PROMPT = "".join(f"Line {n}: the committee reviewed the quarterly plan.\n" for n in range(4000)) + END_MARKER
SYSTEM_TEXT = "Answer from the text only."
# One measured call: this many characters sent, this many input tokens reported; a one-word prompt reported the last.
OBSERVED_CHARS_SENT, OBSERVED_TOKENS_REPORTED, OBSERVED_ONE_WORD_TOKENS = 578_000, 88_133, 28_390
CONSUMED_SHARE = 4                      # a cutting stand-in reads the first quarter


def agy_reply(text, tokens):
    return json.dumps({"status": "SUCCESS", "response": text, "usage": {
        "input_tokens": tokens, "output_tokens": 4, "thinking_tokens": 0, "total_tokens": tokens + 4}})


def claude_reply(text, tokens):
    return json.dumps({"result": text, "usage": {"input_tokens": 2, "cache_creation_input_tokens": tokens - 2,
                                                  "output_tokens": 4}})


def kimi_reply(text, _tokens):
    return json.dumps({"role": "assistant", "content": text})


def zcode_reply(text, tokens):
    return json.dumps({"response": text, "usage": {"inputTokens": tokens, "outputTokens": 4}})


def zai_reply(text, tokens):
    return json.dumps({"content": [{"type": "text", "text": text}],
                       "usage": {"input_tokens": tokens, "output_tokens": 4}})


class StandInVendor:
    """Receives a route's request where the vendor would, and answers with the end of what it consumed."""

    def __init__(self, consume=None, reported_tokens=None):
        self.reply, self.prompt_flag, self.consume = None, None, consume
        self.reported_tokens, self.received = reported_tokens, []

    def answer(self, sent):
        self.received.append(sent)
        consumed = sent if self.consume is None else sent[:self.consume(sent)]
        tokens = max(3, provider_tokens.count_text(consumed)) if self.reported_tokens is None else self.reported_tokens
        return consumed[-len(END_MARKER):], tokens

    def run_program(self, command, admit_spawn, **kwargs):
        admit_spawn(lambda: None)
        if "--input-format" in command:
            return SimpleNamespace(returncode=0, stdout=self.answer_streamed_messages(kwargs["input"]), stderr="")
        sent = command[command.index(self.prompt_flag) + 1]
        return SimpleNamespace(returncode=0, stdout=self.reply(*self.answer(sent)), stderr="")

    def answer_streamed_messages(self, stdin):
        """One result per message, as agy prints them; the last one answers the joined text with the total usage."""
        messages = [json.loads(line)["message"]["content"][0]["text"] for line in stdin.splitlines()]
        notes = (antigravity_exec.AGY_MORE_TEXT_NOTE, antigravity_exec.AGY_LAST_TEXT_NOTE)
        sent = "".join(message.removesuffix(notes[0]).removesuffix(notes[1]) for message in messages)
        replies = [agy_reply("OK", 1)] * (len(messages) - 1) + [self.reply(*self.answer(sent))]
        return "".join(json.dumps({"event": "result", "result": json.loads(reply)}) + "\n" for reply in replies)

    def run_warm(self, prompt, admission_callback=None, admit_prompt=None, **_kwargs):
        if admission_callback is not None:
            admission_callback()
        if admit_prompt is not None:
            admit_prompt(lambda: None)
        return {"text": self.answer(prompt)[0], "error": None}

    def open_url(self, request, *_args, **_kwargs):
        content = json.loads(request.data)["messages"][-1]["content"]
        return io.BytesIO(self.reply(*self.answer(content)).encode())


def program_route(module, reply, flag="-p", **attributes):
    def install(stack, vendor):
        vendor.reply, vendor.prompt_flag = reply, flag
        stack.enter_context(patch.object(module, "_bin", return_value="stand-in"))
        stack.enter_context(patch.object(module, "run_owned_lane_subprocess", vendor.run_program))
        for name, value in attributes.items():
            stack.enter_context(patch.object(module, name, return_value=value))
    return install


def codex_warm_route(stack, vendor):
    stack.enter_context(patch.object(codex_exec, "_daemon_enabled", return_value=True))
    stack.enter_context(patch.object(token_operations_accessors, "resolve_run_warm", vendor.run_warm))


def kimi_warm_route(stack, vendor):
    stack.enter_context(patch.object(kimi_exec, "_bin", return_value="stand-in"))
    stack.enter_context(patch.object(kimi_exec, "_daemon_enabled", return_value=True))
    stack.enter_context(patch.object(kimi_exec, "_warm_model_eligible", return_value=True))
    stack.enter_context(patch.object(kimi_daemon, "run_warm", vendor.run_warm))


def zai_http_route(stack, vendor):
    vendor.reply = zai_reply
    stack.enter_context(patch.object(zai_exec, "_key", return_value="stand-in"))
    stack.enter_context(patch.object(zai_exec, "_open_zai_url", vendor.open_url))


# (lane, executor module, transport) -> (who counted the input tokens, how to install the stand-in)
ROUTE_STAND_INS = {
    ("claude-code", "subscription_exec", "program"): (REPORTED, program_route(subscription_exec, claude_reply)),
    ("codex", "codex_exec", "warm"): (ESTIMATED, codex_warm_route),
    ("gemini", "antigravity_exec", "program"): (REPORTED, program_route(antigravity_exec, agy_reply)),
    ("zai-coding", "zai_exec", "http"): (REPORTED, zai_http_route),
    ("zai-coding", "zcode_exec", "program"): (REPORTED, program_route(zcode_exec, zcode_reply, "--prompt")),
    ("kimi-code", "kimi_exec", "warm"): (ESTIMATED, kimi_warm_route),
    ("kimi-code", "kimi_exec", "program"): (ESTIMATED, program_route(kimi_exec, kimi_reply, _daemon_enabled=False)),
    ("grok", "grok_exec", "program"): (ESTIMATED, program_route(
        grok_exec, lambda text, _tokens: text, _grok_model_alias="stand-in")),
}
LANE_MODELS = {"claude-code": "anthropic:claude-haiku-4-5", "codex": "openai:gpt-5.5",
               "gemini": "gemini:gemini-3.7-flash-medium", "zai-coding": "zai:glm-5.2",
               "kimi-code": "moonshot:kimi-k3", "grok": "xai:grok-5"}
GEMINI_ROUTE = ("gemini", "antigravity_exec", "program")
ZAI_ROUTE = ("zai-coding", "zai_exec", "http")
CODEX_ROUTE = ("codex", "codex_exec", "warm")
CLAUDE_ROUTE = ("claude-code", "subscription_exec", "program")


def registered_route_executors():
    return {(row["lane"], row[key]) for row in lane_registry.LANES for key in ("exec", "agentic_exec") if row.get(key)}


def routes_with_basis(basis):
    return [route for route, (route_basis, _install) in ROUTE_STAND_INS.items() if route_basis == basis]


def last_call_row():
    row = read_ledger_sql(LedgerSQLReadRequest(
        "SELECT outcome, disposition_reason, in_tok, in_tok_basis, prompt_consumption, executor "
        "FROM calls ORDER BY rowid DESC LIMIT 1", ()))[0]
    return dict(zip(("outcome", "reason", "in_tok", "in_tok_basis", "prompt_consumption", "executor"), row.values))


def learned_ceiling(route):
    return resource_state.size_ceiling(resource_state.lane_key(route[0]))


def forget_learned_ceilings():
    for lane in lane_registry.all_lanes():
        resource_state.clear_size_ceiling(resource_state.lane_key(lane))


def cutting_vendor(**options):
    return StandInVendor(consume=lambda sent: len(sent) // CONSUMED_SHARE, **options)


class PlanRouteConsumesWholePrompt(unittest.TestCase):
    def setUp(self):
        forget_learned_ceilings()

    def send(self, route, prompt, vendor=None, call=None, **options):
        """Send one prompt down one route and return (what the caller gets, the stand-in vendor)."""
        lane, executor, _transport = route
        model, vendor = LANE_MODELS[lane], vendor or StandInVendor()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(adapters._LANES, {model.split(":", 1)[0]: (lane, executor)}))
            stack.enter_context(patch.dict(os.environ, {"SPENDGUARD_ADVISOR_EXECUTOR": lane}))
            stack.enter_context(patch.object(config, "lane_exec_env", return_value={}))
            stack.enter_context(patch.object(adapters, "_authoritative_lane_auth_status", return_value=None))
            # What a prompt argument may hold differs between machines; the carrying tests cover that limit.
            stack.enter_context(patch.object(lane_health, "_argument_space_limit", return_value=None))
            ROUTE_STAND_INS[route][1](stack, vendor)
            if call is not None:
                return call(model, prompt), vendor
            return adapters.call(model, prompt, executor=lane, no_metered_fallback=True, auth_over_quota=True,
                                 **options), vendor

    def assert_cut(self, result, route, sent_chars, reported):
        self.assertIsNone(result["text"])
        self.assertEqual(result["reason"], CUT_CATEGORY)
        self.assertEqual(result["prompt_consumption"], CUT)
        self.assertIn(f"{sent_chars} characters sent, {reported} input tokens reported", result["error"])
        self.assertRegex(result["error"], r"at least \d+ expected")
        self.assertEqual(last_call_row(), {
            "outcome": "lane_failure", "reason": CUT_CATEGORY, "in_tok": reported, "in_tok_basis": REPORTED,
            "prompt_consumption": CUT, "executor": route[0]})

    def test_every_registered_route_has_a_stand_in(self):
        covered = {route[:2] for route in ROUTE_STAND_INS}
        self.assertEqual(registered_route_executors() - covered, set(), "routes this file cannot evaluate")
        self.assertEqual(covered - registered_route_executors(), set(), "stand-ins for routes that are gone")
        for route in ROUTE_STAND_INS:                  # the registry alone does not say that the call is checked
            with self.subTest(route=route):
                self.assertIn("prompt_consumption", self.send(route, "word")[0])

    def test_long_prompt_arrives_byte_for_byte(self):
        for route, (basis, _install) in ROUTE_STAND_INS.items():
            with self.subTest(route=route):
                result, vendor = self.send(route, LONG_PROMPT)
                self.assertEqual(vendor.received, [LONG_PROMPT])
                self.assertEqual(result["text"], END_MARKER)
                self.assertIsNone(result["error"])
                verdict = VERIFIED if basis == REPORTED else UNVERIFIABLE
                self.assertEqual((result["in_tok_basis"], result["prompt_consumption"]), (basis, verdict))
                row = last_call_row()
                self.assertEqual((row["outcome"], row["in_tok_basis"], row["prompt_consumption"]),
                                 ("ok", basis, verdict))

    def test_reported_cut_is_a_typed_failure_and_sets_the_ceiling(self):
        for route in routes_with_basis(REPORTED):
            with self.subTest(route=route):
                forget_learned_ceilings()
                result, vendor = self.send(route, LONG_PROMPT, vendor=cutting_vendor())
                self.assertEqual(len(vendor.received), 1, "the cut prompt was sent again")
                self.assert_cut(result, route, len(LONG_PROMPT), result["in_tok"])
                consumed = len(LONG_PROMPT) // CONSUMED_SHARE
                self.assertAlmostEqual(learned_ceiling(route), consumed, delta=consumed // 10)

    def test_next_prompt_above_the_ceiling_is_not_sent_to_the_lane(self):
        for route in routes_with_basis(REPORTED):
            with self.subTest(route=route):
                forget_learned_ceilings()
                self.send(route, LONG_PROMPT, vendor=cutting_vendor())
                vendor = StandInVendor()
                with self.assertRaises(adapters._admission_refusal_errors.SpendGateRefused):
                    self.send(route, LONG_PROMPT, vendor=vendor)
                self.assertEqual(vendor.received, [])
                self.assertEqual(self.send(route, "word")[0]["prompt_consumption"], VERIFIED)

    def test_estimated_figures_are_not_verifiable(self):
        for route in routes_with_basis(ESTIMATED):
            with self.subTest(route=route):
                result, _vendor = self.send(route, LONG_PROMPT, vendor=cutting_vendor())
                self.assertIsNone(result["error"])
                self.assertEqual((result["in_tok_basis"], result["prompt_consumption"]), (ESTIMATED, UNVERIFIABLE))
                self.assertEqual(last_call_row()["prompt_consumption"], UNVERIFIABLE)
                self.assertIsNone(learned_ceiling(route))

    def test_measured_cut_call_and_one_word_call(self):
        prompt = (LONG_PROMPT * (OBSERVED_CHARS_SENT // len(LONG_PROMPT) + 1))[:OBSERVED_CHARS_SENT]
        for route in routes_with_basis(REPORTED):
            with self.subTest(route=route):
                forget_learned_ceilings()
                whole, _vendor = self.send(route, "word", vendor=StandInVendor(reported_tokens=OBSERVED_ONE_WORD_TOKENS))
                self.assertEqual((whole["error"], whole["prompt_consumption"]), (None, VERIFIED))
                cut, _vendor = self.send(route, prompt, vendor=StandInVendor(reported_tokens=OBSERVED_TOKENS_REPORTED))
                self.assert_cut(cut, route, OBSERVED_CHARS_SENT, OBSERVED_TOKENS_REPORTED)

    def test_tokens_served_from_the_vendor_cache_count_as_consumed(self):
        tokens = provider_tokens.count_text(LONG_PROMPT)
        replies = {
            ZAI_ROUTE: lambda text, _tokens: json.dumps({"content": [{"type": "text", "text": text}], "usage": {
                "input_tokens": 5, "cache_read_input_tokens": tokens, "output_tokens": 4}}),
            GEMINI_ROUTE: lambda text, _tokens: json.dumps({"status": "SUCCESS", "response": text, "usage": {
                "input_tokens": 5, "cache_read_tokens": tokens, "output_tokens": 4, "thinking_tokens": 3,
                "total_tokens": tokens + 12}})}
        for route, reply in replies.items():
            with self.subTest(route=route):
                vendor = StandInVendor()
                install = ROUTE_STAND_INS[route][1]

                def install_cached(stack, stand_in, install=install, reply=reply):
                    install(stack, stand_in)
                    stand_in.reply = reply

                with patch.dict(ROUTE_STAND_INS, {route: (REPORTED, install_cached)}):
                    result, _vendor = self.send(route, LONG_PROMPT, vendor=vendor)
                self.assertEqual((result["in_tok"], result["prompt_consumption"]), (tokens + 5, VERIFIED))

    def test_a_zero_vendor_count_is_not_verifiable(self):
        for route in routes_with_basis(REPORTED):
            with self.subTest(route=route):
                vendor = StandInVendor(reported_tokens=2 if route == CLAUDE_ROUTE else 0)
                patched = contextlib.nullcontext()
                if route == CLAUDE_ROUTE:              # its reply builder adds a fixed two fresh tokens
                    empty_usage = program_route(subscription_exec, lambda text, _tokens: json.dumps(
                        {"result": text, "usage": {"input_tokens": 0, "output_tokens": 0}}))
                    patched = patch.dict(ROUTE_STAND_INS, {route: (REPORTED, empty_usage)})
                with patched:
                    result, _vendor = self.send(route, LONG_PROMPT, vendor=vendor)
                self.assertEqual((result["error"], result["prompt_consumption"]), (None, UNVERIFIABLE))
                self.assertNotEqual(result["in_tok_basis"], REPORTED)

    def test_calibrated_factor_only_lowers_the_smallest_accepted_count(self):
        counted = provider_tokens.count_text(LONG_PROMPT)
        for factor, share, verdict in ((2.0, 0.8, VERIFIED), (0.5, 0.4, VERIFIED), (0.5, 0.3, CUT)):
            with self.subTest(factor=factor, share=share), patch.object(
                    provider_tokens, "factor", return_value=(factor, {})):
                forget_learned_ceilings()
                vendor = StandInVendor(reported_tokens=int(counted * share))
                result, _vendor = self.send(GEMINI_ROUTE, LONG_PROMPT, vendor=vendor)
                self.assertEqual(result["prompt_consumption"], verdict)

    def test_without_a_tokenizer_nothing_is_proved(self):
        with patch.object(provider_tokens, "_encoder_for", return_value=(None, False)):
            result, _vendor = self.send(GEMINI_ROUTE, LONG_PROMPT, vendor=StandInVendor(reported_tokens=5))
        self.assertEqual((result["text"], result["prompt_consumption"]), (END_MARKER, UNVERIFIABLE))

    def test_tolerance_setting_moves_the_smallest_accepted_count(self):
        reported = int(provider_tokens.count_text(LONG_PROMPT) * 0.5)
        for tolerance, verdict in ((0.6, VERIFIED), (0.4, CUT)):
            with self.subTest(tolerance=tolerance), patch.dict(
                    os.environ, {"SPENDGUARD_LANE_PROMPT_CONSUMPTION_TOLERANCE": str(tolerance)}):
                forget_learned_ceilings()
                result, _vendor = self.send(GEMINI_ROUTE, LONG_PROMPT, vendor=StandInVendor(reported_tokens=reported))
                self.assertEqual(result["prompt_consumption"], verdict)

    def test_verdict_is_the_same_on_every_surface(self):
        def programmatic(model, prompt):
            return vendor_call.call(*model.split(":", 1), prompt, deadline_s=150, no_metered_fallback=True).as_row()

        def ask_document(model, prompt):
            document = crossllm.ask(prompt, vendors=[model], preflight=False, refuse_billed=True).as_dict()
            entries = [entry for value in document.values() if isinstance(value, list) for entry in value
                       if isinstance(entry, dict) and "prompt_consumption" in entry]
            return entries[0]

        def mcp_delegate(model, prompt):
            lane = {name: lane for lane, name in LANE_MODELS.items()}[model]
            with patch.object(lane_balance, "lane_utilization", return_value={"lanes": []}), patch.object(
                    config, "_cfg_get", side_effect=self.configured_lane_model(lane, model)):
                return lane_balance.delegate(prompt, lanes=[lane], refuse_billed=True)

        for surface in (programmatic, ask_document, mcp_delegate):
            for route, basis, verdict in ((GEMINI_ROUTE, REPORTED, VERIFIED), (CODEX_ROUTE, ESTIMATED, UNVERIFIABLE)):
                with self.subTest(surface=surface.__name__, route=route):
                    result, _vendor = self.send(route, LONG_PROMPT, call=surface)
                    self.assertEqual((result["in_tok_basis"], result["prompt_consumption"]), (basis, verdict))
        for surface in (programmatic, ask_document):
            with self.subTest(surface=surface.__name__, cut=True):
                forget_learned_ceilings()
                result, _vendor = self.send(GEMINI_ROUTE, LONG_PROMPT, vendor=cutting_vendor(), call=surface)
                self.assertEqual((result["prompt_consumption"], result["kind"]), (CUT, "payload_rejected"))
                self.assertIn("characters sent", result["error"])
        with self.subTest(surface="mcp_delegate", cut=True):
            forget_learned_ceilings()
            result, _vendor = self.send(GEMINI_ROUTE, LONG_PROMPT, vendor=cutting_vendor(), call=mcp_delegate)
            self.assertEqual([failure["prompt_consumption"] for failure in result["failures"]], [CUT])
            self.assertIn("characters sent", result["error"])

    def test_ledger_readers_return_the_consumption_fields(self):
        earlier = {row["id"] for row in read_recent_calls()}
        self.send(GEMINI_ROUTE, "word")
        [newest] = [row for row in read_recent_calls() if row["id"] not in earlier]
        for reader, row in (("recent calls", newest), ("one event", read_ledger_event(newest["id"], table="calls"))):
            with self.subTest(reader=reader):
                self.assertEqual((row["in_tok_basis"], row["prompt_consumption"]), (REPORTED, VERIFIED))

    def test_ledger_reader_accepts_a_ledger_from_before_the_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = os.path.join(directory, "before-upgrade.db")
            recorded_then = [column for column in RECENT_CALL_READ_COLUMNS
                             if column not in ("in_tok_basis", "prompt_consumption")]
            with contextlib.closing(sqlite3.connect(ledger)) as connection:
                connection.execute(f"CREATE TABLE calls ({', '.join(recorded_then)})")
                connection.execute("INSERT INTO calls (id, ts, model) VALUES (1, '2026-01-01T00:00:00+00:00', 'm')")
                connection.commit()
            row = read_recent_calls(path=ledger)[0]
            self.assertEqual((row["model"], row["in_tok_basis"], row["prompt_consumption"]), ("m", None, None))

    def test_cut_is_not_retried_and_its_error_survives_the_default_policy(self):
        forget_learned_ceilings()
        result, vendor = self.send(GEMINI_ROUTE, LONG_PROMPT, vendor=cutting_vendor(), call=lambda model, prompt:
                                   vendor_call.call(*model.split(":", 1), prompt, deadline_s=150))
        self.assertEqual((result.kind, result.attempts, len(vendor.received)), ("payload_rejected", 1, 1))
        self.assertIn("characters sent", result.error)

    @staticmethod
    def configured_lane_model(lane, model):
        original = config._cfg_get

        def configured(section, name, default=None):
            if (section, name) == ("advisor", "lane_models"):
                return {lane: model.split(":", 1)[1]}
            return original(section, name, default)
        return configured


if __name__ == "__main__":
    unittest.main()
