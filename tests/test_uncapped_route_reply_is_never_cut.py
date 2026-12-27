"""A finished reply from a plan route reaches the caller whole, however long it is.

Most plan routes take no output limit, and several only estimate the reply size from its characters. A live Grok reply
finished normally and was still reported as "truncated at 32000 tokens" with its text dropped, because the estimate was
compared with a default limit that was never sent. A reply is cut off only when the vendor says so, or when it reached a
limit that the route really sent.

Offline: the plan route is a stand-in; the real call path from adapters.call down to the route is used."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-uncapped-route-reply-")
import io
import json
import os
import sys
from unittest.mock import patch

from spendguard.generate.execution import adapters, zai_exec
from spendguard.manage.admission import plan_admission
from spendguard.store.configuration import config

CHARACTERS_PER_ESTIMATED_TOKEN = 4
LONG_REPLY = "x" * (adapters.TOKEN_FLOOR * 2 * CHARACTERS_PER_ESTIMATED_TOKEN)
PLAN_MODEL = "xai:grok-4.7"
fails = []


def check(name, condition):
    print(("  [OK] " if condition else "  [FAIL] ") + name)
    if not condition:
        fails.append(name)


def call_through_plan_route(**route_facts):
    """Call the plan model through a stand-in route that returns LONG_REPLY; return the result and the call count."""
    sent = []

    class StandInRoute:
        TIMEOUT_S = 300

        @staticmethod
        def run_prompt(prompt, system=None, model=None, timeout=None, **_options):
            sent.append(prompt)
            return {"text": LONG_REPLY, "in_tok": 5, "latency": 0.01, "error": None,
                    "out_tok": len(LONG_REPLY) // CHARACTERS_PER_ESTIMATED_TOKEN, **route_facts}

    with patch.object(adapters, "_lane_for", lambda provider: ("grok", StandInRoute)), \
         patch.object(plan_admission, "_ready", return_value=True), patch.dict(os.environ):
        os.environ.pop(config.CLI_TEST_OFFLINE_ENVIRONMENT_KEY, None)
        return adapters._call_guarded(PLAN_MODEL, "count for a long time", sig="long-count"), len(sent)


def test_reply_without_a_sent_limit_is_whole():
    result, sent = call_through_plan_route()
    check("a long reply from a route without a limit is returned whole", result.get("text") == LONG_REPLY)
    check("...it is not an error and not cut off", not result.get("error") and result.get("truncated") is False)
    check("...and the route was asked once", sent == 1)


def test_reply_the_vendor_cut_is_still_refused():
    result, _ = call_through_plan_route(finish_reason="max_tokens")
    check("a reply the vendor says it cut is not returned as an answer",
          result.get("text") is None and result.get("truncated") is True)


def test_reply_that_reached_a_sent_limit_is_still_refused():
    result, _ = call_through_plan_route(output_limit_sent=len(LONG_REPLY) // CHARACTERS_PER_ESTIMATED_TOKEN)
    check("a reply that reached the limit the route sent is not returned as an answer",
          result.get("text") is None and result.get("truncated") is True)


def test_zai_route_reports_the_limit_it_sent_and_why_it_stopped():
    bodies = []

    def answer(request, **_options):
        bodies.append(json.loads(request.data))
        return io.BytesIO(json.dumps({
            "content": [{"type": "text", "text": "partial"}], "stop_reason": "max_tokens",
            "usage": {"input_tokens": 5, "output_tokens": 7}}).encode("utf-8"))

    with patch.object(zai_exec, "_key", return_value="stand-in"), \
         patch.object(zai_exec, "_open_zai_url", side_effect=answer):
        result = zai_exec.run_prompt("hi", model="glm-5.3", max_tokens=4321)
    check("the Z.ai route sends its limit", [body["max_tokens"] for body in bodies] == [4321])
    check("...reports that limit " + json.dumps({k: v for k, v in result.items() if k != "text"}, default=str)[:200],
          result.get("output_limit_sent") == 4321)
    check("...and reports the vendor's stop reason", result.get("finish_reason") == "max_tokens")


if __name__ == "__main__":
    test_reply_without_a_sent_limit_is_whole()
    test_reply_the_vendor_cut_is_still_refused()
    test_reply_that_reached_a_sent_limit_is_still_refused()
    test_zai_route_reports_the_limit_it_sent_and_why_it_stopped()
    print(f"\n{'[FAIL]' if fails else 'OK'} test_uncapped_route_reply_is_never_cut: {len(fails)} failure(s)")
    sys.exit(1 if fails else 0)
