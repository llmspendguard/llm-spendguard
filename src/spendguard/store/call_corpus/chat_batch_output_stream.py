"""Stream the established chat batch collection contract."""
import json


def stream_guarded_chat_batch_rows(batch_ids, intent, model, client=None, record_io=False,
                                   *, client_factory, record_sample):
    """Stream the established chat collection contract."""
    import sys
    client = client or client_factory()
    if isinstance(batch_ids, str):
        batch_ids = [batch_ids]
    for bid in batch_ids:
        b = client.batches.retrieve(bid)
        if getattr(b, "endpoint", None) == "/v1/embeddings":
            raise ValueError("embedding batch: use collect_embed_batch")
        ofid = getattr(b, "output_file_id", None)
        if not ofid:
            print(f"[callio] batch {bid} has no output yet (status={getattr(b, 'status', '?')}) — poll "
                  f"batch_status until output_ready before collecting; skipping.", file=sys.stderr)
            continue
        with client.files.with_streaming_response.content(ofid) as resp:
            for ln in resp.iter_lines():
                if not ln or not str(ln).strip():
                    continue
                try:
                    o = json.loads(ln)
                except Exception:
                    # A malformed output line is a LOST result on a "pull everything" API — surface it as an anomaly
                    # row (custom_id None) so the caller can count/log it, never a silent drop.
                    yield (None, None, {"error": "unparseable batch output line", "raw": str(ln)[:120]})
                    continue
                if not isinstance(o, dict):
                    yield (None, None, {"error": "batch output line is not a JSON object", "raw": str(ln)[:120]})
                    continue
                cid = o.get("custom_id")
                if not cid:
                    yield (None, None, {"error": "batch output row missing custom_id", "raw": str(ln)[:120]})
                    continue
                rsp = o.get("response") if isinstance(o.get("response"), dict) else {}
                body = rsp.get("body") if isinstance(rsp.get("body"), dict) else {}
                err = o.get("error") or rsp.get("error") or body.get("error")
                if err:
                    yield (cid, None, {"error": err.get("message") if isinstance(err, dict) else str(err)})
                    continue
                usage = body.get("usage") or {}
                msg = ((body.get("choices") or [{}])[0].get("message") or {}).get("content")
                text = msg if isinstance(msg, str) else (json.dumps(msg) if msg is not None else None)
                if record_io and text is not None:
                    record_sample(intent, "openai", model, bid, cid, "", text,
                                 in_tok=usage.get("prompt_tokens"), out_tok=usage.get("completion_tokens"))
                yield (cid, text, usage)

