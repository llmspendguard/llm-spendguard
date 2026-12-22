"""Transcript readers retain valid records and expose input gaps without content."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-transcript-reader-gaps-")

import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from spendguard.analyze.learning import conv


def test_transcript_readers_keep_valid_records_and_report_bad_lines():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "session.jsonl"
        text = "$123 " + "evidence " * 30
        record = {"type": "user", "timestamp": "2026-01-01T00:00:00Z", "message": {"role": "user", "content": text}}
        path.write_text(json.dumps(record) + "\nSECRET INVALID\n" + json.dumps(record) + "\nALSO SECRET\n")
        diagnostics = io.StringIO()
        with contextlib.redirect_stderr(diagnostics):
            segs = conv.segments(str(path))
            events = conv._events_in(str(path), set())
            excerpts = conv.remote_llm_excerpts(str(path))
            chunks = list(conv.session_chunks(str(path)))
        assert segs == conv.segment_records([record, record], sid=path.stem)
        assert len(events) == 2 and excerpts and chunks
        report = diagnostics.getvalue()
        assert "transcript_malformed_line" in report and str(path) in report
        assert len(report.splitlines()) == 4
        assert all("first_line=2" in line and "last_line=4" in line and "count=2" in line
                   for line in report.splitlines())
        assert "SECRET" not in report


def test_transcript_readers_report_unreadable_files():
    with TemporaryDirectory() as directory:
        path = str(Path(directory) / "missing.jsonl")
        diagnostics = io.StringIO()
        with contextlib.redirect_stderr(diagnostics):
            assert conv.segments(path) == []
            assert conv._events_in(path, set()) == []
            assert conv.remote_llm_excerpts(path) == []
            assert list(conv.session_chunks(path)) == []
        report = diagnostics.getvalue()
        assert "transcript_read_failure" in report and path in report and "count=1" in report


def test_transcript_invalid_utf8_is_reported_without_losing_other_records():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "session.jsonl"
        record = {"type": "user", "message": {"role": "user", "content": "valid"}}
        line = (json.dumps(record) + "\n").encode()
        path.write_bytes(line + b'{"message": "bad\xff"}\n' + line)
        diagnostics = io.StringIO()
        with contextlib.redirect_stderr(diagnostics):
            result = list(conv._stream_transcript_json_objects(str(path)))
        recovered = {"message": "bad"}
        assert result == [record, recovered, record]
        assert "transcript_invalid_utf8" in diagnostics.getvalue() and "first_line=2" in diagnostics.getvalue()


def test_transcript_late_read_failure_keeps_prior_records():
    record = {"type": "user", "message": {"role": "user", "content": "prior record"}}
    class InterruptedTranscript:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def __iter__(self):
            yield json.dumps(record) + "\n"
            raise OSError("unavailable")
    path = "interrupted.jsonl"
    diagnostics = io.StringIO()
    with patch("builtins.open", return_value=InterruptedTranscript()), contextlib.redirect_stderr(diagnostics):
        result = conv.segments(path)
    assert result == conv.segment_records([record], sid=Path(path).stem)
    assert "transcript_read_failure" in diagnostics.getvalue() and "count=1" in diagnostics.getvalue()


def test_transcript_non_object_json_is_a_named_gap():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "session.jsonl"
        record = {"type": "user", "message": {"role": "user", "content": "valid"}}
        path.write_text(json.dumps(record) + "\nnull\n" + json.dumps(record) + "\n")
        diagnostics = io.StringIO()
        with contextlib.redirect_stderr(diagnostics):
            result = conv.segments(str(path))
        assert result == conv.segment_records([record, record], sid=path.stem)
        assert "transcript_malformed_line" in diagnostics.getvalue() and "first_line=2" in diagnostics.getvalue()


def test_transcript_gap_report_on_close_and_consumer_exception():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "session.jsonl"
        path.write_bytes(b'SECRET\n{"text":"valid"}\nSECRET AGAIN\n')
        for fail in (False, True):
            diagnostics = io.StringIO()
            with contextlib.redirect_stderr(diagnostics):
                stream = conv._stream_transcript_json_objects(path)
                try:
                    assert next(stream) == {"text": "valid"}
                    if fail:
                        raise RuntimeError("consumer failed")
                except RuntimeError:
                    pass
                finally:
                    stream.close()
            report = diagnostics.getvalue()
            assert len(report.splitlines()) == 1
            assert "count=1" in report and "first_line=1" in report and "last_line=1" in report
            assert "SECRET" not in report


def test_transcript_gap_kinds_share_one_report():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "session\nname.jsonl"
        path.write_bytes(b'bad\n{"text":"a\xffb"}\ninvalid\n')
        diagnostics = io.StringIO()
        with contextlib.redirect_stderr(diagnostics):
            assert list(conv._stream_transcript_json_objects(path)) == [{"text": "ab"}]
        report = diagnostics.getvalue()
        assert len(report.splitlines()) == 1
        assert repr(str(path)) in report
        assert "transcript_malformed_line count=2 first_line=1 last_line=3" in report
        assert "transcript_invalid_utf8 count=1 first_line=2 last_line=2" in report


def test_transcript_consumer_exception_is_not_misreported_as_a_gap():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "session.jsonl"
        path.write_text('bad\n{"text":"valid"}\n')
        diagnostics = io.StringIO()
        with contextlib.redirect_stderr(diagnostics):
            stream = conv._stream_transcript_json_objects(path)
            assert next(stream) == {"text": "valid"}
            try:
                stream.throw(ValueError("consumer error"))
            except ValueError as exc:
                assert str(exc) == "consumer error"
            else:
                raise AssertionError("consumer error was swallowed")
        assert "count=1 first_line=1 last_line=1" in diagnostics.getvalue()


if __name__ == "__main__":
    test_transcript_readers_keep_valid_records_and_report_bad_lines()
    test_transcript_readers_report_unreadable_files()
    test_transcript_invalid_utf8_is_reported_without_losing_other_records()
    test_transcript_late_read_failure_keeps_prior_records()
    test_transcript_non_object_json_is_a_named_gap()
    test_transcript_gap_report_on_close_and_consumer_exception()
    test_transcript_gap_kinds_share_one_report()
    test_transcript_consumer_exception_is_not_misreported_as_a_gap()
