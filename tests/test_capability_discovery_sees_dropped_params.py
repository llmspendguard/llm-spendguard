"""Discovery must see a typed rejection or a dropped parameter.

WHY THIS GUARD EXISTS. A previous fallback dropped a rejected `reasoning_effort` and retried. That made the
first capability probe report that ALL FOUR vendors supported ALL SIX effort tiers,
including anthropic (whose request shape has no such parameter at all) and z.ai (which had rejected `auto`
in a direct test minutes earlier). The probe was measuring "did the call eventually work", not "was the
value accepted".

An admitted rejection now returns its typed parameter without retrying. Discovery also recognizes recorded
drops from compatible results, so a capability nobody can exercise is never reported as present.

Ground truth after the fix, all probed and none hardcoded:
    anthropic   n/a — the anthropic request shape carries no reasoning_effort
    gpt-5.5     none,minimal,low,medium,high,auto
    kimi-k3     none,minimal,low,medium,high,auto
    glm-5.2     none,minimal,low,medium,high        (auto REJECTED)
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-capability-discovery-sees-dropped-params-")
from _script_checks import require_script_core_sdk_packages

TEST_CAPABILITY_DISCOVERY_SEES_DROPPED_PARAMS_CORE_SDK_PACKAGES = ('openai',)
require_script_core_sdk_packages(TEST_CAPABILITY_DISCOVERY_SEES_DROPPED_PARAMS_CORE_SDK_PACKAGES)

import os
import sys

# FAKE keys so the probe reaches the MOCKED OpenAI client. config.api_key checks os.environ FIRST, then ./.env —
# so a dev checkout (with a gitignored ./.env) supplies a real key and this passes, while CI (no ./.env, harness
# strips os.environ) hits the no-key guard BEFORE the mock (requests=0, "no key"). The HTTP is mocked here, so a
# fake key is never used for a real call — it only clears the guard. (Harness contract: a test that needs a key
# sets its own fake one.)
for _k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "MOONSHOT_API_KEY", "ZAI_API_KEY", "DASHSCOPE_API_KEY",
           "DEEPSEEK_API_KEY", "GEMINI_API_KEY"):
    os.environ[_k] = "sk-test-fake-not-real"

from spendguard import adapters, vendor_call as vc     # noqa: E402 — after the fake-key setup above

failures = 0


def check(label, ok, extra=""):
    global failures
    if not ok:
        failures += 1
    print(f"  [{'OK' if ok else 'FAIL'}] {label}" + (f"  — {extra}" if not ok and extra else ""))


def test_a_typed_rejection_is_reported_on_the_result():
    """DRIVE IT, DON'T GREP IT.

    This read adapters._call_once's SOURCE and looked for the substring `pop("reasoning_effort"`. That is a
    test of how the fix is spelled, not of what it does: the retry was later rewritten to pop through a
    variable, and this failed while the behaviour was intact and better. It would equally have PASSED on
    code that popped the parameter and then forgot to record it — the string is there either way.

    So: stand up an endpoint that refuses the parameter, make the call, and read the result."""
    import types

    seen = []

    class _Refuses:
        """Rejects reasoning_effort once, the way a real endpoint does — with a typed `param`."""

        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    seen.append(dict(kw))
                    if "reasoning_effort" in kw:
                        e = Exception("400 unsupported value")
                        e.body = {"error": {"param": "reasoning_effort", "message": "unsupported"}}
                        raise e
                    return types.SimpleNamespace(
                        choices=[types.SimpleNamespace(
                            message=types.SimpleNamespace(content="ok"), finish_reason="stop")],
                        usage=types.SimpleNamespace(prompt_tokens=5, completion_tokens=2))

        def __init__(self, **kw):
            pass

    import openai as _openai_mod
    _orig = _openai_mod.OpenAI
    _openai_mod.OpenAI = _Refuses
    try:
        r = adapters.call("gpt-5.5", "hello", max_tokens=64, reasoning="high", sig="test:dropped-param")
    finally:
        _openai_mod.OpenAI = _orig

    check("the provider's typed rejection is returned",
          r.get("error") and r.get("rejected_param") == "reasoning_effort", str(r))
    check("an admitted rejection does not cause a second provider call",
          len(seen) == 1,
          f"requests={len(seen)} last={ {k: v for k, v in (seen[-1] if seen else {}).items() if k != 'messages'} }")


def test_discovery_counts_a_drop_as_a_rejection():
    original_call, original_write = adapters.call, vc._write_efforts
    adapters.call = lambda *args, **kwargs: {"error": None, "dropped": ["reasoning_effort"], "text": "ok"}
    vc._write_efforts = lambda *args, **kwargs: None
    try:
        measured = vc.discover_efforts("openai", "drop-probe", refresh=True)
    finally:
        adapters.call, vc._write_efforts = original_call, original_write
    check("a dropped reasoning_effort is rejected rather than accepted",
          bool(measured.get("rejected")) and not measured.get("accepted"), str(measured))


def test_discovery_counts_typed_rejection_without_retry():
    original_call, original_write = adapters.call, vc._write_efforts
    adapters.call = lambda *args, **kwargs: {"error": "rejected", "rejected_param": "reasoning_effort"}
    vc._write_efforts = lambda *args, **kwargs: None
    try:
        measured = vc.discover_efforts("openai", "typed-rejection-probe", refresh=True)
    finally:
        adapters.call, vc._write_efforts = original_call, original_write
    check("a typed effort rejection is recorded without a retry",
          bool(measured.get("rejected")) and not measured.get("accepted"), str(measured))


def test_a_provider_that_cannot_carry_the_param_is_NOT_reported_as_supporting_it():
    """Absence of an error is not evidence of a capability. anthropic never sends this parameter, so the
    honest answer is 'not applicable' — not 'accepts everything'."""
    original_write = vc._write_efforts
    vc._write_efforts = lambda *args, **kwargs: None
    try:
        measured = vc.discover_efforts("anthropic", "shape-probe", refresh=True)
    finally:
        vc._write_efforts = original_write
    check("non-openai request shapes return not_applicable", bool(measured.get("not_applicable")), str(measured))
    # Read the CACHE, never discover_efforts() — that probes live on a miss, and a test must not spend.
    # In an isolated HOME the cache is empty, which is a valid state to assert nothing about.
    cached = (vc.caps().get("anthropic/claude-opus-4-8") or {}).get("efforts")
    check("...and anthropic is cached that way when a cache exists",
          cached is None or bool(cached.get("not_applicable")), str(cached)[:80])


def test_an_unmeasured_model_gets_NO_effort_rather_than_an_invented_one():
    """The PROPERTY has to outlive the module it was written in.

    This used to call vendor_call.effort_policy(), one of two competing effort registries. That pair was
    deleted (see test_one_place_decides_per_model_params.py — per-model POLICY lives in models.py; the caps
    file here holds measured LIMITS), so the test now asks the surviving store the same question.

    The answer must still be silence. Sending an invented tier is not a conservative default: measured,
    glm-5.2 reviewing calls.py at `minimal` returned 10 output tokens and ZERO findings where `high`
    returned 793 and found the real bug. Nothing is the only honest thing to send about a model nobody has
    measured — the vendor's own default is at least chosen by someone who knows the model."""
    from spendguard import models
    kw = models.apply_call_params("a-model-nobody-has-measured-and-no-rule-matches",
                                  {"model": "x"}, dialect="openai")
    check("unmeasured -> nothing sent, vendor default applies",
          "reasoning_effort" not in kw, str(kw))


