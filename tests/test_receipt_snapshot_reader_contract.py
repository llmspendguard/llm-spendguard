"""The render reader consumes only the independently serialized snapshot."""
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-snapshot-reader-")

from spendguard.analyze.spend_reporting import receipt_snapshot_reader as reader  # noqa: E402


def test_receipt_snapshot_reader_bounded_and_refresh_visible():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "cache.json"
        snapshot = {"as_of": "first", "cost": 12}
        path.write_text('{"render_snapshot":' + json.dumps(snapshot) + ',\n"history":' + json.dumps([0] * 10000) + '}')
        reader._decode_receipt_snapshot.cache_clear()
        with patch.object(reader.json, "loads", wraps=json.loads) as loads:
            assert reader.read_receipt_render_snapshot(path) == snapshot
            assert reader.read_receipt_render_snapshot(path) == snapshot
            assert loads.call_count == 1
            snapshot["as_of"] = "second refresh"
            path.write_text('{"render_snapshot":' + json.dumps(snapshot) + ',\n"history":[]}')
            assert reader.read_receipt_render_snapshot(path) == snapshot
            assert loads.call_count == 2
        path.write_text('{"history":' + json.dumps([0] * 10000) + '}')
        with patch.object(reader.json, "loads", side_effect=AssertionError("legacy cache parsed")):
            assert reader.read_receipt_render_snapshot(path) is None


def test_stop_warning_uses_live_transcript_without_snapshot():
    from spendguard.generate.spend_capture.compaction import _FALLBACK_SNIPPET
    assert reader.STOP_COMPACT_FALLBACK == _FALLBACK_SNIPPET
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"SPENDGUARD_HOME": directory}):
        home = Path(directory)
        transcript = home / "transcript.jsonl"
        (home / "compaction_hint.json").write_text(json.dumps({"threshold_tokens": 100}))
        snippet = home / "snippet.txt"
        snippet.write_text("/compact preserve the agreed plan")
        (home / "config.json").write_text(json.dumps({"advisor": {"compact_snippet_file": str(snippet)}}))
        info = {"session_id": "session", "transcript_path": str(transcript)}

        def write_context(tokens):
            transcript.write_text(json.dumps({"message": {"usage": {"input_tokens": tokens}}}) + "\n")

        write_context(110)
        first = reader.receipt_stop_snapshot_output(None, info)
        assert "/compact" in first["systemMessage"]
        assert "/compact" in first["hookSpecificOutput"]["additionalContext"]
        assert snippet.read_text() in first["hookSpecificOutput"]["additionalContext"]
        assert "hookSpecificOutput" not in reader.receipt_stop_snapshot_output(None, info)
        write_context(165)
        assert "hookSpecificOutput" in reader.receipt_stop_snapshot_output(None, info)
        write_context(50)
        assert "hookSpecificOutput" not in reader.receipt_stop_snapshot_output(None, info)
        write_context(110)
        assert "hookSpecificOutput" in reader.receipt_stop_snapshot_output(None, info)


def test_stop_warning_restores_transcript_per_turn_cost():
    from spendguard.analyze.spend_reporting.receipt_emit import _compaction_nudge
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"SPENDGUARD_HOME": directory}):
        home = Path(directory)
        transcript = home / "transcript.jsonl"
        (home / "compaction_hint.json").write_text(json.dumps({"threshold_tokens": 100}))
        transcript.write_text(json.dumps({"message": {"model": "claude-sonnet-4-5", "usage": {
            "input_tokens": 100000, "cache_read_input_tokens": 50000, "cache_creation_input_tokens": 10000}}}) + "\n")
        info = {"session_id": "cost-session", "transcript_path": str(transcript)}
        expected = _compaction_nudge(info, directory)
        assert "/turn re-read)" in expected
        output = reader.receipt_stop_snapshot_output(None, info)
        assert expected in output["systemMessage"]
        assert expected in output["hookSpecificOutput"]["additionalContext"]


def test_stop_warning_migrates_legacy_session_state():
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"SPENDGUARD_HOME": directory}):
        home = Path(directory)
        transcript = home / "transcript.jsonl"
        (home / "compaction_hint.json").write_text(json.dumps({"threshold_tokens": 100}))
        transcript.write_text(json.dumps({"message": {"usage": {"input_tokens": 110}}}) + "\n")
        legacy_path = home / "compaction_nudge_state.json"
        legacy_content = json.dumps({"old-session": 110})
        legacy_path.write_text(legacy_content)
        info = {"session_id": "old-session", "transcript_path": str(transcript)}
        assert "hookSpecificOutput" not in reader.receipt_stop_snapshot_output(None, info)
        assert legacy_path.read_text() == legacy_content
        legacy_path.unlink()
        assert "hookSpecificOutput" not in reader.receipt_stop_snapshot_output(None, info)


if __name__ == "__main__":
    test_receipt_snapshot_reader_bounded_and_refresh_visible()
    test_stop_warning_uses_live_transcript_without_snapshot()
    test_stop_warning_restores_transcript_per_turn_cost()
    test_stop_warning_migrates_legacy_session_state()
