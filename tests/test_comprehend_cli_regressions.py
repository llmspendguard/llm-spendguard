"""Offline regressions for comprehension routing, refusals, and question handling."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-comprehend-cli-regressions-")
import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import spendguard
from spendguard import comprehend


def test_comprehend_unpinned_lanes_and_refusal_journal(monkeypatch, tmp_path):
    item = tmp_path / "evidence.txt"
    item.write_text("complete evidence")
    output = tmp_path / "output.jsonl"
    captured = []
    monkeypatch.setattr(spendguard, "require", lambda: None)
    monkeypatch.setattr(comprehend.config, "scoped_intent_cap", lambda *args: contextlib.nullcontext())
    monkeypatch.setattr(comprehend.calls, "context", lambda **kwargs: contextlib.nullcontext())
    monkeypatch.setattr(comprehend, "estimate_corpus", lambda tasks, model, intent: {
        "model": model, "tasks": len(tasks), "in_tok": 1, "out_tok_per_task": 1,
        "out_basis": "fixture", "est_usd_ceiling": 0})
    def refuse_fan(tasks, **kwargs):
        captured.append(kwargs)
        return {key: {"text": None, "reason": "dispatch_saturated", "error": "queue full"}
                for key in kwargs["task_key"]}
    monkeypatch.setattr(comprehend.lane_balance, "bulk_delegate", refuse_fan)
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream):
        status = comprehend.cmd(["--items", str(item), "--intent", "fixture", "--lanes", "lane_a,lane_b",
                                 "--run", "--checkpoint", str(tmp_path / "checkpoint"), "--out", str(output)])
    assert captured[0]["pinned_model"] is None
    assert status != 0
    assert "dispatch_saturated" in stream.getvalue() and "queue full" in stream.getvalue()
    assert json.loads(output.read_text().splitlines()[0])["result"]["reason"] == "dispatch_saturated"
    captured.clear()
    comprehend.comprehend_corpus(items=[str(item)], intent="fixture", run=True,
                                  checkpoint=str(tmp_path / "checkpoint"))
    assert captured[0]["pinned_model"] is None


def test_comprehend_question_validation_and_display(monkeypatch, tmp_path):
    item = tmp_path / "evidence.txt"
    item.write_text("evidence")
    monkeypatch.setattr(comprehend, "estimate_corpus", lambda tasks, model, intent: {
        "model": model, "tasks": len(tasks), "in_tok": 1, "out_tok_per_task": 1,
        "out_basis": "fixture", "est_usd_ceiling": 0})
    for question in ("", "  \t"):
        with pytest.raises((ValueError, SystemExit)):
            comprehend.cmd(["--items", str(item), "--intent", "fixture", "--question", question])
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream):
        assert comprehend.cmd(["--items", str(item), "--intent", "fixture", "--question", "What changed?"]) == 0
    assert "What changed?" in stream.getvalue()



def test_comprehend_gate_workflow_and_signature_binding(monkeypatch, tmp_path):
    item = tmp_path / "evidence.txt"
    item.write_text("whole evidence")
    monkeypatch.setattr(spendguard, "require", lambda: None)
    monkeypatch.setattr(comprehend.config, "scoped_intent_cap", lambda *args: contextlib.nullcontext())
    monkeypatch.setattr(comprehend.calls, "context", lambda **kwargs: contextlib.nullcontext())
    monkeypatch.setattr(comprehend, "estimate_corpus", lambda tasks, model, intent: {
        "model": model, "tasks": len(tasks), "in_tok": 1, "out_tok_per_task": 1,
        "out_basis": "fixture", "est_usd_ceiling": 0})
    observed = []
    gate_calls = []
    def make_gate_runner(kind):
        def gate_runner(tasks, intent, **kwargs):
            gate_calls.append(kind)
            observed.append((tasks, kwargs))
            return {"signature": "fixture-signature"}
        return gate_runner
    monkeypatch.setattr(comprehend.lane_balance, "lane_bulk_gate_plan", make_gate_runner("plan"))
    monkeypatch.setattr(comprehend.lane_balance, "lane_bulk_gate_workflow", make_gate_runner("workflow"))
    def fan_runner(tasks, **kwargs):
        observed.append((tasks, kwargs))
        return {str(item): {"text": "result"}}
    monkeypatch.setattr(comprehend.lane_balance, "bulk_delegate", fan_runner)
    common = dict(items=[str(item)], intent="fixture", question="Question?", refuse_billed=True,
                  checkpoint=str(tmp_path / "checkpoint"))
    plan = comprehend.comprehend_corpus(**common, gate=True, gate_estimate=True, quality_bar="accurate")
    assert plan["gate"]["signature"] == "fixture-signature"
    assert gate_calls[-1] == "plan"
    assert observed[-1][1]["quality_bar"] == "accurate"
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream):
        assert comprehend.cmd(["--items", str(item), "--intent", "fixture", "--question", "Question?",
                               "--refuse-billed", "--gate", "--quality-bar", "accurate",
                               "--eval-model", "fixture-judge"]) == 0
    assert "fixture-signature" in stream.getvalue()
    assert gate_calls[-1] == "workflow"
    assert observed[-1][1]["eval_model"] == "fixture-judge"
    call_count = len(gate_calls)
    refused = comprehend.comprehend_corpus(**common, gate=True, quality_bar="accurate", budget_usd=-1)
    assert refused.get("refused") and len(gate_calls) == call_count
    with pytest.raises(SystemExit):
        comprehend.cmd(["--items", str(item), "--intent", "fixture", "--estimate", "--run"])
    comprehend.comprehend_corpus(**common, gate=True, run=True, quality_bar="accurate", eval_model="fixture-judge")
    gate_options = observed[-1][1]
    comprehend.comprehend_corpus(**common, run=True, gate_sig="fixture-signature", eval_model="fixture-judge")
    fan_options = observed[-1][1]
    assert fan_options["gate_sig"] == "fixture-signature"
    assert gate_options["eval_model"] == fan_options["eval_model"] == "fixture-judge"
    assert (gate_options["template_id"], gate_options["template_version"]) == (
        fan_options["template_id"], fan_options["template_version"])
    comprehend.comprehend_corpus(**{**common, "question": "Changed?"}, gate=True, quality_bar="accurate")
    assert observed[-1][1]["template_version"] != gate_options["template_version"]
    monkeypatch.setattr(comprehend, "_comprehend_vendor_lanes", lambda lanes, vendors, panel: ["fixture"])
    monkeypatch.setattr(comprehend, "_comprehend_panel_tasks", lambda tasks, lanes: (
        [{**task, "review_model": "fixture-model", "reviewer": "fixture"} for task in tasks],
        {"fixture": "fixture-model"}))
    comprehend.comprehend_corpus(**common, panel=True, gate=True, run=True, quality_bar="accurate")
    panel_gate = observed[-1][1]
    comprehend.comprehend_corpus(**common, panel=True, run=True, gate_sig="fixture-signature")
    panel_fan = observed[-1][1]
    assert callable(panel_gate["model_for"]) and callable(panel_gate["prompt_for"])
    assert (panel_gate["template_id"], panel_gate["template_version"]) == (
        panel_fan["template_id"], panel_fan["template_version"])
    from spendguard.manage.admission.spend_refusal_error import GateBlocked
    def failed_gate(*args, **kwargs):
        raise GateBlocked("fixture gate refused")
    monkeypatch.setattr(comprehend.lane_balance, "lane_bulk_gate_workflow", failed_gate)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        assert comprehend.cmd(["--items", str(item), "--intent", "fixture", "--gate",
                               "--quality-bar", "accurate", "--refuse-billed"]) != 0


def test_comprehend_gate_rejects_changed_question(monkeypatch, tmp_path):
    from spendguard.manage.admission.spend_refusal_error import GateBlocked
    balance = comprehend.lane_balance
    accessors = balance._lane_gate_accessors
    monkeypatch.setattr(balance, "_lane_gate_effective_pool", lambda lanes: ["fixture-lane"])
    monkeypatch.setattr(balance, "_bulk_arms", lambda intent, lanes: [("fixture-lane", "fixture-model")])
    monkeypatch.setattr(accessors, "resolve_mode", lambda: "block")
    monkeypatch.setattr(accessors, "resolve_preview_max", lambda: 25)
    monkeypatch.setattr(accessors, "resolve_gate_status", lambda signature: {"fresh": True})
    monkeypatch.setattr(accessors, "resolve__log_block", lambda *args: None)
    monkeypatch.setattr(balance, "resolve_lane_gate_judge", lambda model=None: (model, "fixture"))
    template_id, version = comprehend._comprehend_template_identity("Question?")
    signature = balance.lane_bulk_work_signature("fixture", refuse_billed=True, template_id=template_id,
                                                 template_version=version)
    def require(version_to_check):
        balance.require_lane_bulk_gate("fixture", 25, None, None, None, True, None, signature,
                                       template_id=template_id, template_version=version_to_check,
                                       callable_work=True)
    require(version)
    _, changed_version = comprehend._comprehend_template_identity("Changed?")
    with pytest.raises(GateBlocked):
        require(changed_version)

if __name__ == "__main__":
    for check in (test_comprehend_unpinned_lanes_and_refusal_journal, test_comprehend_question_validation_and_display,
                  test_comprehend_gate_workflow_and_signature_binding, test_comprehend_gate_rejects_changed_question):
        with TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as patches:
            check(patches, Path(directory))
    print("comprehend CLI regressions passed")