def test_discovery_forces_the_API_path():
    """A subscription lane serves the prompt WITHOUT sending the provider's parameters, so a probe routed through
    a lane comes back clean and discovery concludes the endpoint supports everything. Measured: gpt-5.5 was reported
    as accepting `minimal` because the codex lane answered it; the API rejects `minimal` with a 400, exactly as
    models.py's verified note has said all along. Third time in this project a lane silently invalidated a
    measurement — a capability probe belongs on the path whose capability is in question.

    DRIVE IT, DON'T GREP IT (the lesson this very file was rewritten around): the forcing is now a per-call
    `metered_only=True` — a THREAD-SAFE flag that skips the lane for THIS call only — replacing a process-global
    SPENDGUARD_ADVISOR_EXECUTOR mutation two concurrent probes would race on (one's finally-restore clobbering the
    other's set). Stub adapters.call and confirm EVERY probe carries metered_only=True, rather than grepping for
    whatever string the mechanism happens to be spelled with today."""
    seen = []
    _orig_call, _orig_write = adapters.call, vc._write_efforts

    def _capture(*a, **kw):
        seen.append(kw.get("metered_only"))
        return {"error": None, "dropped": [], "text": "OK"}     # a clean 'accepted' probe result — no network

    adapters.call = _capture
    vc._write_efforts = lambda *a, **kw: None                    # don't persist the fake-model probe result
    try:
        vc.discover_efforts("openai", "probe-force-api-model", refresh=True)
    finally:
        adapters.call, vc._write_efforts = _orig_call, _orig_write
    check("discovery forces the metered API path on EVERY probe (metered_only=True, never a lane that masks it)",
          bool(seen) and all(m is True for m in seen), f"metered_only per probe = {seen}")


