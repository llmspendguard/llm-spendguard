"""Both token controls run on EVERY call, not on the ones whose author remembered them.

(Named short on purpose: a test file whose stem is  plus exactly 35 characters matches the shape of a
Lob API key, and CI's secret scanner flags it. See test_ci_pins.py — this file's first name did exactly that.)

WHY. Truncation produced wrong answers here repeatedly, and every time the machinery to stop it already
existed and was not on the path:
  · bulkgate.is_truncated — "a fact, not a guess" — had no caller outside its own module
  · bulkgate.maxtokens — learns the p99 output length per call-class — no judging script used it
  · adapters' `finish_reason` — DECLARED in the result dict, documented as how callers detect a cut reply,
    and assigned by no provider branch, so it was None on every response ever returned
  · vendor_call.input_limit — one caller, and it was a probe script

The first fix put the logic in a SIBLING function (`call_complete`) that callers opted into. Within the hour
1 of 9 judging scripts used it, and a name-review re-run reported 40 of 79 groups "UNREVIEWED" that were
really just truncated. Opt-in safety is absent exactly when it matters. So both controls now live inside
`adapters.call` — the one function every LLM call in this package and every probe already goes through —
and this file fails if either of them can be bypassed.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-token-controls-on-every-call-")
import os
import sys
import tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-token-controls-")
    os.execv(sys.executable, [sys.executable] + sys.argv)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

failures = []


def check(label, ok, extra=""):
    print(f"  [{'OK' if ok else 'FAIL'}] {label}" + (f"  {extra}" if extra and not ok else ""))
    if not ok:
        failures.append(label)


from spendguard import adapters                                                        # noqa: E402

print("-- the guards are on the DEFAULT path, not an opt-in sibling --")
_route_seen = []
_orig_guard, _orig_once = adapters._call_guarded, adapters._call_once
adapters._call_guarded = lambda *a, **k: (_route_seen.append("guard") or {"text": "guarded"})
adapters._call_once = lambda *a, **k: (_route_seen.append("raw") or {"text": "raw"})
try:
    _default_result = adapters.call("fake:route-probe", "payload")
    _unguarded_result = adapters.call("fake:route-probe", "payload", max_tokens=8, _no_guard=True)
finally:
    adapters._call_guarded, adapters._call_once = _orig_guard, _orig_once
check("adapters.call routes through the guard by default",
      _default_result.get("text") == "guarded" and _route_seen[0] == "guard", str(_route_seen))
check("...and only skips it when explicitly told to",
      _unguarded_result.get("text") == "raw" and _route_seen[-1] == "raw", str(_route_seen))
check("call_complete is the SAME object, not a second way to call",
      adapters.call_complete is adapters.call)

# The OUTPUT and INPUT guards live INSIDE _call_guarded (not an opt-in sibling). Their BEHAVIOUR is proven below rather
# than by fragile source-substring checks; the one structural invariant worth pinning is that the input guard runs
# BEFORE the request is sent.
_order = []
_orig_once, _orig_fits = adapters._call_once, adapters._input_fits
adapters._input_fits = lambda *a, **k: (_order.append("input") or (True, "fits"))
adapters._call_once = lambda *a, **k: (_order.append("send") or {
    "provider": "fake", "model": "order-probe", "text": "ok", "in_tok": 1, "out_tok": 1,
    "latency": 0.0, "cost": 0.0, "finish_reason": "stop", "error": None})
try:
    adapters._call_guarded("fake:order-probe", "payload")
finally:
    adapters._call_once, adapters._input_fits = _orig_once, _orig_fits
check("the INPUT guard runs before anything is sent", _order[:2] == ["input", "send"], str(_order))

print("\n-- truncation cannot be read as a short answer; the caller's cap is IGNORED (offline, no network) --")
_calls = {"n": 0, "budgets": []}


def always_truncated_token_control_response(model, prompt, max_tokens=512, **kw):
    """A provider that always hits the cap — the shape that produced every silent wrong answer."""
    _calls["n"] += 1
    _calls["budgets"].append(max_tokens)
    return {"provider": "fake", "model": model, "text": "{\"partial\": tru", "in_tok": 10,
            "out_tok": max_tokens, "latency": 0.0, "cost": 0.0, "finish_reason": "length", "error": None}


_orig_once, _orig_fits = adapters._call_once, adapters._input_fits
adapters._call_once = always_truncated_token_control_response
adapters._input_fits = lambda *a, **k: (True, "stubbed")
try:
    _ceil = adapters.output_budget("fake-model")
    r = adapters.call("fake-model", "anything", max_tokens=16)
    check("the caller's max_tokens=16 is IGNORED — spendguard sends the ceiling budget",
          _calls["budgets"] and _calls["budgets"][0] == _ceil, str(_calls["budgets"]))
    check("a persistently truncated reply is flagged", r.get("truncated") is True)
    check("...its cut body is NOT returned", r.get("text") is None)
    check("...and it carries an error rather than looking successful", bool(r.get("error")))
    check("...in ONE attempt — the call STARTS at the ceiling, so there is no larger budget to grow into",
          _calls["n"] == 1, f"made {_calls['n']} call(s)")

    # A reply that FITS must pass through untouched — a guard that mangles good answers is worse than none.
    def _fake_ok(model, prompt, max_tokens=512, **kw):
        return {"provider": "fake", "model": model, "text": "ok", "in_tok": 10, "out_tok": 2,
                "latency": 0.0, "cost": 0.0, "finish_reason": "stop", "error": None}
    adapters._call_once = _fake_ok
    r2 = adapters.call("fake-model", "anything", max_tokens=16)
    check("a complete reply passes through", r2.get("text") == "ok" and r2.get("truncated") is False)
finally:
    adapters._call_once, adapters._input_fits = _orig_once, _orig_fits

print("\n-- the input guard blocks BEFORE the request, and reads the right unit --")
from spendguard import vendor_call                                                     # noqa: E402
recorded_character_limit = 20
vendor_call.record_input_limit("fake", "fake-model", recorded_character_limit, "test", source="guard")
ok, why = adapters._input_fits("fake:fake-model", "x" * 500, None)
check("an oversized payload is refused", ok is False, why)
boundary_ok, _ = adapters._input_fits("fake:fake-model", "x" * (recorded_character_limit - 1), None)
boundary_over, _ = adapters._input_fits("fake:fake-model", "x" * recorded_character_limit, None)
check("...measured in CHARS, the unit record_input_limit stores", boundary_ok is True and boundary_over is False)
ok2, why2 = adapters._input_fits("fake:fake-model", "hi", None)
check("a payload within the limit passes", ok2 is True, why2)
ok3, why3 = adapters._input_fits("fake:no-limit-recorded", "x" * 5000, None)
check("a model with NEITHER a window NOR a measured ceiling passes (unmeasured is not unlimited, but not a block)",
      ok3 is True, why3)
check("...and returns a non-empty reason rather than passing silently", bool((why3 or "").strip()))

# THE BUG THIS TEST WAS WRITTEN AFTER: input_limit returns the whole RECORD, `int(record)` raised TypeError,
# and the except reported "check unavailable" and PASSED — the guard silently checked nothing.
vendor_call.record_input_limit("fake", "limit-change-probe", 200, "test", source="guard")
small_limit_ok, _ = adapters._input_fits("fake:limit-change-probe", "x" * 500, None)
vendor_call.record_input_limit("fake", "limit-change-probe", 1000, "test", source="guard")
large_limit_ok, _ = adapters._input_fits("fake:limit-change-probe", "x" * 500, None)
check("the record's max_chars changes the fit verdict", small_limit_ok is False and large_limit_ok is True)

_warnings = []
_orig_input_limit, _orig_warn = vendor_call.input_limit, adapters.config.warn_once
vendor_call.input_limit = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("probe failure"))
adapters.config.warn_once = _warnings.append
try:
    warning_path_ok, warning_detail = adapters._input_fits("fake:warning-probe", "payload", None)
finally:
    vendor_call.input_limit, adapters.config.warn_once = _orig_input_limit, _orig_warn
check("a failing input check WARNS instead of passing silently",
      warning_path_ok is True and len(_warnings) == 1, warning_detail)

print("\n-- INPUT is bounded by the model's WINDOW (pricing.max_input_tokens), the real per-model max --")
from spendguard import pricing                                                         # noqa: E402
_orig_win = pricing.max_input_tokens
try:
    pricing.max_input_tokens = lambda m: 1000              # pretend THIS model's input window is 1000 tokens
    okA, _a = adapters._input_fits("fake:windowed", "hi", None)
    check("a small input fits the window", okA is True, _a)
    okB, _b = adapters._input_fits("fake:windowed", "word " * 4000, None)   # ~4000 tokens, far over 1000
    check("an input OVER the model's window is REFUSED", okB is False, _b)
    # THE SAME payload passes once the window is large enough — proving the WINDOW is what bound it, not the text.
    pricing.max_input_tokens = lambda m: 1_000_000
    okC, _c = adapters._input_fits("fake:windowed", "word " * 4000, None)
    check("...and the IDENTICAL payload PASSES under a large window (the window is the bound, nothing else)", okC is True, _c)
    check("the input guard consults the model's WINDOW, not only a measured char ceiling",
          okB is False and okC is True)
finally:
    pricing.max_input_tokens = _orig_win

print("\n-- INPUT and OUTPUT are INDEPENDENT: input size does NOT change the output budget --")
_seen_budget = []


def _capture_budget(model, prompt, max_tokens=512, **kw):
    _seen_budget.append(max_tokens)
    return {"provider": "fake", "model": model, "text": "ok", "in_tok": 10, "out_tok": 2,
            "latency": 0.0, "cost": 0.0, "finish_reason": "stop", "error": None}


_o_once2, _o_win2 = adapters._call_once, pricing.max_input_tokens
try:
    adapters._call_once = _capture_budget
    pricing.max_input_tokens = lambda m: 10_000_000       # window huge -> BOTH inputs fit, so both calls are sent
    adapters.call("fake:indep", "hi", max_tokens=1000)                      # tiny input
    adapters.call("fake:indep", "word " * 5000, max_tokens=1000)           # ~5000-token input, still well within the window
    check("both fitting inputs were sent (neither was refused)", len(_seen_budget) == 2, str(_seen_budget))
    check("the OUTPUT budget is IDENTICAL regardless of INPUT size — the axes do not couple",
          len(_seen_budget) == 2 and _seen_budget[0] == _seen_budget[1], str(_seen_budget))
finally:
    adapters._call_once, pricing.max_input_tokens = _o_once2, _o_win2

print(f"\n{'[FAIL]' if failures else 'OK'} test_token_controls_on_every_call: {len(failures)} failure(s)")
sys.exit(1 if failures else 0)
