"""First-class embedding surface: adapters.embed() (realtime, robust bulk) + embed_batch() (async Batch API) +
embed_compare() (openai-vs-gemini A/B).

The gap it closes: callers hand-rolled embedding requests (semcache/equivalence use the raw SDK; 7thsense built its
own batch), so there was no gated, chunked, resumable, cross-provider embed surface — the same hand-rolling that
produced the reasoning_effort batch bug. Guards:
  • embed() returns vectors ALIGNED to inputs; a MULTI-chunk run auto-checkpoints (durable) and RESUMES; an OVERSIZED
    input is marked failed (not sent); one chunk's failure is ISOLATED (the rest still embed); a deliberate spend
    stop PROPAGATES; it routes cross-provider by the model id (openai default, gemini/voyage by id);
  • embed_batch() builds a /v1/embeddings JSONL and gates it; a provider without the `batch` capability errors LOUDLY;
  • submit.estimate_submission_jsonl_cost prices an embeddings batch by input tokens (out=0);
  • embed_compare() A/Bs two models and reports pairwise neighbourhood-structure agreement.
Offline: the embeddings client is stubbed; embed_batch runs submit=False (no network).
"""

from _pytest_fixture_bridge import align_test_startup_home

EMBEDDING_UNSTATED_BATCH_MODEL = "embedding-with-unstated-batch-rate"
align_test_startup_home(prefix="sg-test-embed-surface-")
import os
import sys
import tempfile
from types import SimpleNamespace

