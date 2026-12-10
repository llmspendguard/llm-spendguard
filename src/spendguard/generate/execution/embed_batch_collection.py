"""Stream and validate collected embedding batch vectors."""


def stream_embed_batch_collection(batch_id, *, intent, model=None):
    """Stream (custom_id, vector, info) from a finished embedding batch without recording spend.

    Per-row failures and malformed vectors are yielded with an error; batch lifecycle failures raise
    BatchNotFinishedError or BatchTerminalError from callio. The provider output is downloaded once.
    """
    import math
    import spendguard.manage.admission as admission
    import spendguard.store.call_corpus as corpus
    from .execution_accessors import PROVIDERS

    if model is not None:
        provider = admission.resolve__provider_of(model)
        if not PROVIDERS.get(provider or "", {}).get("batch"):
            raise ValueError(f"{provider} does not declare embedding batch support")
    client = corpus.resolve__oai_client()
    batch = client.batches.retrieve(batch_id)
    state = getattr(batch, "status", None)
    if state in {"failed", "expired", "cancelled"}:
        raise corpus.BatchTerminalError(batch_id, state, corpus.batch_vendor_errors(batch))
    if state != "completed":
        raise corpus.BatchNotFinishedError(batch_id, state)
    endpoint = getattr(batch, "endpoint", None)
    if endpoint and endpoint != "/v1/embeddings":
        raise ValueError(f"batch {batch_id} has endpoint {endpoint}, not embeddings")
    output_id = getattr(batch, "output_file_id", None)
    if not output_id:
        raise RuntimeError(f"completed batch {batch_id} has no output file")
    for cid, body, error in corpus.resolve__stream_openai_batch_rows(client, output_id):
        if error is not None:
            yield cid, None, error
            continue
        data = body.get("data")
        if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
            yield cid, None, {"error": "embedding response must contain exactly one data item", "body": body}
            continue
        vector = data[0].get("embedding")
        if (not isinstance(vector, list) or not vector or
                any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
                    for value in vector)):
            yield cid, None, {"error": "embedding must be a non-empty numeric vector", "body": body}
            continue
        yield cid, vector, {"usage": body.get("usage") or {}}

