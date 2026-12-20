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
