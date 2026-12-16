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


if __name__ == "__main__":
    for check in (test_comprehend_unpinned_lanes_and_refusal_journal, test_comprehend_question_validation_and_display):
        with TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as patches:
            check(patches, Path(directory))
    print("comprehend CLI regressions passed")