os.environ["SPENDGUARD_HOME"] = tempfile.mkdtemp(prefix="sg-embed-")
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")
os.environ.setdefault("SPENDGUARD_NO_AUTOINSTALL", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from _script_checks import record_script_check
from spendguard import adapters, submit, gate, model_catalog
from spendguard import pricing
from unittest.mock import patch
# The embeddings surface (embed/embed_batch/embed_compare) + the _oai_compat_client factory it reads moved to
# generate.execution.embeddings; embed is re-exported on adapters (calls still work), but embed reads embeddings'
# module globals, so the client/embed STUBS are installed at their new home (embeddings.*), not on adapters.
from spendguard.generate.execution import embeddings

fails = []




class _Resp:
    def __init__(self, vecs):
        self.data = [SimpleNamespace(index=i, embedding=v) for i, v in enumerate(vecs)]


class _FakeClient:
    """Stands in for the OpenAI client: .embeddings.create(model, input, **kw) → one 3-float vector per input.
    Records each chunk's inputs (to prove resume/chunking) and can raise on a chunk containing a marker."""
    def __init__(self, raise_on=None, stop_on=None):
        self.embeddings = self
        self.calls = []
        self._raise_on, self._stop_on = raise_on, stop_on

    def create(self, model=None, input=None, **kw):
        self.calls.append(list(input))
        if self._stop_on and any(self._stop_on in s for s in input):
            raise gate.SpendGateRefused("refused mid-embed")
        if self._raise_on and any(self._raise_on in s for s in input):
            raise RuntimeError("provider 500 on this chunk")
        return _Resp([[float(len(s)), 1.0, 2.0] for s in input])


# ── single chunk: aligned vectors, no checkpoint file ──
embeddings._oai_compat_client = lambda prov, timeout_s=None: _FakeClient()
r = adapters.embed(["a", "bb", "ccc"], "text-embedding-3-small")
record_script_check(fails, "embed() returns one vector per input, in order", len(r["vectors"]) == 3 and r["vectors"][1][0] == 2.0 and r["error"] is None)
record_script_check(fails, "a small (single-chunk) embed does not force a checkpoint", r["checkpoint"] is None)

# ── cross-provider routing by the model id ──
_seen = {}
embeddings._oai_compat_client = lambda prov, timeout_s=None: _seen.setdefault("prov", prov) or _FakeClient()
adapters.embed(["x"], "gemini-embedding-001")
record_script_check(fails, "a gemini model id routes to the gemini provider", _seen.get("prov") == "gemini")

# ── multi-chunk: auto-checkpoint (durable) + RESUME (a re-run re-embeds nothing) ──
fake = _FakeClient()
embeddings._oai_compat_client = lambda prov, timeout_s=None: fake
texts = [f"doc-{i}" for i in range(5)]
r = adapters.embed(texts, "text-embedding-3-small", max_batch=2)          # 5 items / 2 = 3 chunks → multi-chunk
record_script_check(fails, "multi-chunk embed auto-creates a durable checkpoint", bool(r["checkpoint"]) and os.path.exists(r["checkpoint"]))
record_script_check(fails, "multi-chunk embed returns all vectors aligned", len(r["vectors"]) == 5 and all(v is not None for v in r["vectors"]))
fake2 = _FakeClient()
embeddings._oai_compat_client = lambda prov, timeout_s=None: fake2
r2 = adapters.embed(texts, "text-embedding-3-small", max_batch=2, checkpoint=r["checkpoint"])
record_script_check(fails, "a re-run with the checkpoint RE-EMBEDS NOTHING (all served from the checkpoint)", fake2.calls == [] and all(v is not None for v in r2["vectors"]))

# ── token-oversized input: marked failed, never sent; the rest still embed ──
embeddings._oai_compat_client = lambda prov, timeout_s=None: _FakeClient()
token_limit = model_catalog.embedding_input_token_limit("text-embedding-3-small")
big = "漢" * (token_limit + 1)
r = adapters.embed(["ok1", big, "ok2"], "text-embedding-3-small", max_batch=10)
record_script_check(fails, "a token-oversized input is marked failed (not sent)", any(f["i"] == 1 for f in r["failed"]) and r["vectors"][1] is None)
record_script_check(fails, "...and the other inputs still embed", r["vectors"][0] is not None and r["vectors"][2] is not None)
record_script_check(fails, "...and error names the unembedded count (never a silently-short list)", "unembedded" in (r["error"] or ""))

# ── chunk failure is ISOLATED: the bad chunk is marked, the rest keep going ──
embeddings._oai_compat_client = lambda prov, timeout_s=None: _FakeClient(raise_on="BOOM")
r = adapters.embed(["good1", "BOOM", "good2", "good3"], "text-embedding-3-small", max_batch=2)  # chunk0=[good1,BOOM] fails
record_script_check(fails, "a failing chunk marks its items in failed[] but does NOT abort the run",
   any(f["i"] in (0, 1) for f in r["failed"]) and r["vectors"][2] is not None and r["vectors"][3] is not None)

# ── a deliberate spend stop PROPAGATES (never isolated into failed[]) ──
embeddings._oai_compat_client = lambda prov, timeout_s=None: _FakeClient(stop_on="pay")
raised = False
try:
    adapters.embed(["pay"], "text-embedding-3-small")
except gate.SpendGateRefused:
    raised = True
record_script_check(fails, "a deliberate spend stop PROPAGATES out of embed() (never a silent [])", raised)

# ── embed_batch: builds a /v1/embeddings JSONL, gated (submit=False = estimate only) ──
rb = adapters.embed_batch(["alpha", "beta", "gamma"], "text-embedding-3-small", submit=False)
record_script_check(fails, "embed_batch writes a durable JSONL and returns its path", rb["jsonl"] and os.path.exists(rb["jsonl"]) and rb["error"] is None)
import json as _json
_lines = [l for l in open(rb["jsonl"]).read().splitlines() if l.strip()]
_first = _json.loads(_lines[0])
record_script_check(fails, "embed_batch JSONL lines address /v1/embeddings with an `input` body",
   len(_lines) == 3 and _first["url"] == "/v1/embeddings" and "input" in _first["body"])

# ── a provider WITHOUT the batch capability errors loudly (no silent fallback) ──
rg = adapters.embed_batch(["x"], "gemini-embedding-001", submit=False)
record_script_check(fails, "embed_batch on a non-batch provider errors and points to embed()", rg["error"] and "embed()" in rg["error"] and rg["batch_id"] is None)

# ── submit.estimate_submission_jsonl_cost prices an embeddings batch by INPUT tokens, out=0 (not $0) ──
est = submit.estimate_submission_jsonl_cost(rb["jsonl"], "text-embedding-3-small", batch=True)
record_script_check(fails, "estimate prices the embeddings batch by input (out_tok=0, cost>0)", est["out_tok"] == 0 and est["cost"] > 0 and est["requests"] == 3)
record_script_check(fails, "published embedding Batch rate is used",
   "price_basis" not in est and est["cost"] == pricing.batch_cost(
       "text-embedding-3-small", est["in_tok"], 0))
unknown_batch_card = {**pricing.price("text-embedding-3-small"),
                      "batch_state": {"state": "not_stated"}}
for field in ("batch_in", "batch_out", "batch_cached_in"):
    unknown_batch_card.pop(field, None)
unknown_jsonl = os.path.join(os.path.dirname(rb["jsonl"]), "unknown-batch-rate.jsonl")
with open(unknown_jsonl, "w") as unknown_file:
    for line in _lines:
        row = _json.loads(line)
        row["body"]["model"] = EMBEDDING_UNSTATED_BATCH_MODEL
        unknown_file.write(_json.dumps(row) + "\n")
with patch.object(pricing, "price_or_estimated_bound", return_value=(unknown_batch_card, None)):
    unstated = submit.estimate_submission_jsonl_cost(unknown_jsonl, EMBEDDING_UNSTATED_BATCH_MODEL, batch=True)
record_script_check(fails, "unstated embedding Batch price is a marked normal-rate estimate",
   unstated["cost"] > 0 and "normal rate" in unstated["price_basis"])

# ── Voyage registered (OpenAI-compatible /embeddings) → a voyage-* id routes to the voyage provider ──
record_script_check(fails, "voyage-3 routes to the voyage provider (registered)", adapters.provider_for("voyage-3") == "voyage")
embeddings._oai_compat_client = lambda prov, timeout_s=None: _FakeClient()
rv = adapters.embed(["hi"], "voyage-3")
record_script_check(fails, "embed(model='voyage-3') builds a client + returns a vector", len(rv["vectors"]) == 1 and rv["error"] is None)

# ── embed_compare: A/B two models on a sample → per-model rows + pairwise STRUCTURE agreement (Pearson of sims) ──
_vecmap = {"m-a": [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.9, 0.1, 0.0]],
           "m-b": [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.85, 0.15, 0.0]]}
