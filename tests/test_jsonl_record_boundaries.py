"""JSONL separators are LF, including in streaming batch output."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-jsonl-record-boundaries-")

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory

from spendguard.generate.execution.submit import estimate_submission_jsonl_cost
from spendguard.manage.admission.gate import _estimate_openai_jsonl

from spendguard.store.call_corpus import callio
from spendguard.store.money_ledger.ledger_deadletter import read_spend_deadletter_lines


def test_batch_collection_preserves_unicode_separators():
    message = "before\u2028middle\u2029after"
    row = {"custom_id": "unicode", "response": {"body": {"choices": [{"message": {"content": message}}]}}}
    payload = (json.dumps(row, ensure_ascii=False) + "\r\n").encode()

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def iter_bytes(self):
            yield from (payload[:len(payload) // 2], payload[len(payload) // 2:])

        def iter_lines(self):
            yield from payload.decode().splitlines()

    batch = SimpleNamespace(output_file_id="output")
    client = SimpleNamespace(batches=SimpleNamespace(retrieve=lambda _: batch), files=SimpleNamespace(
        with_streaming_response=SimpleNamespace(content=lambda _: Response())))
    rows = list(callio.guarded_collect("batch", "intent", "model", client=client))
    assert len(rows) == 1
    assert rows[0][1] == message


def test_batch_estimators_preserve_unicode_separators():
    model = "gpt-5-nano"
    row = {"url": "/v1/chat/completions", "body": {"model": model,
           "messages": [{"role": "user", "content": "before\u2028middle\u2029after"}], "max_tokens": 64}}
    payload = (json.dumps(row, ensure_ascii=False) + "\r\n").encode()
    with TemporaryDirectory() as directory:
        path = Path(directory) / "requests.jsonl"
        path.write_bytes(payload)
        submission = estimate_submission_jsonl_cost(path, model)
    upload = _estimate_openai_jsonl(payload)
    assert submission["requests"] == upload["requests"] == 1
    assert submission["in_tok"] == upload["in_tok"]
    assert submission["cost"] == upload["cost"]


def test_deadletter_records_preserve_unicode_and_line_endings():
    row = json.dumps({"message": "before\u2028middle\u2029after"}, ensure_ascii=False)
    with TemporaryDirectory() as directory:
        path = Path(directory) / "spool.jsonl"
        path.write_bytes((row + "\r\n" + row).encode())
        assert read_spend_deadletter_lines(path) == [row + "\r\n", row]


def test_jsonl_readers_never_use_unicode_line_splitting():
    root = Path(__file__).resolve().parents[1] / "src" / "spendguard"
    readers = {
        "analyze/learning/conv.py": {"_events_in", "segments", "batch_contexts"},
        "analyze/spend_reporting/receipt_emit.py": {"_compaction_nudge"},
        "analyze/spend_reporting/receipt_snapshot_reader.py": {"_live_stop_compaction"},
        "generate/execution/antigravity_exec.py": {"_result_obj"},
        "generate/execution/openai_batch_cli.py": {"_fetch_under_context"},
        "generate/execution/subscription_cli_results.py": {"kimi_assistant_response_text"},
        "generate/execution/subscription_exec.py": {"run_prompt"},
        "generate/spend_capture/compaction.py": {"_recent_convo", "_tail_context"},
        "interface/capability_ast_source_extraction.py": {"capability_source_digest_and_rows"},
        "interface/capability_registry.py": {"load_capability_registry"},
        "manage/token_operations/codex_daemon.py": {"codex_event_stream_usage"},
        "manage/token_operations/delegate_jobs.py": {"read_codex_child_turn_completion"},
        "manage/token_operations/execution_journal.py": {"parse_execution_codex_thread", "_read_durable_execution_event_lines"},
        "manage/token_operations/lane_queue.py": {"_queue_archive_candidate_lines"},
        "platform/distribution_user_site.py": {"verify_distribution_legacy_quarantine", "adopt_distribution_quarantine_audits", "active_distribution_staging_intents"},
        "platform/home_reclaim_references.py": {"_reclaim_execution_reference"},
        "platform/remote.py": {"_parse_rt_log"},
        "store/money_ledger/ledger_deadletter.py": {"read_spend_deadletter_lines"},
        "store/call_corpus/callio.py": {"fetch_openai", "guarded_collect"},
        "store/call_corpus/batch_output_rows.py": {"stream_openai_batch_output_rows"},
        "store/call_corpus/batch_result_interpretation.py": {"stream_missing_embed_ids"},
        "generate/execution/embed_batch_indexing.py": {"_index_embed_requests"},
        "generate/execution/submit.py": {"estimate_submission_jsonl_cost"},
        "manage/admission/gate.py": {"_estimate_openai_jsonl"},
        "analyze/reconciliation/reconcile_anthropic.py": {"_repair_anthropic_legacy_record", "refresh_cache"},
    }
    for filename, functions in readers.items():
        tree = ast.parse((root / filename).read_text())
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in functions:
                assert not any(isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                               and call.func.attr in {"splitlines", "iter_lines"} for call in ast.walk(node)), (filename, node.name)


if __name__ == "__main__":
    test_batch_collection_preserves_unicode_separators()
    test_batch_estimators_preserve_unicode_separators()
    test_deadletter_records_preserve_unicode_and_line_endings()
    test_jsonl_readers_never_use_unicode_line_splitting()


def test_jsonl_splitter_linear_chunk_accumulation():
    from spendguard.platform import iter_jsonl_records

    class CountedChunk(str):
        copied = 0

        def __radd__(self, other):
            type(self).copied += len(other) + len(self)
            return other + str(self)

    chunk_count = 256
    chunks = [CountedChunk("x" * 32) for _ in range(chunk_count)]
    assert list(iter_jsonl_records(chunks)) == ["x" * (chunk_count * 32)]
    assert CountedChunk.copied <= chunk_count * 32 * 4


def test_jsonl_splitter_reference_chunk_equivalence():
    from spendguard.platform import iter_jsonl_records

    samples = ["", "\n", "\r\nlast\r", "😀\u2028\u2029\u0085\r\n\nend", "a\rb\nc"]
    for sample in samples:
        pieces = sample.split("\n")
        for keepends in (False, True):
            expected = [(part + "\n" if keepends else part.removesuffix("\r")) for part in pieces[:-1]]
            if pieces[-1]:
                expected.append(pieces[-1])
            for data in (sample, sample.encode()):
                assert list(iter_jsonl_records(data, keepends=keepends)) == expected
                for size in range(1, len(data) + 2):
                    assert list(iter_jsonl_records((data[i:i + size] for i in range(0, len(data), size)),
                                                   keepends=keepends)) == expected


def test_conversation_segments_streams_without_whole_file_read():
    from unittest.mock import patch
    from spendguard.analyze.learning import conv
    import builtins
    import uuid

    real_open = builtins.open
    class IterationOnlyFile:
        def __init__(self, wrapped):
            self.wrapped = wrapped
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return self.wrapped.__exit__(*args)
        def __iter__(self):
            return iter(self.wrapped)
        def read(self, *args):
            raise AssertionError("whole-file read")

    with TemporaryDirectory() as directory:
        path = Path(directory) / "conversation.jsonl"
        batch_id = "batch_" + uuid.uuid4().hex
        rows = [{"type": "user", "message": {"role": "user", "content": f"hello 😀 {batch_id}"}}]
        path.write_bytes((json.dumps(rows[0], ensure_ascii=False) + "\r\n").encode() + b"\xff")
        expected = conv.segment_records(rows, sid=path.stem)
        run_ids = {batch_id}
        expected_events = conv._events_in(str(path), run_ids)
        assert expected_events
        with patch.object(conv, "build_conversation_event_index", return_value=({str(path): {}}, None)), \
             patch.object(conv, "_run_ids", return_value=run_ids):
            expected_contexts = conv.batch_contexts(str(path))
            assert expected_contexts
            with patch("builtins.open", side_effect=lambda *args, **kwargs: IterationOnlyFile(real_open(*args, **kwargs))):
                assert conv.segments(str(path)) == expected
                assert conv._events_in(str(path), run_ids) == expected_events
                assert conv.batch_contexts(str(path)) == expected_contexts


if __name__ == "__main__":
    test_jsonl_splitter_linear_chunk_accumulation()
    test_jsonl_splitter_reference_chunk_equivalence()
    test_conversation_segments_streams_without_whole_file_read()


def test_jsonl_text_stream_matches_universal_newline_read():
    from spendguard.platform import iter_jsonl_records
    data = 'first 😀\r\nsecond\rthird\nlast\r\n'.encode() + b'\xff'
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'input.jsonl'
        path.write_bytes(data)
        for keepends in (False, True):
            with path.open(errors='ignore') as transcript:
                expected = list(iter_jsonl_records(transcript.read(), keepends=keepends))
            with path.open(errors='ignore') as transcript:
                actual = list(iter_jsonl_records(transcript, keepends=keepends))
            assert actual == expected


if __name__ == '__main__':
    test_jsonl_text_stream_matches_universal_newline_read()


def test_jsonl_splitter_linear_single_text_copying():
    from spendguard.platform import iter_jsonl_records

    class CountedText(str):
        copied = 0

        def __radd__(self, left):
            type(self).copied += len(left) + len(self)
            return type(self)(left + str(self))

        def split(self, separator=None, maxsplit=-1):
            type(self).copied += len(self)
            return [type(self)(part) for part in super().split(separator, maxsplit)]

    row_count = 512
    content = CountedText(('record\n' * row_count))
    assert len(list(iter_jsonl_records(content))) == row_count
    assert CountedText.copied <= len(content) * 4


if __name__ == '__main__':
    test_jsonl_splitter_linear_single_text_copying()


def test_conversation_streaming_preserves_processing_errors():
    from unittest.mock import patch
    from spendguard.analyze.learning import conv
    import pytest

    with TemporaryDirectory() as directory:
        path = Path(directory) / 'conversation.jsonl'
        path.write_text(json.dumps({'message': {'content': 'text'}}) + '\n')
        with patch.object(conv, '_text_of', side_effect=RuntimeError('processing error')):
            with pytest.raises(RuntimeError, match='processing error'):
                conv._events_in(str(path), set())
            with patch.object(conv, 'build_conversation_event_index', return_value=({str(path): {}}, None)), \
                 patch.object(conv, '_run_ids', return_value=set()):
                with pytest.raises(RuntimeError, match='processing error'):
                    conv.batch_contexts(str(path))
        with patch.object(conv, 'segment_records', side_effect=RuntimeError('processing error')):
            with pytest.raises(RuntimeError, match='processing error'):
                conv.segments(str(path))


if __name__ == '__main__':
    test_conversation_streaming_preserves_processing_errors()


def test_segments_preserves_processing_error_with_late_invalid_json():
    from spendguard.analyze.learning import conv
    import pytest

    with TemporaryDirectory() as directory:
        path = Path(directory) / 'conversation.jsonl'
        invalid_content = {'message': {'content': [{'type': 'text', 'text': 1}]}}
        path.write_text(json.dumps(invalid_content) + '\n' + '{invalid json}\n')
        with pytest.raises(TypeError):
            conv.segments(str(path))


if __name__ == '__main__':
    test_segments_preserves_processing_error_with_late_invalid_json()


def test_conversation_late_read_failure_does_not_hide_processing_failure():
    from unittest.mock import patch
    from spendguard.analyze.learning import conv
    import pytest

    class LateReadFailureFile:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def __iter__(self):
            yield json.dumps({'message': {'content': 'text'}}) + '\n'
            raise OSError('late read failure')
        def read(self, *args):
            raise OSError('late read failure')

    path = str(Path.cwd())
    with patch('builtins.open', side_effect=lambda *args, **kwargs: LateReadFailureFile()), \
         patch.object(conv, '_text_of', side_effect=RuntimeError('processing error')), \
         patch.object(conv, 'build_conversation_event_index', return_value=({path: {}}, None)), \
         patch.object(conv, '_run_ids', return_value=set()):
        with pytest.raises(RuntimeError, match="processing error"):
            conv._events_in(path, set())
        with pytest.raises(RuntimeError, match="processing error"):
            conv.batch_contexts(path)


if __name__ == '__main__':
    test_conversation_late_read_failure_does_not_hide_processing_failure()
