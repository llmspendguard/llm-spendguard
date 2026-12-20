"""Regression tests for the isolated Stop-hook receipt renderer."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-stop-receipt-fast-renderer-")
import json
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
from datetime import datetime, timedelta, timezone

RENDERER = Path(__file__).resolve().parents[1] / "src/spendguard/analyze/spend_reporting/stop_receipt_renderer.py"
CACHE_NAME = "receipt_cache.json"
SESSION_ID = "session-test"
STALE_SECONDS = 7200
TIMING_RUNS = 5
TIMING_CEILING_SECONDS = 0.20
STOP_NUDGE_CONTEXT_TOKENS = 100000


def run_stop_renderer(home, executable=sys.executable):
    return subprocess.run([sys.executable, "-S", "-I", str(RENDERER), executable],
                          input=json.dumps({"session_id": SESSION_ID}), text=True, capture_output=True,
                          env={**os.environ, "SPENDGUARD_HOME": str(home)}, check=True)


def write_snapshot(home, stamp):
    snapshot = {"as_of": stamp.isoformat(), "stop_line": "receipt line"}
    (home / CACHE_NAME).write_text('{"render_snapshot":' + json.dumps(snapshot) + '}\n')


def test_stop_renderer_warming_and_stale(tmp_path):
    assert "not yet computed" in json.loads(run_stop_renderer(tmp_path).stdout)["systemMessage"]
    write_snapshot(tmp_path, datetime.now(timezone.utc) - timedelta(seconds=STALE_SECONDS))
    assert "stale" in json.loads(run_stop_renderer(tmp_path).stdout)["systemMessage"]


def test_stop_renderer_preserves_cached_output(tmp_path):
    write_snapshot(tmp_path, datetime.now(timezone.utc))
    assert "receipt line" in json.loads(run_stop_renderer(tmp_path).stdout)["systemMessage"]


def test_stop_renderer_uses_only_matching_session_residency(tmp_path):
    snapshot = {"as_of": datetime.now(timezone.utc).isoformat(), "stop_line": "receipt line",
                "residency_context": {"session_id": SESSION_ID, "lines": ["session residency"]}}
    (tmp_path / CACHE_NAME).write_text('{"render_snapshot":' + json.dumps(snapshot) + '}\n')
    assert "session residency" in json.loads(run_stop_renderer(tmp_path).stdout)["systemMessage"]
    snapshot["residency_context"]["session_id"] = "other-session"
    (tmp_path / CACHE_NAME).write_text('{"render_snapshot":' + json.dumps(snapshot) + '}\n')
    message = json.loads(run_stop_renderer(tmp_path).stdout)["systemMessage"]
    assert "session residency" not in message and "not yet computed" in message


def test_codex_trajectory_captured_and_rendered_for_matching_session(tmp_path):
    from unittest.mock import patch
    from spendguard.generate.spend_capture import codex
    from spendguard.analyze.spend_reporting.receipt_snapshot_reader import receipt_stop_snapshot_output

    transcript = tmp_path / "session.jsonl"
    records = [
        {"type": "session_meta", "payload": {"id": SESSION_ID}},
        {"type": "turn_context", "payload": {"turn_id": "turn", "model": "test-model"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": 12}, "last_token_usage": {"input_tokens": 7}}}},
    ]
    transcript.write_text("\n".join(json.dumps(record) for record in records))
    with patch.object(codex.pricing, "cost_or_unpriced", return_value=0), \
         patch.object(codex, "_codex_project_of_cwd", return_value=None):
        digest = codex._digest(str(transcript))
    expected = codex.codex_hook_context_trajectory({"transcript_path": str(transcript), "session_id": SESSION_ID})
    assert digest["receipt_trajectory"] == expected
    with patch.object(codex.config, "load_state", return_value={"sessions": {
        str(transcript): {"mtime": 1, "digest": digest}}}):
        sessions = codex.receipt_codex_session_snapshots()
    snapshot = {"codex_sessions": sessions}
    message = receipt_stop_snapshot_output(snapshot, {"session_id": SESSION_ID}, host="codex")["systemMessage"]
    assert "Codex residency: 7 current input tokens; 1 turns (test-model)." in message
    other = receipt_stop_snapshot_output(snapshot, {"session_id": "different"}, host="codex")["systemMessage"]
    assert "Codex residency:" not in other and "not yet computed" in other


def test_stop_renderer_isolated_interpreter_and_speed(tmp_path):
    result = subprocess.run([sys.executable, "-S", "-I", "-c",
                             "import runpy,sys; sys.argv=[sys.argv[1],sys.executable]; "
                             "runpy.run_path(sys.argv[0],run_name='__main__'); assert 'spendguard' not in sys.modules", str(RENDERER)],
                            input="{}", text=True, capture_output=True,
                            env={**os.environ, "SPENDGUARD_HOME": str(tmp_path)}, check=True)
    assert "not yet computed" in result.stdout
    elapsed = []
    for _ in range(TIMING_RUNS):
        start = resource.getrusage(resource.RUSAGE_CHILDREN)
        run_stop_renderer(tmp_path)
        end = resource.getrusage(resource.RUSAGE_CHILDREN)
        elapsed.append(end.ru_utime + end.ru_stime - start.ru_utime - start.ru_stime)
    assert statistics.median(elapsed) < TIMING_CEILING_SECONDS


def test_stop_renderer_keeps_unicode_separator_in_transcript(tmp_path):
    transcript = tmp_path / "transcript.jsonl"
    usage = {"input_tokens": STOP_NUDGE_CONTEXT_TOKENS}
    transcript.write_text(json.dumps({"message": {"content": "before\u2028after", "usage": usage}},
                                     ensure_ascii=False) + "\n")
    payload = json.dumps({"session_id": SESSION_ID, "transcript_path": str(transcript)})
    result = subprocess.run([sys.executable, "-S", "-I", str(RENDERER)], input=payload, text=True,
                            capture_output=True, env={**os.environ, "SPENDGUARD_HOME": str(tmp_path)}, check=True)
    assert "/compact (guided)" in json.loads(result.stdout)["systemMessage"]


def test_stop_renderer_does_not_start_refresh(tmp_path):
    worker = tmp_path / "worker"
    worker.write_text("invalid executable")
    worker.chmod(0o755)
    before = set(tmp_path.iterdir())
    run_stop_renderer(tmp_path, str(worker))
    assert set(tmp_path.iterdir()) == before


def test_stop_renderer_matches_gated_hook_output(tmp_path):
    executable = Path(sys.executable).with_name("spendguard")
    env = {**os.environ, "SPENDGUARD_HOME": str(tmp_path), "SPENDGUARD_STOP_REFRESH": "1",
           "SPENDGUARD_NO_AUTOINSTALL": "1"}
    payload = json.dumps({"session_id": SESSION_ID})
    old = subprocess.run([str(executable), "receipt", "--stop-hook"], input=payload, text=True,
                         capture_output=True, env=env)
    assert old.returncode == 0, old.stderr
    fast = run_stop_renderer(tmp_path)
    assert json.loads(fast.stdout) == json.loads(old.stdout)


if __name__ == "__main__":
    import tempfile
    for check in (test_stop_renderer_warming_and_stale, test_stop_renderer_preserves_cached_output,
                  test_stop_renderer_uses_only_matching_session_residency,
                  test_codex_trajectory_captured_and_rendered_for_matching_session,
                  test_stop_renderer_isolated_interpreter_and_speed, test_stop_renderer_keeps_unicode_separator_in_transcript,
                  test_stop_renderer_does_not_start_refresh, test_stop_renderer_matches_gated_hook_output):
        with tempfile.TemporaryDirectory() as directory:
            check(Path(directory))
    print("stop receipt fast renderer: 5 checks passed")
