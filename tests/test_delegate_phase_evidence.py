"""Timing evidence is scoped to the recorded thread and retains each hook."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-delegate-phase-evidence-")
import json

from spendguard.manage.token_operations.delegate_phase_evidence import summarize_delegate_phase_evidence


def test_delegate_phase_evidence_preserves_hook_and_thread_scope(tmp_path):
    path = tmp_path / "transport.jsonl"
    thread = "thread-a"
    def event(method, timestamp, **params):
        return {"method": method, "emittedAtMs": timestamp, "params": {"threadId": thread, **params}}
    events = [event("thread/started", 100), event("mcpServer/startupStatus/updated", 120),
              event("mcpServer/startupStatus/updated", 160), event("turn/started", 200),
              event("hook/completed", 210, run={"id": "hook-a", "eventName": "preToolUse", "durationMs": 25}),
              event("item/started", 220, item={"type": "commandExecution", "id": "command-a"}),
              event("item/completed", 250, item={"type": "commandExecution", "id": "command-a"}),
              event("item/agentMessage/delta", 260),
              event("turn/completed", 300),
              {"method": "hook/completed", "params": {"threadId": "other", "run": {"durationMs": 999}}}]
    path.write_text("\n".join(json.dumps(event) for event in events), encoding="utf-8")
    summary = summarize_delegate_phase_evidence(path, thread)
    assert summary["thread_start_ms"] == 100
    assert summary["turn_ms"] == 100
    assert summary["mcp_startup_observed_ms"] == 40
    assert summary["hook_duration_sum_ms"] == 25
    assert summary["hooks"] == [{"id": "hook-a", "event": "preToolUse", "duration_ms": 25}]
    assert summary["command_duration_sum_ms"] == 30
    assert summary["first_token_ms"] == 60
    assert summary["model_ms"] is None
    assert summary["unobservable_reasons"]["model_ms"]


def test_delegate_process_phase_sidecar_is_visible_without_thread(tmp_path):
    from spendguard.manage.token_operations.delegate_phase_evidence import write_delegate_process_phase_evidence
    path = tmp_path / "transport.jsonl"
    path.write_text("", encoding="utf-8")
    evidence = {"spawn_ms": 12.5, "completion_ms": 45.0, "startup_scope": "cold job"}
    write_delegate_process_phase_evidence(path, evidence)
    summary = summarize_delegate_phase_evidence(path, None)
    assert summary["spawn_ms"] == evidence["spawn_ms"]
    assert summary["completion_ms"] == evidence["completion_ms"]
    assert summary["unobservable_reasons"]["handshake_ms"]


def run_delegate_phase_evidence_cases():
    import tempfile
    from pathlib import Path
    from pytest import MonkeyPatch

    with tempfile.TemporaryDirectory() as directory, MonkeyPatch.context() as monkeypatch:
        test_delegate_phase_evidence_preserves_hook_and_thread_scope(Path(directory))
    print("PASS: test_delegate_phase_evidence_preserves_hook_and_thread_scope")
    with tempfile.TemporaryDirectory() as directory, MonkeyPatch.context() as monkeypatch:
        test_delegate_process_phase_sidecar_is_visible_without_thread(Path(directory))
    print("PASS: test_delegate_process_phase_sidecar_is_visible_without_thread")


if __name__ == "__main__":
    run_delegate_phase_evidence_cases()