_real_embed = embeddings.embed
embeddings.embed = lambda texts, model=None, **kw: {"vectors": _vecmap[model], "dims": 3, "failed": [], "error": None}
try:
    cmp = adapters.embed_compare(["t0", "t1", "t2"], models=["m-a", "m-b"])
finally:
    embeddings.embed = _real_embed
record_script_check(fails, "embed_compare reports one row per model", len(cmp["models"]) == 2 and cmp["sample_n"] == 3)
record_script_check(fails, "embed_compare reports pairwise structure agreement over the shared pairs",
   len(cmp["agreement"]) == 1 and cmp["agreement"][0]["pairs"] == 3 and cmp["agreement"][0]["structure_corr"] is not None)

# ── a provider that returns FEWER vectors than inputs (a short r.data) → the omitted item is in failed[], not silent ──
class _ShortClient:
    def __init__(self):
        self.embeddings = self

    def create(self, model=None, input=None, **kw):
        return _Resp([[1.0, 2.0, 3.0] for _s in input[:-1]])          # omit the LAST input's vector

embeddings._oai_compat_client = lambda prov, timeout_s=None: _ShortClient()
rs = adapters.embed(["a", "b", "c"], "text-embedding-3-small", max_batch=10)
record_script_check(fails, "a provider omitting a vector → that item is in failed[] and None in vectors (never silently short)",
   rs["vectors"][2] is None and any(f["i"] == 2 for f in rs["failed"]) and "unembedded" in (rs["error"] or ""))

print(("[OK]" if not fails else "[FAIL]") + " embed surface: %d failure(s)" % len(fails))
sys.exit(1 if fails else 0)
