from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "resolve_calls_current": "spendguard.store.call_corpus.call_corpus_accessors:resolve_calls_current",
    "resolve_calls_intent_spend": "spendguard.store.call_corpus.call_corpus_accessors:resolve_calls_intent_spend",
    "resolve_calls_record_call": "spendguard.store.call_corpus.call_corpus_accessors:resolve_calls_record_call",
})
