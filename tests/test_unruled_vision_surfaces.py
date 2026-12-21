"""Unruled vision estimates never become a priceable budget estimate."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-unruled-vision-")

from spendguard import adapters, bakeoff, config, content_tokens, crossllm, mcp_server
from spendguard.manage.admission import admission_accessors, gate

MODEL = "openai:unruled-vision"
IMAGE = "data:image/png;base64,AAAA"
PROMPT = "describe"
BUDGET = 1.0


def test_unruled_mcp_and_panel_estimates(monkeypatch):
    MissingRule = content_tokens.ImageTokenRuleMissing
    monkeypatch.setattr(admission_accessors, "resolve_require", lambda: None)
    monkeypatch.setattr(adapters, "_load_image", lambda _: {"w": 1, "h": 1})
    def missing(*args, **kwargs):
        raise MissingRule("unruled image")
    monkeypatch.setattr(adapters, "_image_input_tokens", missing)
    monkeypatch.setattr(mcp_server, "_image_bytes", lambda _: (1, None))
    estimate = mcp_server.capability_vision_operation({"model": MODEL, "prompt": PROMPT, "images": [IMAGE], "no_cache": True})
    refusal = mcp_server.capability_vision_operation({"model": MODEL, "prompt": PROMPT, "images": [IMAGE], "budget_usd": BUDGET, "no_cache": True})
    assert estimate["unruled"] and estimate["estimate_usd"] is None
    assert refusal["unruled"] and refusal["error"]
    panel = crossllm.ask_vision(PROMPT, [IMAGE], [MODEL])
    assert panel["per_vendor"][0]["unruled"] and panel["estimate_usd"] is None
    try:
        crossllm.ask_vision(PROMPT, [IMAGE], [MODEL], budget_usd=BUDGET)
    except crossllm.BudgetRefused:
        pass
    else:
        raise AssertionError("unruled panel must refuse a budget")


def test_unruled_bakeoff_refuses_budget(monkeypatch):
    MissingRule = content_tokens.ImageTokenRuleMissing
    monkeypatch.setattr(adapters, "_load_image", lambda _: {"w": 1, "h": 1})
    def missing(*args, **kwargs):
        raise MissingRule("unruled image")
    monkeypatch.setattr(adapters, "_image_input_tokens", missing)
    task = {"prompt": PROMPT, "images": [IMAGE]}
    estimate = bakeoff.bakeoff("unruled-test", candidates=[MODEL], prompts=[task], judge_model=MODEL)
    assert estimate["estimate_usd"] is None and estimate["unpriced"]
    assert "estimate incomplete" in estimate["note"] and "~$" not in estimate["note"]
    refusal = bakeoff.bakeoff("unruled-test", candidates=[MODEL], prompts=[task], judge_model=MODEL,
                               run=True, budget_usd=BUDGET)
    assert refusal["refused"] and refusal["unpriced"]


def test_unruled_gate_respects_intent_cap(monkeypatch):
    class MissingRule(Exception):
        pass

    monkeypatch.setattr(content_tokens, "ImageTokenRuleMissing", MissingRule, raising=False)
    monkeypatch.setattr(gate._call_corpus_accessors, "resolve_calls_current", lambda: {"intent": "vision-test"})
    monkeypatch.setattr(gate, "_allow", lambda: False)
    monkeypatch.setattr(gate, "_rt_budget", lambda: float("inf"))
    monkeypatch.setattr(config, "class_cap", lambda *_: None)
    monkeypatch.setattr(config, "daily_cap", lambda: None)
    monkeypatch.setattr(config, "monthly_cap", lambda: None)
    monkeypatch.setattr(gate, "_calls_cap_applies", lambda _: False)
    monkeypatch.setattr(config, "scoped_intent_authorizations", lambda _: [])
    def missing(_):
        raise MissingRule("unruled image")
    try:
        gate._rt_precheck_guard(missing, {})
    except gate.RealtimeEstimateUnavailable as error:
        assert "MissingRule: unruled image" in str(error)
    else:
        raise AssertionError("unruled image must refuse without an estimate")
    monkeypatch.setattr(gate, "_calls_cap_applies", lambda _: True)
    try:
        gate._rt_precheck_guard(missing, {})
    except gate.SpendGateRefused:
        pass
    else:
        raise AssertionError("unruled image must refuse a capped call")
    monkeypatch.setattr(gate, "_calls_cap_applies", lambda _: False)
    monkeypatch.setattr(gate, "_rt_budget", lambda: BUDGET)
    try:
        gate._rt_precheck_guard(missing, {})
    except gate.SpendGateRefused:
        pass
    else:
        raise AssertionError("unruled image must refuse a realtime budget")


def test_unruled_batch_gate_refuses_cap(monkeypatch):
    class MissingRule(Exception):
        pass

    monkeypatch.setattr(content_tokens, "ImageTokenRuleMissing", MissingRule, raising=False)
    monkeypatch.setattr(gate._call_corpus_accessors, "resolve_calls_current", lambda: {})
    monkeypatch.setattr(gate, "_allow", lambda: False)
    monkeypatch.setattr(gate, "_cap", lambda: BUDGET)
    monkeypatch.setattr(gate, "_read_filelike", lambda _: b"")
    def missing(*args, **kwargs):
        raise MissingRule("unruled image")
    monkeypatch.setattr(gate, "_estimate_openai_jsonl", missing)
    monkeypatch.setattr(gate, "_estimate_anthropic_requests", missing)
    for submit, kwargs in ((gate._gate_openai_files, {"purpose": "batch"}),
                           (gate._gate_anthropic, {"requests": [object()]})):
        try:
            submit(kwargs)
        except gate.SpendGateRefused:
            pass
        else:
            raise AssertionError("unruled batch must refuse a budget")


if __name__ == "__main__":
    from _pytest.monkeypatch import MonkeyPatch
    with MonkeyPatch.context() as patch:
        test_unruled_mcp_and_panel_estimates(patch)
    with MonkeyPatch.context() as patch:
        test_unruled_bakeoff_refuses_budget(patch)
    with MonkeyPatch.context() as patch:
        test_unruled_gate_respects_intent_cap(patch)
    with MonkeyPatch.context() as patch:
        test_unruled_batch_gate_refuses_cap(patch)
