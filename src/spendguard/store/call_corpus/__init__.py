from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "migrate_retained_content_batch": "spendguard.store.call_corpus.content_retention:migrate_retained_content_batch",
    "receipt_flow_call_aggregate": "spendguard.store.call_corpus.receipt_corpus_access:receipt_flow_call_aggregate",
    "BatchNotFinishedError": "spendguard.store.call_corpus.call_corpus_accessors:BatchNotFinishedError",
    "BatchTerminalError": "spendguard.store.call_corpus.call_corpus_accessors:BatchTerminalError",
    "EmbedCollectionIndexFailure": "spendguard.store.call_corpus.batch_result_interpretation:EmbedCollectionIndexFailure",
    "write_collected_embeddings_jsonl": "spendguard.store.call_corpus.batch_result_interpretation:write_collected_embeddings_jsonl",
    "interpret_batch_row_response": "spendguard.store.call_corpus.batch_result_interpretation:interpret_batch_row_response",
    "EmbedCollectionVerdict": "spendguard.store.call_corpus.batch_result_interpretation:EmbedCollectionVerdict",
    "interpret_embed_batch_body": "spendguard.store.call_corpus.batch_result_interpretation:interpret_embed_batch_body",
    "stream_embed_vendor_safely": "spendguard.store.call_corpus.batch_result_interpretation:stream_embed_vendor_safely",
    "stream_embed_reconciliation": "spendguard.store.call_corpus.batch_result_interpretation:stream_embed_reconciliation",
    "stream_missing_embed_ids": "spendguard.store.call_corpus.batch_result_interpretation:stream_missing_embed_ids",
    "batch_vendor_errors": "spendguard.store.call_corpus.call_corpus_accessors:_batch_vendor_errors",
    "resolve__oai_client": "spendguard.store.call_corpus.call_corpus_accessors:resolve__oai_client",
    "resolve__stream_openai_batch_rows": "spendguard.store.call_corpus.call_corpus_accessors:resolve__stream_openai_batch_rows",
    "resolve_calls_current": "spendguard.store.call_corpus.call_corpus_accessors:resolve_calls_current",
    "resolve_calls_intent_spend": "spendguard.store.call_corpus.call_corpus_accessors:resolve_calls_intent_spend",
    "resolve_calls_record_call": "spendguard.store.call_corpus.call_corpus_accessors:resolve_calls_record_call",
    "resolve_call_timestamp_contract": "spendguard.store.call_corpus.call_corpus_accessors:resolve_call_timestamp_contract",
})
