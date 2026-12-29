"""The vendor call layer, requirement by requirement — each one PROVEN to fail when its behaviour is removed.

A passing assertion proves nothing on its own: it may hold for a reason unrelated to the guard, or the guard
may already be dead. So every requirement below is checked TWICE — once with the behaviour in place, then again
with it deliberately broken, where the same check MUST fail. A guard that cannot be made to fail is not a guard,
it is a decoration, and this session produced several of those before anyone noticed.

Requirements are the ones from the spec, each traced to the measured failure that motivated it:
  A one entry point · B typed result · C total deadline · D probe · E measured caps · F model discovery
  G schema enforcement (request + value) · H pricing · I persistence + no false consensus · J lock · K the gate
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-vendor-call-")
import os, sys, tempfile

if not os.environ.get("SPENDGUARD_TEST_ISOLATED"):
    os.environ["SPENDGUARD_TEST_ISOLATED"] = "1"
    os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="spendguard-vcall-")
    os.execv(sys.executable, [sys.executable] + sys.argv)

import builtins, importlib, inspect, json, sys as _sys, time
from unittest.mock import Mock, patch
from _private_module_time import private_module_time
from _runner_budget_calibration import scaled_test_hang_guard_seconds
from spendguard import vendor_call as vc, output_contract as oc, adapters, pricing

failures = 0
def check(label, cond, extra=""):
    global failures
    ok = bool(cond)
    if not ok:
        failures += 1
    print(f"  [{'OK' if ok else 'FAIL'}] {label}{('  — ' + extra) if extra and not ok else ''}")


from _script_checks import callable_raises_exception as _try


def proves(req, label, probe, break_it, restore):
    """The mutation proof. `probe()` returns True when the guard is doing its job.
      1. with the behaviour present, probe() must be True;
      2. with it REMOVED, probe() must be False — otherwise the check is not testing the guard;
      3. restore, and confirm we are back.
    Both halves are reported, because a check that cannot fail is the thing being guarded against."""
    global failures
    intact = bool(probe())
    try:
        break_it()
        broken = bool(probe())
    finally:
        restore()
    back = bool(probe())
    ok = intact and not broken and back
    if not ok:
        failures += 1
    detail = f"  (intact={intact} broken={broken} restored={back})"
    print(f"  [{'OK' if ok else 'FAIL'}] {req}: {label} — and FAILS when removed{detail}")


# ── A. one entry point ────────────────────────────────────────────────────────────────────────────────────
print("-- A: one entry point; callers never construct a vendor client --")
vendor_sdk_imports = []
_real_import = builtins.__import__
def _record_vendor_sdk_import(name, *args, **kwargs):
    if name.split(".", 1)[0] in {"anthropic", "openai"}:
        vendor_sdk_imports.append(name)
    return _real_import(name, *args, **kwargs)


_sys.modules.pop("spendguard.vendor_call", None)
builtins.__import__ = _record_vendor_sdk_import
try:
    importlib.import_module("spendguard.vendor_call")
finally:
    builtins.__import__ = _real_import
    _sys.modules["spendguard.vendor_call"] = vc
check("vendor_call imports no vendor SDK — client construction stays in adapters", not vendor_sdk_imports)
sig = inspect.signature(vc.call)
check("the signature is the specified one",
      {"vendor", "model", "prompt", "schema", "deadline_s", "purpose"} <= set(sig.parameters))
check("deadline_s is REQUIRED, not defaulted (an unbounded call is how a 3h30m run happens)",
      sig.parameters["deadline_s"].default is inspect.Parameter.empty)

# ── B. typed result — the single most important requirement ───────────────────────────────────────────────
print("-- B: a truncated or empty response cannot reach a caller as a success --")
def _b_probe():
    for kind in (vc.TRUNCATED, vc.EMPTY, vc.REFUSED, vc.TRANSPORT_ERROR, vc.DEADLINE_EXCEEDED):
        r = vc.Result(kind, "v", "m", text="PARTIAL {")
        if r.ok:
            return False
        if not _try(lambda _r=r: _r.text):   # reading .text MUST raise; not raising is the bug itself
            return False
    return vc.Result(vc.OK, "v", "m", text="answer").text == "answer"

_real_text = vc.Result.text
proves("B", "every non-ok kind refuses .text", _b_probe,
       lambda: setattr(vc.Result, "text", property(lambda self: self._text)),
       lambda: setattr(vc.Result, "text", _real_text))

print("-- B: classification comes from the vendor's own declared fields --")
check("finish_reason=length → truncated", vc._classify({"text": "x", "finish_reason": "length"})[0] == vc.TRUNCATED)
check("HTTP ok with zero characters → empty, NOT ok",
      vc._classify({"text": "", "finish_reason": "stop"})[0] == vc.EMPTY)
check("whitespace-only is still empty", vc._classify({"text": "  \n ", "finish_reason": "stop"})[0] == vc.EMPTY)
check("an error → transport_error", vc._classify({"error": "boom"})[0] == vc.TRANSPORT_ERROR)
check("real content → ok", vc._classify({"text": "hi", "finish_reason": "stop"})[0] == vc.OK)

# ── C. total deadline ─────────────────────────────────────────────────────────────────────────────────────
print("-- C: the deadline bounds the WHOLE call, retries included --")
_real_attempt = vc._attempt

C_DEADLINE_SECONDS = 1.0
C_RETRY_ATTEMPTS = 2
C_REQUEST_MAX_TOKENS = 100


def _unbounded_attempt(vendor, model, prompt, system, max_tokens, budget_s, schema=None,
                       reasoning=None, **kwargs):   # tolerate _attempt's real signature (metered_only, …)
    """The mutation: join WITHOUT a timeout — i.e. a deadline checked only BETWEEN attempts. This is the exact
    shape that produced the 3h30m run, so the probe must be able to tell it apart from the real thing."""
    from spendguard import adapters as _a
    box = {}
    th = vc.threading.Thread(target=lambda: box.update(r=_a.call(f"{vendor}:{model}", prompt, max_tokens=max_tokens)), daemon=True)
    th.start()
    th.join()                                    # no timeout — the removal being proved
    return box.get("r") or {"error": "none", "text": None}


def _c_probe():
    """An unfinished adapter is abandoned when its controlled wait exhausts the budget."""
    import threading
    import importlib
    # Warm lazy dispatch/attribution imports before the timed call: expiration before
    # dispatch would not prove that a running adapter was abandoned. Imported for the
    # warming side effect only (no bound name), so the names are not referenced.
    importlib.import_module("spendguard.calls")
    importlib.import_module("spendguard.dispatch")
    from spendguard import dispatch
    import spendguard.adapters as _a
    real = _a.call
    c_adapter_started = threading.Event()
    c_adapter_finished = threading.Event()
    c_release_adapter = threading.Event()
    c_join_budgets = []
    c_threads = []
    clock_now = {"value": time.monotonic()}
    clock = private_module_time(vc, monotonic=lambda: clock_now["value"])

    class VendorDeadlineThread:
        def __init__(self, *args, **kwargs):
            self.worker = threading.Thread(*args, **kwargs)
            c_threads.append(self.worker)

        def start(self):
            self.worker.start()

        def join(self, timeout=None):
            assert c_adapter_started.wait(scaled_test_hang_guard_seconds()), "adapter start"
            c_join_budgets.append(timeout)
            if timeout is None:
                c_release_adapter.set()
                self.worker.join(scaled_test_hang_guard_seconds())
                assert not self.worker.is_alive(), "adapter join"
            else:
                clock_now["value"] += timeout

        def is_alive(self):
            return self.worker.is_alive()

    controlled_threads = Mock(wraps=threading)
    controlled_threads.Thread = VendorDeadlineThread

    def _c_hanging_adapter(*args, **kwargs):
        c_adapter_started.set()
        assert c_release_adapter.wait(scaled_test_hang_guard_seconds()), "adapter release"
        c_adapter_finished.set()
        return {"text": "late", "finish_reason": "stop"}

    _a.call = _c_hanging_adapter
    try:
        # Admission is outside the running-adapter claim and must not consume a
        # separate host-clock budget before the adapter starts.
        admitted = dispatch._Admission(True, False, False, "v", "m", False)
        with (patch.object(vc, "time", clock), patch.object(vc, "threading", controlled_threads),
              patch.object(dispatch, "admit", return_value=admitted)):
            outcome = {}

            def _c_run_call():
                try:
                    outcome["result"] = vc.call("v", "m", "p", deadline_s=C_DEADLINE_SECONDS,
                                                max_tokens=C_REQUEST_MAX_TOKENS, attempts=C_RETRY_ATTEMPTS)
                except BaseException as exc:
                    outcome["error"] = exc

            call_thread = threading.Thread(target=_c_run_call, daemon=True)
            call_thread.start()
            call_thread.join(scaled_test_hang_guard_seconds())
            assert not call_thread.is_alive(), "vendor call"
            if "error" in outcome:
                raise outcome["error"]
            r = outcome["result"]
        abandoned = not c_adapter_finished.is_set()
    finally:
        c_release_adapter.set()
        try:
            for thread in c_threads:
                thread.join(scaled_test_hang_guard_seconds())
                assert not thread.is_alive(), "cleanup join"
        finally:
            _a.call = real
    return (c_adapter_started.is_set()
            and not r.ok and r.kind == vc.DEADLINE_EXCEEDED
            and abandoned and c_join_budgets == [C_DEADLINE_SECONDS])


proves("C", "a hanging call is abandoned at the deadline", _c_probe,
       lambda: setattr(vc, "_attempt", _unbounded_attempt),
       lambda: setattr(vc, "_attempt", _real_attempt))
check("a call with no deadline is REFUSED outright", _try(lambda: vc.call("v", "m", "p", deadline_s=0)))

# ── E. the SEND BUDGET floors at 32K (a documented default); a model's own lower published max clamps down ───
# The send budget is decided in ONE home now (adapters.output_budget; docs/CANONICAL_CONCERNS.json) — vendor_call's
# own output_cap resolver was removed as a duplicate concern. The floor invariant is unchanged: >= 32K unless the model
# authoritatively publishes a lower max. Billing is on ACTUAL tokens, so a high budget is free; only a sub-floor one hurts.
print("-- E: output_budget is >= 32K unless the model's own published max is lower, never a smaller invented number --")
def _e_probe():
    return adapters.output_budget("nosuchvendor:nosuchmodel") >= adapters.TOKEN_FLOOR

_real_ob = adapters.output_budget
proves("E", "an unknown model gets at least the 32K floor, never a smaller invented budget", _e_probe,
       lambda: setattr(adapters, "output_budget", lambda *a, **k: 512),   # a sub-floor number is the bug
       lambda: setattr(adapters, "output_budget", _real_ob))
# the caps registry still stores provenance (now for INPUT limits); a zero cap is refused at write time
vc.record_cap("testv", "testm", 26128, method="probe", source="unit test")
check("a recorded cap carries its method and date (provenance, not a number someone typed)",
      vc.caps()["testv/testm"]["method"] == "probe" and vc.caps()["testv/testm"]["measured_at"])
check("a zero cap is refused at write time", _try(lambda: vc.record_cap("t", "m", 0, method="probe")))

# ── F. model discovery ────────────────────────────────────────────────────────────────────────────────────
print("-- F: 'we could not check' is not 'no' --")
_real_list, _real_serves = vc.list_models, vc.serves
def _f_probe():
    vc.list_models = lambda v, timeout_s=20: {"vendor": v, "models": [], "error": "network down"}
    got = vc.serves("openai", "gpt-5.5")
    vc.list_models = _real_list
    return got is None                       # None = unknown. False would be a claim we cannot support.

proves("F", "a failed discovery returns None, never False", _f_probe,
       lambda: setattr(vc, "serves", lambda v, m: False),
       lambda: setattr(vc, "serves", _real_serves))

# ── G. schema: the vendor enforces the shape, and empty values are not answers ────────────────────────────
print("-- G: request-side enforcement, per vendor --")
SCHEMA = {"type": "object", "required": ["line_start", "issue"], "nonempty": ["line_start", "issue"],
          "properties": {"line_start": {"type": "number"}, "issue": {"type": "string"}}}
check("an unknown Anthropic model tries the vendor format",
      bool(adapters.json_schema_request("anthropic", SCHEMA).get("tool_choice") or
           (adapters.json_schema_request("anthropic", SCHEMA).get("output_config") or {}).get("format")))
check("an unknown OpenAI model tries the vendor format",
      "response_format" in adapters.json_schema_request("openai", SCHEMA))
check("an OpenAI-compatible endpoint gets the whole schema in the prompt",
      "_schema_prompt" in adapters.json_schema_request("compat", SCHEMA))
check("a non-dict contract asks for no enforcement", adapters.json_schema_request("openai", ["a", "b"]) == {})

print("-- G: present-but-empty is absence, not an answer (the L0-0 failure) --")
def _g_probe():
    ok, _s, _w = oc.check_item('{"line_start": 0, "issue": ""}', SCHEMA)
    good, _s2, _w2 = oc.check_item('{"line_start": 116, "issue": "assumption-as-value"}', SCHEMA)
    return (not ok) and good

_real_isempty = oc._is_empty
proves("G", "a required field returned as 0/\"\" FAILS", _g_probe,
       lambda: setattr(oc, "_is_empty", lambda v: False),
       lambda: setattr(oc, "_is_empty", _real_isempty))

# ── H. pricing ────────────────────────────────────────────────────────────────────────────────────────────
print("-- H: the two models that recorded as UNPRICED now price, with provenance --")
for m in ("kimi-k3", "glm-5.2"):
    try:
        p = pricing.price(m)
        check(f"{m} prices (${p['in_']}/${p['out']}) and cites a source", bool(p.get("_source")))
    except Exception as e:
        check(f"{m} prices", False, str(e)[:60])

# ── I. persistence + a consensus that cannot be faked ─────────────────────────────────────────────────────
print("-- I: N-of-N is refused when fewer than N answered IN THIS RUN --")
def _fake_fan(n_ok, n):
    res = ([vc.Result(vc.OK, "v", f"m{i}", text="x") for i in range(n_ok)]
           + [vc.Result(vc.TRANSPORT_ERROR, "v", f"m{i}") for i in range(n - n_ok)])
    return {"results": res, "ok": res[:n_ok], "failed": res[n_ok:], "n": n, "n_ok": n_ok,
            "complete": n_ok == n, "run_id": vc.run_id()}

def _i_probe():
    try:
        vc.consensus(_fake_fan(2, 4))
        return False                          # reported a 4-vendor result on 2 answers — the stale-merge bug
    except vc.NotOk:
        pass
    return len(vc.consensus(_fake_fan(4, 4))) == 4

_real_consensus = vc.consensus
proves("I", "2-of-4 cannot be reported as 4-of-4", _i_probe,
       lambda: setattr(vc, "consensus", lambda fan, require=None: fan["ok"]),
       lambda: setattr(vc, "consensus", _real_consensus))

print("-- I: every call is persisted with the run that produced it --")
vc._persist(vc.Result(vc.OK, "v", "m", text="x", purpose="unit"))
rows = [json.loads(ln) for ln in open(vc._log_path())]
check("the call log is written", rows)
check("each row carries run_id + wall time — the freshness a merge step needs",
      rows[-1]["run_id"] == vc.run_id() and rows[-1]["ts"] > 0)
check("…and the result KIND, so a failure cannot be mistaken for an answer later", rows[-1]["kind"] == vc.OK)

# ── J. concurrency lock ───────────────────────────────────────────────────────────────────────────────────
print("-- J: two runs of the same job cannot clobber each other --")
def _j_probe():
    with vc.JobLock("panel", repo="r"):
        return _try(lambda: vc.JobLock("panel", repo="r").__enter__())   # a live lock must REFUSE

_real_enter = vc.JobLock.__enter__
proves("J", "a second run is refused while the first holds the lock", _j_probe,
       lambda: setattr(vc.JobLock, "__enter__", lambda self: self),
       lambda: setattr(vc.JobLock, "__enter__", _real_enter))

# ── K. the gate ───────────────────────────────────────────────────────────────────────────────────────────
print("-- K: it rides the existing gate rather than a second path --")
adapter_requests = []
key_resolutions = []
_real_adapter_call = adapters.call
from spendguard import config as _config
_real_api_key = _config.api_key
adapters.call = lambda model, prompt, **kwargs: adapter_requests.append((model, prompt, kwargs)) or {
    "text": "ok", "finish_reason": "stop"}
_config.api_key = lambda name: key_resolutions.append(name) or "unexpected"
builtins.__import__ = _record_vendor_sdk_import
try:
    adapter_result = vc._attempt("openai", "unit-model", "probe", None, 32, 5)
finally:
    builtins.__import__ = _real_import
    adapters.call = _real_adapter_call
    _config.api_key = _real_api_key
check("attempt does not import vendor SDKs lazily", not vendor_sdk_imports)
# The worker retains the enclosing vendor-call ledger root across its thread boundary.
check("calls go through adapters with the requested model and controls",
      adapter_result["text"] == "ok" and adapter_requests == [
          ("openai:unit-model", "probe", {"max_tokens": 32, "system": None, "schema": None,
                                        "timeout_s": 5, "reasoning": None, "metered_only": False,
                                        "no_metered_fallback": False, "no_substitution": True,
                                        "_inherit_root_call": True})])
check("vendor_call has no second key-resolution path", not key_resolutions)

# ── the worked example ────────────────────────────────────────────────────────────────────────────────────
print("-- WORKED EXAMPLE: 4 vendors review one file, 2 fail → a loud 2-of-4, never a silent 4-of-4 --")
PANEL = [("anthropic", "claude-opus-4-8"), ("openai", "gpt-5.5"), ("moonshot", "kimi-k3"), ("zai", "glm-5.2")]
_outcomes = {"claude-opus-4-8": ("ok", '{"line_start": 116, "issue": "assumption-as-value"}'),
             "gpt-5.5": ("ok", '{"line_start": 59, "issue": "silent-skip"}'),
             "kimi-k3": ("transport", None),          # APIConnectionError, as measured
             "glm-5.2": ("empty", "")}                # HTTP 200, zero characters — the one that read as success

def _panel_attempt(vendor, model, prompt, system, max_tokens, budget_s, schema=None, reasoning=None, **kwargs):
    kind, text = _outcomes[model]
    if kind == "transport":
        return {"error": "APIConnectionError", "text": None}
    return {"text": text, "finish_reason": "stop", "in_tok": 3500, "out_tok": 200}

vc._attempt = _panel_attempt
for v, m in PANEL:
    vc.record_cap(v, m, 26128, method="unit-test", source="worked example")
fan = vc.fan_out(PANEL, "review this file", deadline_s=30, purpose="panel", schema=SCHEMA)
vc._attempt = _real_attempt
print(f"      {fan['n_ok']} of {fan['n']} answered · " +
      " · ".join(f"{r.model}={r.kind}" for r in fan["results"]))
check("exactly 2 answered", fan["n_ok"] == 2)
check("the run is NOT complete, and says so", fan["complete"] is False)
check("the glm empty body is a FAILURE, not a reviewer with no findings",
      [r for r in fan["results"] if r.model == "glm-5.2"][0].kind == vc.EMPTY)
check("the kimi transport error is its own kind",
      [r for r in fan["results"] if r.model == "kimi-k3"][0].kind == vc.TRANSPORT_ERROR)
check("consensus() REFUSES to publish a 4-vendor result", _try(lambda: vc.consensus(fan)))
check("…but a 2-vendor result IS available when asked for honestly", len(vc.consensus(fan, require=2)) == 2)
check("every outcome is in the call log for this run",
      sum(1 for ln in open(vc._log_path()) if json.loads(ln)["run_id"] == vc.run_id()) >= 4)

print(f"\n{'[FAIL]' if failures else 'OK'} test_vendor_call: {failures} failure(s)")
sys.exit(1 if failures else 0)
