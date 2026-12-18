"""Call-time access to receipt inputs owned by this context."""


def receipt_flow_call_aggregate(start_rid, chain):
    from . import call_corpus_accessors
    return call_corpus_accessors.resolve_calls_flow_agg(start_rid, chain)