def test_discovery_agrees_with_the_independently_verified_registry():
    """models.py carries a VERIFIED fact: gpt-5.5 rejects 'minimal'. Two independent sources of truth about
    the same endpoint must not disagree — when they did, the probe was wrong."""
    from spendguard import models
    d = (vc.caps().get("openai/gpt-5.5") or {}).get("efforts") or {}
    if not d or not d.get("accepted"):
        check("no cached probe to cross-check (isolated run) — asserted nothing", True)
        return
    want = (models.profile("gpt-5.5") or {}).get("reasoning")
    if not want or want == "?":
        check("registry has no verified tier to cross-check against", True)
        return
    # BOTH SIDES STRUCTURED. This used to grep the family rule's English `note` for the word "REJECT" —
    # reading a fact out of prose, which is the very shape of bug this file exists to catch. The note says
    # "'minimal' is REJECTED (400)" and the only way to consume it was a substring search that would go
    # silently false the moment someone rewrote the sentence, taking the cross-check with it.
    #
    # The structured question is also the more useful one: the tier the registry tells every call to SEND
    # must be one the endpoint was MEASURED to accept. That is the failure with teeth — a registry pointing
    # production at a tier the API 400s on.
    check("the tier the registry says to SEND is one the endpoint was measured to ACCEPT",
          want in (d.get("accepted") or []),
          f"registry says send {want!r}; probe measured accepted={d.get('accepted')} "
          f"rejected={d.get('rejected')}")


def test_transport_failures_are_unknown_not_rejections():
    """A network blip says nothing about whether a value is supported. Recording it as a rejection would
    permanently mark a working capability as unavailable."""
    original_call, original_write = adapters.call, vc._write_efforts
    calls_seen = []

    def transport_then_success(*args, **kwargs):
        calls_seen.append(kwargs.get("reasoning"))
        if len(calls_seen) == 1:
            return {"error": None, "dropped": [], "text": "ok"}
        return {"error": "transport unavailable", "dropped": [], "text": None}

    adapters.call = transport_then_success
    vc._write_efforts = lambda *args, **kwargs: None
    try:
        measured = vc.discover_efforts("openai", "transport-probe", refresh=True)
    finally:
        adapters.call, vc._write_efforts = original_call, original_write
    check("a non-effort error is recorded as unknown, never as rejected",
          bool(measured.get("unknown")) and not measured.get("rejected"), str(measured))


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print(f"\n{'[FAIL]' if failures else 'OK'} test_capability_discovery_sees_dropped_params: {failures} failure(s)")
    sys.exit(1 if failures else 0)
