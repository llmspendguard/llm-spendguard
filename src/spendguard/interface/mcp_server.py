"""`spendguard mcp` — the model-advisor over the Model Context Protocol (stdio), so ANY MCP client (Claude Code,
Claude Desktop, an IDE agent) can ask spendguard, from inside a repo, "which models are the most cost-effective
for THIS kind of job, at the quality it needs?" — answered from the caller's OWN measured usage, not a vendor's
marketing.

Tools include these two core families (every read-only tool is $0, from data spendguard already has):

MODEL-ADVISOR (rank / recommend / prove models for a job-type):
  • spendguard_advise    {intent?, plan?, as_of?}  → per-(vendor:model) cost×quality ranking for an intent
                          (jobs · $total · $/M-out · good% · $/good), best-first, with the pick and caveats. $0.
  • spendguard_models    {}                        → the actionable model catalogue (curated + your verified
                          prices), each with its per-1M rates and provider. $0.
  • spendguard_recommend {intent, k?, quality_bar?, budget_usd?} → agentic top-K on the cost×quality frontier +
                          an intent quality-bar. SPENDS a small meta-capped call; estimates first, refuses over budget.
  • spendguard_bakeoff   {intent, candidates, prompts?, sample_n?, budget_usd?} → gated, estimate-first head-to-head
                          over a task sample that fills quality for untried models. No budget_usd → estimate only.

SPEND & COMPACTION (read-only, $0, over this account's Claude Code transcripts + reconciled invoices):
  • spendguard_spend_overview        {}                → REAL $ out the door vs est-value (plan-covered), the two
                                     axes kept SEPARATE, never summed.
  • spendguard_overage_status        {}                → on PAID overage right now? (weekly cap hit → billing per
                                     token) + real overage $ by month.
  • spendguard_top_conversations     {by?, limit?}     → what used the tokens, ranked by est-value or real overage $.
  • spendguard_conversation_cost     {conversation_id} → price one conversation (est-value + overage upper bound).
  • spendguard_compaction_candidates {limit?}          → conversations expensive to keep alive + the /compact command.

Transport: newline-delimited JSON-RPC 2.0 over stdio — stdlib only (no MCP SDK dependency), matching spendguard's
portable, self-contained surfaces (see serve.py). `handle(request)` is a pure function (request dict → response
dict|None) so the protocol is unit-tested without a live pipe. Read-only tools do NOT spend, so this server does
not require the gate; a spending tool (bakeoff) will `require()` before it runs.
Private Python state remains accessible to a determined caller; ordinary registration is guarded.
"""
import spendguard.manage.admission.spend_refusal_error as _admission_refusal_errors
from spendguard.generate.execution import execution_accessors as _execution_accessors

from .capability_cli_parsing import add_registered_cli_argument
import json
import contextvars
import logging
import os
import signal
import sys
import threading
import traceback
from contextlib import contextmanager
from http import HTTPStatus

PROTOCOL_VERSION = "2024-11-05"     # echoed back to the client if it names one; this is the safe default
from .capability_registry import MCP_CONTRACTS

LEDGER_READ_OPERATIONS = tuple(next(
    contract.schema["properties"]["operation"]["enum"]
    for contract in MCP_CONTRACTS if contract.name == "spendguard_ledger_read"
))
MCP_PEER_DISCONNECT_PEEK_BYTES = 1
MCP_PEER_OBSERVER_THREAD_NAME = "spendguard-mcp-ledger-abandonment"
JSON_RPC_ID_MEMBER = "id"
MCP_READ_ONLY_ATTESTATION_META_KEY = "spendguard/readOnlyAttestation"
MCP_READ_ONLY_ATTESTATION_HEADER = "X-Spendguard-Read-Only-Attestation"
MCP_READ_ONLY_ATTESTATION_HEADER_VALUE = "supported"
HTTP_CONTENT_TYPE_HEADER = "Content-Type"
HTTP_CONTENT_LENGTH_HEADER = "Content-Length"
JSON_CONTENT_TYPE = "application/json"
_MCP_USE_SURFACE = contextvars.ContextVar("spendguard_mcp_surface", default="mcp-stdio")
_MCP_USE_CLIENT = contextvars.ContextVar("spendguard_mcp_client", default=None)


class DrainableThreadedHTTPServer:
    """Share atomic request admission and idle shutdown across threaded HTTP surfaces."""

    def __init__(self, *args, **kwargs):
        self._drain_lock = threading.Lock()
        self._drain_active_requests = 0
        self._drain_closed = False
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        with self._drain_lock:
            if self._drain_closed:
                response = (f"HTTP/1.1 {HTTPStatus.SERVICE_UNAVAILABLE.value} "
                            f"{HTTPStatus.SERVICE_UNAVAILABLE.phrase}\r\n"
                            "Content-Length: 0\r\nConnection: close\r\n\r\n")
                try:
                    request.sendall(response.encode("ascii"))
                finally:
                    self.shutdown_request(request)
                return
            self._drain_active_requests += 1
            try:
                super().process_request(request, client_address)
            except BaseException:
                self._drain_active_requests -= 1
                raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._drain_lock:
                self._drain_active_requests -= 1

    def close_if_idle(self):
        with self._drain_lock:
            if self._drain_active_requests:
                return False
            self._drain_closed = True
            return True


def serve_http_until_interrupted(server, **serve_options):
    """Serve until Ctrl-C, also when Python discards the interrupt.

    Python drops an exception raised while it destroys an object, such as a finished child process. The handler
    therefore records the interrupt before it raises, and the next service tick stops a server that missed it.
    """
    interrupted = False
    run_service_tick = server.service_actions

    def record_server_interrupt(_signal_number, _frame):
        nonlocal interrupted
        interrupted = True
        raise KeyboardInterrupt

    def stop_or_run_service_tick():
        if interrupted:
            raise KeyboardInterrupt
        run_service_tick()

    owns_interrupt = (threading.current_thread() is threading.main_thread()
                      and signal.getsignal(signal.SIGINT) is signal.default_int_handler)
    server.service_actions = stop_or_run_service_tick
    if owns_interrupt:
        signal.signal(signal.SIGINT, record_server_interrupt)
    try:
        server.serve_forever(**serve_options)
    finally:
        if owns_interrupt:
            signal.signal(signal.SIGINT, signal.default_int_handler)


@contextmanager
def _mcp_http_request_ledger_lifetime(connection):
    """Interrupt request-owned ledger reads when the HTTP caller disconnects."""
    import select
    import socket
    import threading
    from .. import config
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_request_scope as ledger_request_scope

    observer_stopped = threading.Event()
    with ledger_request_scope() as request_reads:
        def observe_mcp_peer_abandonment():
            while not observer_stopped.is_set():
                try:
                    readable, _, _ = select.select(
                        [connection], [], [], config.LEDGER_REQUEST_DISCONNECT_POLL_S)
                    if readable:
                        if not connection.recv(MCP_PEER_DISCONNECT_PEEK_BYTES, socket.MSG_PEEK):
                            request_reads.cancel_ledger_request()
                            return
                        observer_stopped.wait(config.LEDGER_REQUEST_DISCONNECT_POLL_S)
                except (OSError, ValueError, TypeError):
                    request_reads.cancel_ledger_request()
                    return

        observer = threading.Thread(target=observe_mcp_peer_abandonment,
                                    name=MCP_PEER_OBSERVER_THREAD_NAME, daemon=True)
        observer.start()
        try:
            yield
        finally:
            observer_stopped.set()
            observer.join()


def project_legacy_mcp_envelope(reader, result, envelope):
    """Apply the declared result contract to a legacy MCP envelope."""
    from .capability_registry import CAPABILITIES
    from .capability_surface_generation import project_capability_result_disclosure

    name = reader.__name__.removeprefix("resolve_")
    matches = [variant for capability in CAPABILITIES for variant in capability.variants
               if variant.reference.rpartition(":")[2] == name]
    if len(matches) != 1:
        raise ValueError(f"Expected one capability declaration for {name}, found {len(matches)}")
    return project_capability_result_disclosure(matches[0], result, envelope)


def capability_gate_eval_history_rows(intent=None, signature=None, path=None):
    """Read gate history through the ledger's registered accessors."""
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_gate_eval_history
    return resolve_read_gate_eval_history(intent=intent, signature=signature, path=path)


def unfinished_call_report_fields(result):
    """The unfinished calls a measured result leaves out: their count and their separate estimate."""
    from spendguard.store.spend_search import unfinished_exposure_of
    unfinished = unfinished_exposure_of(result)
    return unfinished.report_fields() if unfinished.count else {}


def capability_ledger_read_operation(args: dict):
    """Read the local ledger through the bounded library; never open or migrate it."""
    from .. import receipt
    from spendguard.store.spend_search.ledger_read_contracts import LEDGER_EVENTS_TABLE
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_read_metrics as ledger_read_metrics, resolve_read_conversation_spend_since as read_conversation_spend_since, resolve_read_filtered_ledger_count as read_filtered_ledger_count, resolve_read_intent_day_model_billed_split as read_intent_day_model_billed_split, resolve_read_intent_day_token_costs as read_intent_day_token_costs, resolve_read_intent_routing_calls as read_intent_routing_calls, resolve_read_intent_staged_run_evidence as read_intent_staged_run_evidence, resolve_read_ledger_event as read_ledger_event, resolve_read_recent_calls as read_recent_calls, resolve_read_recorded_call_total as read_recorded_call_total, resolve_read_spend_aggregates as read_spend_aggregates, resolve_read_spend_events as read_spend_events
    from ..ledger import USD_COLS
    operation = args.get("operation", LEDGER_READ_OPERATIONS[0])
    path = args.get("path")
    if operation not in LEDGER_READ_OPERATIONS:
        raise ValueError(f"expected operation in {LEDGER_READ_OPERATIONS}")
    if operation == "recorded-call-total":
        total = read_recorded_call_total(path=path, allow_unsettled=args.get("allow_unsettled", False))
        return {"recorded_call_total": total, **unfinished_call_report_fields(total)}
    if operation in ("intent-day-token-costs", "intent-routing-calls",
                     "intent-day-model-billed-split", "intent-staged-run-evidence"):
        if operation == "intent-staged-run-evidence":
            if not args.get("intent") or args.get("cap") is None:
                raise ValueError("intent-staged-run-evidence requires intent and cap")
            result = read_intent_staged_run_evidence(
                args["intent"], args["cap"], path=path)
            return {**result, "batch_rows": [dict(row) for row in result["batch_rows"]]}
        if not args.get("intent_prefix"):
            raise ValueError(f"{operation} requires intent_prefix")
        if operation == "intent-day-token-costs":
            reader = read_intent_day_token_costs
            rows = reader(
                args["intent_prefix"], args.get("since_day"), path=path)
        else:
            reader = (read_intent_routing_calls
                      if operation == "intent-routing-calls"
                      else read_intent_day_model_billed_split)
            rows = reader(args["intent_prefix"], args.get("since"), path=path)
        return project_legacy_mcp_envelope(
            reader, rows, {"complete": True, "returned": len(rows), "rows": [dict(row) for row in rows]})
    if operation == "conversation-spend-since":
        if path is not None:
            raise ValueError("conversation-spend-since uses configured ledger; set SPENDGUARD_HOME instead of path")
        if not args.get("conv") or args.get("since") is None:
            raise ValueError("conversation-spend-since requires conv and since")
        deadline_arguments = {} if args.get("deadline_s") is None else {"deadline_s": args["deadline_s"]}
        spend = read_conversation_spend_since(args["since"], conv=args["conv"], **deadline_arguments)
        return {"conversation_spend_since": spend, **unfinished_call_report_fields(spend)}
    if operation == "metrics":
        return ledger_read_metrics()
    if operation == "count":
        count = read_filtered_ledger_count(
            table=args.get("table", LEDGER_EVENTS_TABLE),
            since=args.get("since"), until=args.get("until"), path=path)
        return project_legacy_mcp_envelope(read_filtered_ledger_count, count, {"count": count})
    if operation == "event":
        event = read_ledger_event(args["event_id"], path=path, table=args.get("table") or LEDGER_EVENTS_TABLE)
        rows = () if event is None else (event,)
    elif operation == "calls":
        rows = read_recent_calls(since=args.get("since"), until=args.get("until"), path=path)
    elif operation == "aggregate":
        rows = read_spend_aggregates(group_by=tuple(args.get("group_by") or ("provider", "day")),
            since=args.get("since"), until=args.get("until"), path=path)
    else:
        rows = read_spend_events(since=args.get("since"), until=args.get("until"), path=path)
    money_columns = frozenset(USD_COLS) | {"cost"}
    rendered = [{key: receipt._money(float(value)) if key in money_columns and value is not None else value
                 for key, value in row.items()} for row in rows]
    envelope = {"complete": True, "returned": len(rendered), "rows": rendered,
                "note": "Actual money and estimated subscription value are separate fields; never summed."}
    if operation == "calls":
        return project_legacy_mcp_envelope(read_recent_calls, rows, {**envelope, **unfinished_call_report_fields(rows)})
    return envelope


# ── tool implementations (each returns a JSON-able dict; the dispatcher wraps it in MCP content) ──

def capability_advise_operation(args: dict):
    """Cost×quality ranking for an intent, from the local `calls` corpus — wraps advise.ranked (the same
    computation the `advise` CLI prints), so the MCP answer and the CLI can never disagree."""
    from .. import advise
    r = advise.ranked(intent=args.get("intent"), as_of=args.get("as_of"))
    caveats = []
    if not r["labeled"]:
        caveats.append("no quality labels yet for this scope — ranked by COST only; run `spendguard reconstruct` "
                       "(or a bakeoff) to earn good% / $-per-good.")
    caveats.append(f"{sum(m['jobs'] for m in r['models'])} jobs; confounds possible — a head-to-head bakeoff on a "
                   "fixed sample confirms it (history proposes, a bakeoff disposes).")
    plan = args.get("plan")
    if plan and r["models"]:
        pick = next((m for m in r["models"] if m["id"] == plan or m["model"] == plan), None)
        if pick and r["pick"] and pick["id"] != r["pick"]:
            best = r["models"][0]
            if r["labeled"] and pick["per_good"] is not None and best["per_good"]:
                caveats.append(f"your plan {pick['id']}: {(pick['per_good']-best['per_good'])/best['per_good']*100:.0f}% "
                               f"costlier per good result than {best['id']}.")
    result = {"scope": r["scope"], "ranked_by": r["metric"], "pick": r["pick"],
              "models": r["models"], "unmeasured_for_intent": r["unmeasured_for_intent"], "caveats": caveats}
    if args.get("intent"):
        result["routing"] = r["routing"]
    return result


def _catalogue():
    """Enumerate authored catalog models, resolving rates through the sole price API."""
    from .. import model_catalog, pricing
    out = []
    for model, record in model_catalog.all_records().items():
        provider = record.get("provider")
        try:
            rates = pricing.price(model, provider=provider)
        except pricing.PriceUnknownError:
            rates = {}
        out.append(dict(id=f"{provider}:{model}", model=model, provider=provider,
                        in_usd_per_m=rates.get("in_"), out_usd_per_m=rates.get("out"),
                        batch_state=rates.get("batch_state"), source="curated",
                        availability=record.get("availability"), successor=record.get("successor")))
    return sorted(out, key=lambda row: (row["provider"] or "~", row["model"]))


def capability_models_operation(args: dict):
    cat = _catalogue()
    return {"count": len(cat), "models": cat,
            "note": "curated + your verified prices. Untried models beyond this are enumerated + measured by a bakeoff."}


def capability_recommend_operation(args: dict):
    """Agentic top-K on the cost×quality frontier for an intent, with an intent-set quality bar. This tool
    SPENDS a small, meta-capped LLM synthesis, so it fails closed if the interpreter is not gated, estimates
    first, and refuses when the estimate exceeds `budget_usd`."""
    from spendguard.manage.admission import admission_accessors
    admission_accessors.resolve_require()   # this tool spends → fail closed if the gate is not enforcing here
    from .. import advisor
    intent, k, qbar = args.get("intent"), int(args.get("k") or 5), args.get("quality_bar")
    est = advisor.recommend_models(intent=intent, k=k, quality_bar=qbar, run=False)
    if est.get("requests", 0) == 0:
        return est                          # no evidence for this intent — nothing to rank, $0
    budget = args.get("budget_usd")
    if budget is not None and est.get("cost", 0.0) > float(budget):
        return {**est, "refused": True,
                "note": f"estimate ~${est['cost']:.4f} exceeds budget_usd ${float(budget):.4f} — not run. Raise budget_usd."}
    from .. import config
    with config.scoped_intent_cap((f"{advisor.META}:recommend", f"{advisor.META}:cold-prior"), budget):
        return advisor.recommend_models(intent=intent, k=k, quality_bar=qbar, run=True)


def capability_bakeoff_operation(args: dict):
    """Measure cost×quality for a candidate slate on a sample of an intent's tasks, so untried models earn a
    $/good. A bakeoff makes REAL, metered workload calls — so it fails closed if not gated, and (crucially) it
    only RUNS when the caller passes an explicit `budget_usd`; without one it returns the ESTIMATE only, never
    spending on its own."""
    from spendguard.manage.admission import admission_accessors
    admission_accessors.resolve_require()   # real spend → fail closed if the gate is not enforcing here
    from .. import bakeoff as _bk
    # `efforts` sweeps the reasoning ladder PER model (finds the cheapest (model, effort) that holds quality);
    # a list or a comma string, both accepted. Omitted → one arm per model at its default effort.
    _eff = args.get("efforts")
    if isinstance(_eff, str):
        _eff = [e for e in _eff.split(",") if e.strip()]
    kw = dict(intent=args.get("intent"), candidates=args.get("candidates"),
              prompts=args.get("prompts"), sample_n=int(args.get("sample_n") or 5), efforts=(_eff or None),
              requirement_aware=bool(args.get("requirement_aware")), adjudicator_model=args.get("adjudicator_model"),
              temperature=args.get("temperature"), top_p=args.get("top_p"), seed=args.get("seed"))
    budget = args.get("budget_usd")
    if budget is None:                       # no budget → NEVER auto-spends; a bakeoff bills real workload $
        est = _bk.bakeoff(run=False, **kw)
        if not est.get("error"):
            est["note"] = ("estimate only — pass budget_usd to actually RUN the bakeoff (it makes real, metered "
                           "calls, preferring $0 lanes where available).")
        return est
    return _bk.bakeoff(run=True, budget_usd=float(budget), **kw)


def capability_stability_operation(args: dict):
    """Measure a model/lane's RUN-TO-RUN variance at PRODUCTION settings — the stability question temperature=0 cannot
    answer. Runs `k` replicates of each prompt on its normal path (the $0 lane at the plan's own sampling, NOT forced
    metered), parses each reply's outcome (by `marker`, e.g. 'DECISION:', when given — a fixed shape, not a judgement),
    and reports stable_frac + the per-label between-run rate band. Replicates spend subscription-plan usage ($0 billed
    on a $0 lane); fails closed if the gate is not enforcing."""
    from spendguard.manage.admission import admission_accessors
    admission_accessors.resolve_require()
    from .. import stability as _st, bakeoff as _bk
    prompts = args.get("prompts")
    if not prompts and args.get("intent"):
        prompts = _bk._sample_prompts(args["intent"], int(args.get("sample_n") or 5))
    if not prompts:
        return {"error": "no prompts — pass `prompts` or an `intent` that has recorded prompts"}
    marker = args.get("marker")
    _parse = (lambda t: t.split(marker, 1)[1].strip() if marker in t else t.strip()) if marker else None
    return _st.measure_stability(prompts, args.get("model"), k=int(args.get("k") or _st.DEFAULT_REPLICATES),
                                 intent=args.get("intent"), system=args.get("system"), parse=_parse)


_VISION_OUT_EST = 1024                        # conservative default OUTPUT tokens for a label envelope (override: max_out_tokens)
_VISION_TIMEOUT_S = 120                        # default per-call deadline so a hung request cannot wedge the tool (override: timeout_s)
_VISION_MAX_TOTAL_IMAGE_BYTES = 48 * 1024 * 1024   # bound TOTAL image bytes per call so a giant batch can't OOM the server


def _image_bytes(images):
    """Total raw bytes of the images (a data: URL by string length, a path by file size), or (None, reason) NAMING
    the first unreadable one. Sized WITHOUT loading pixels, so an oversized batch is refused before it can OOM."""
    import os
    total = 0
    for idx, im in enumerate(images):
        try:
            total += len(im) if (isinstance(im, str) and im.startswith("data:")) else os.path.getsize(im)
        except Exception as e:
            return None, f"image[{idx}] unreadable ({type(e).__name__}: {str(e)[:60]})"
    return total, None


def _vision_cache_paths(model, prompt, images, schema, system):
    """The DURABLE cache location for one vision request, keyed by CONTENT (sha256 of the exact request). A paid
    result is written here before it returns, so a crash after spend does not lose it and an identical re-request
    is served from disk for $0 instead of re-paying — the same idempotence the bulk fan gets from its checkpoint."""
    import hashlib
    import json as _json
    import os
    home = os.environ.get("SPENDGUARD_HOME") or os.path.expanduser("~/.spendguard")
    key = hashlib.sha256(("\x00".join([str(model), str(prompt), _json.dumps(images, sort_keys=True, default=str),
                                        _json.dumps(schema, sort_keys=True, default=str), str(system)]))
                         .encode("utf-8", "replace")).hexdigest()[:32]
    d = os.path.join(home, "vision_cache")
    return d, os.path.join(d, key + ".json")


def capability_vision_operation(args: dict):
    """Run ONE metered VISION call (image(s) + prompt) through the governed adapter. The subscription lanes are
    text-only CLIs, so a vision request rides the metered API (executor='api'), pixel-priced, and is bounded by a
    per-call deadline so a hung request cannot wedge the tool. Estimate-first: with NO budget_usd it returns ONLY
    the estimate (0 spend); pass budget_usd to actually run (refused if the estimate exceeds it). DURABLE +
    idempotent: a paid result is cached by request content (atomic fsync), so a crash after spend does not lose it
    and an identical re-request is served for $0 (pass no_cache=true to force fresh). A dynamic-key MAP schema is
    refused BEFORE any spend (strict → {}); total image bytes are capped before load."""
    from spendguard.manage.admission import admission_accessors
    admission_accessors.resolve_require()    # real spend → fail closed if the gate is not enforcing here
    import json as _json
    import os
    from .. import pricing
    model, prompt = args.get("model"), args.get("prompt")
    images = args.get("images") or []
    schema = args.get("schema") if isinstance(args.get("schema"), dict) else None
    system = args.get("system")
    if not model or not prompt:
        return {"error": "model and prompt are required"}
    if not images:
        return {"error": "images must be a non-empty list of file paths or data: URLs — a vision call needs an image"}
    # SCHEMA guard BEFORE any spend: a dynamic-key map collapses to {} under OpenAI strict mode
    if schema is not None:
        _v = _execution_accessors.resolve_strict_map_violation(schema)
        if _v and _execution_accessors.resolve_provider_for(model) == "openai":
            return {"error": f"schema at {_v} is a dynamic-key map; OpenAI strict mode would return {{}} — use an "
                             f"ARRAY of {{key,value}} objects (e.g. results:[{{id,label}}])"}
    # DURABLE cache: an identical prior request is served for $0 (idempotent), and this is where a paid result lands
    cache_dir, cache_path = _vision_cache_paths(model, prompt, images, schema, system)
    if not args.get("no_cache") and os.path.exists(cache_path):
        try:
            with open(cache_path) as f:
                return {**_json.load(f), "cached": True}
        except Exception:
            pass                             # a corrupt cache line must not block a real call — fall through and re-run
    # SIZE guard BEFORE load (bytes only, no pixels) so an oversized batch is a loud refusal, never an OOM
    total_bytes, bad = _image_bytes(images)
    if bad:
        return {"error": bad}
    if total_bytes > _VISION_MAX_TOTAL_IMAGE_BYTES:
        return {"error": f"images total {total_bytes // 1024}KB exceeds the {_VISION_MAX_TOTAL_IMAGE_BYTES // 1024}KB "
                         f"per-call cap — send fewer/smaller images or downscale"}
    # 0-spend ESTIMATE (pixel-priced input + a conservative output)
    try:
        prov = _execution_accessors.resolve_provider_for(model)
        raw = model.split(":", 1)[1] if ":" in model else model
        loaded = [_execution_accessors.resolve__load_image(i) for i in images]
    except Exception as e:
        return {"error": f"could not load an image ({type(e).__name__}: {str(e)[:80]})"}
    from spendguard.analyze.cost_estimation import ImageTokenRuleMissing
    try:
        in_tok = _execution_accessors.resolve__image_input_tokens(loaded, prov, raw) + (len(prompt) + len(system or "")) // 4
    except ImageTokenRuleMissing as exc:
        result = {"unruled": True, "estimate_usd": None, "n_images": len(images), "note": str(exc)}
        if args.get("budget_usd") is not None:
            result["error"] = f"refused: image tokens are unruled; cannot bound cost against budget_usd: {exc}"
        return result
    out_est = int(args.get("max_out_tokens") or _VISION_OUT_EST)
    _seen = pricing.UNPRICED_SEEN.get(model, 0)
    est = pricing.cost_or_unpriced(model, in_tok, out_est, batch=False, provider=prov)   # records model in UNPRICED_SEEN if no card
    budget = args.get("budget_usd")
    if budget is None:                       # no budget → NEVER auto-spends; a vision call bills the metered API
        return {"estimate_usd": round(est, 6), "in_tok_est": in_tok, "out_tok_est": out_est, "n_images": len(images),
                "note": "estimate only — pass budget_usd to actually RUN this metered vision call (executor='api')."}
    if pricing.UNPRICED_SEEN.get(model, 0) > _seen:   # cost_or_unpriced RECORDED it unpriced → its 0.0 is "no price", not free;
        # a $0 estimate would sail past ANY budget and then spend unbounded (unpriced != free). Consistent with the estimate.
        return {"error": f"refused: {model} is UNPRICED — cannot bound its cost against budget_usd (an unpriced model "
                         f"is not a $0 model)", "estimate_usd": round(est, 6), "unpriced": True}
    if est > float(budget):
        return {"error": f"refused: estimate ${est:.4f} exceeds budget_usd ${float(budget):.4f}", "estimate_usd": round(est, 6)}
    r = _execution_accessors.resolve_vision(model, prompt, images, schema=schema, system=system, sig="mcp-vision",
                        timeout_s=int(args.get("timeout_s") or _VISION_TIMEOUT_S))   # bounded: a hung call cannot wedge
    out = {"text": r.get("text"), "cost": r.get("cost"), "executor": r.get("executor"), "error": r.get("error"),
           "in_tok": r.get("in_tok"), "out_tok": r.get("out_tok"), "estimate_usd": round(est, 6)}
    if not r.get("error") and r.get("text") is not None:   # persist the PAID result so a crash cannot lose it
        try:
            os.makedirs(cache_dir, exist_ok=True)
            tmp = cache_path + ".tmp"
            with open(tmp, "w") as f:
                # raw-write-ok: disposable content-keyed cache entry, write-once and atomic (os.replace below).
                # A cache file has NO prior version to preserve, so config.update_json's backup discipline is moot;
                # a stale/corrupt entry is self-healing (the reader falls through and re-runs).
                _json.dump(out, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, cache_path)       # atomic: a reader never sees a half-written cache entry
        except Exception:
            pass                              # a cache-write failure must not lose the in-hand paid result
    return out


# ── Claude Code spend + compaction tools (read-only, $0). spendguard's own functions PRINT human text, which would
#    corrupt JSON-RPC on stdout — so any handler that calls one wraps it in redirect_stdout(). ─────────────────────
SPEND_OVERVIEW_TOP_INTENT_LIMIT = 5


def _cc_titles():
    try:
        from .. import claudecode
        return claudecode._sidebar_titles()
    except Exception:
        return {}


def _cc_label(conv, titles):
    return titles.get(conv) or (conv or "?")[:40]


def capability_spend_overview_operation(_args: dict):
    from pathlib import Path
    from .. import config
    from spendguard.store.spend_search.ledger_read_contracts import LEDGER_EVENTS_TABLE
    from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_read_table_exists as ledger_read_table_exists, resolve_read_cc_spend_overview as read_cc_spend_overview
    path = config.db_path()
    if (not Path(path).exists()
            or not ledger_read_table_exists(LEDGER_EVENTS_TABLE, path)):
        est = over = sub = api = 0
    else:
        overview = read_cc_spend_overview(path)
        est, over, sub, api = (overview[key] for key in ("est", "over", "sub", "api"))
    # THIRD AXIS: guarded savings (avoided $) + the per-decision value proof. Kept separate — NEVER summed into
    # real-$ or est-value. `counterfactual` (best-value/advisor/compaction) is held apart from `certain` (measured).
    # No except-and-zero here: both readers create their tables if absent, so a fresh install returns real zeros;
    # a genuine failure (a corrupt savings/decisions db) must SURFACE, never be masked as "$0 saved, 0 decisions".
    from .. import guard as _guard
    _sv = _guard.saved_since()
    _dec = _guard.decisions_summary(intent_limit=SPEND_OVERVIEW_TOP_INTENT_LIMIT)
    return {"note": "THREE separate axes, NEVER summed: real $ (money out the door), est-value (plan-covered usage "
                    "worth), and guarded savings (avoided $, with a per-decision proof).",
            "real_usd": {"subscription_base": round(sub, 2), "claude_code_overage": round(over, 2),
                         "api_credits": round(api, 2), "total_real": round(sub + over + api, 2)},
            "est_value_usd": {"claude_code_plan_covered": round(est, 2)},
            "saved_usd": {"total": _sv["total"], "certain": _sv["certain"], "counterfactual": _sv["counterfactual"],
                          "by_source": _sv["by_source"], "decisions": _dec["decisions"],
                          "top_intents_by_saving": _dec["by_intent"]}}


def capability_overage_status_operation(_args: dict):
    from .. import overage
    return overage.current_overage_status()


def capability_top_conversations_operation(args: dict):
    from .capability_thread_capture import route_capability_thread_streams
    import io
    by = (args.get("by") or "est").lower()
    limit = int(args.get("limit") or 10)
    titles = _cc_titles()
    if by in ("overage", "real"):
        from .. import claudecode
        with route_capability_thread_streams(io.StringIO(), None):
            real = claudecode.attribute_overage(top=10 ** 6)
        rows = sorted((real or {}).items(), key=lambda x: -x[1])[:limit]
        return {"ranked_by": "real Claude Code overage $ (reconciled to invoices)",
                "conversations": [{"title": _cc_label(c, titles), "overage_usd": round(v, 2)} for c, v in rows]}
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_cc_top_conversations as read_cc_top_conversations
    rows = read_cc_top_conversations(limit=limit)
    return {"ranked_by": "est-value $ (what the usage is worth at API rates)",
            "conversations": [{"title": _cc_label(c, titles), "est_value_usd": v, "turns": n, "max_context_tokens": mx}
                              for c, v, n, mx in (row.values for row in rows)]}


def capability_conversation_cost_operation(args: dict):
    conv = str(args.get("conversation_id") or "").strip()
    if not conv:
        return {"error": "pass conversation_id (a transcript uuid — from spendguard_top_conversations)"}
    from spendguard.store.spend_search.ledger_read_accessors import resolve_read_cc_conversation_cost as read_cc_conversation_cost
    costs = read_cc_conversation_cost(conv)
    return {"conversation_id": conv, "title": _cc_label(conv, _cc_titles()),
            "est_value_usd_plan_covered": round(costs["est"], 2), "turns": costs["n"],
            "observed_overage_usd_upper_bound": round(costs["over"], 2),
            "note": "est-value and overage are separate axes; overage here is the observable upper bound"}


def capability_compaction_candidates_operation(args: dict):
    from .capability_thread_capture import route_capability_thread_streams
    import io
    from .. import claudecode, compaction
    limit = int(args.get("limit") or 10)
    with route_capability_thread_streams(io.StringIO(), None):
        cands, (k, _kn), stats = claudecode.compaction_candidates(limit=limit)
        snippet = compaction.compact_snippet()
    titles = _cc_titles()
    return {"measured_compaction_ratio_k": k, "scanned": stats.get("examined"), "flagged": stats.get("flagged"),
            "returned": len(cands),
            "candidates": [{"title": _cc_label(c["conv_id"], titles), "current_context_tokens": c["current"], "turns": c["turns"],
                            "reread_usd_per_turn": round(c["recurring_read_usd_per_turn"], 4) if c.get("recurring_read_usd_per_turn") is not None else None,
                            "compacting_saves_usd_per_turn": round(c["saved_usd_per_turn"], 4) if c.get("saved_usd_per_turn") is not None else None}
                           for c in cands],
            "effective_compact_command": snippet,
            "note": "for a tailored, conversation-specific decision run `spendguard claude-code compact --tailor` (gated)"}


def capability_dispatch_state_operation(args: dict):
    from .. import dispatch, lane_queue
    if args.get("id") is not None:
        return lane_queue.queue_row_status(args["id"])
    st = dispatch.admission_state()
    return {"note": ("live ADMISSION + QUEUE + reasoning-cut state (the SAME dispatch.admission_state() the CLI "
                     "`spendguard dispatch` renders — api/MCP/cli parity): the governor's per-key concurrency/rpm/tpm, "
                     "the SELF-CALIBRATED per-vendor limits (learned from 429 + success headers), the durable queue "
                     "depth including PARKED (capacity backpressure), and the deadline-cancel counts (a reasoning call "
                     "cut mid-thought — billed by the provider, invisible to the local ledger). $0, read-only."),
            **st}


def capability_config_operation(_args: dict):
    import os
    from .. import config, config_schema
    knobs = []
    for s in config_schema.SETTINGS:
        if s.get("secret"):
            continue                                     # NEVER expose secrets (API keys etc.) over MCP
        section, key, store, env = s["section"], s["key"], s.get("store", ""), s.get("env")
        try:
            if env and os.getenv(env) is not None:
                cur = os.getenv(env)                     # env override (highest precedence), matching the runtime
            elif isinstance(store, str) and store.startswith("config.json:"):
                cur = config._cfg_get(section, key, s.get("default"))
            else:
                cur = s.get("default")
        except Exception:
            cur = s.get("default")
        knobs.append({"key": "%s.%s" % (section, key), "value": cur, "default": s.get("default"),
                      "env": env, "kind": s.get("kind"), "desc": s.get("desc")})
    return {"note": ("every spendguard config knob (from config_schema — the single source that also drives the CLI "
                     "`config` command and setup), with its CURRENT value, default, env var, kind and description. "
                     "Secrets are omitted. Read-only ($0); change one with the CLI `spendguard config set "
                     "<section.key> <value>` (setting over MCP is deliberately not exposed)."),
            "knobs": knobs}


HEALTH_DEFAULT_RUN = True
HEALTH_DEFAULT_TIMEOUT_S = 20
# Leave time to serialize the completed sweep before the MCP response deadline.
HEALTH_MCP_RESPONSE_RESERVE_S = 1.0

_mcp_health_operation_thread = None
_mcp_health_operation_stop = None   # threading.Event, created with the first operation thread
_mcp_health_operation_threads = []
_mcp_background_start_lock = threading.Lock()


def _reset_mcp_background_threads_in_child():
    global _mcp_health_operation_thread, _mcp_health_operation_stop, _mcp_health_operation_threads
    global _codex_prewarm_thread, _codex_prewarm_stop, _mcp_background_start_lock
    _mcp_health_operation_thread = None
    _mcp_health_operation_stop = None
    _mcp_health_operation_threads = []
    _codex_prewarm_thread = None
    _codex_prewarm_stop = None
    _mcp_background_start_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_mcp_background_threads_in_child)


def stop_mcp_health_operation_thread(deadline=None):
    """Stop health admission and bound every concurrent health join."""
    with _mcp_background_start_lock:
        if _mcp_health_operation_stop is not None:
            _mcp_health_operation_stop.set()
        workers = tuple(_mcp_health_operation_threads)
        if _mcp_health_operation_thread is not None and _mcp_health_operation_thread not in workers:
            workers += (_mcp_health_operation_thread,)
    from spendguard.store.configuration import join_package_exit_thread
    for worker in workers:
        join_package_exit_thread(worker, deadline)


_codex_prewarm_thread = None
_codex_prewarm_stop = None   # threading.Event, created with the prewarm thread


def stop_codex_prewarm_thread(deadline=None):
    """Stop prewarm admission and bound its SDK work."""
    with _mcp_background_start_lock:
        if _codex_prewarm_stop is not None:
            _codex_prewarm_stop.set()
        worker = _codex_prewarm_thread
    from spendguard.store.configuration import join_package_exit_thread
    join_package_exit_thread(worker, deadline)


def health_cli_exception_outcome(exc):
    """Produce the shared outcome when the CLI cannot call the health tool."""
    from .. import reliability
    result = {"causes": [{"kind": "unreviewed", "source": "health call",
                          "reason": f"health call could not run: {exc!r}",
                          "exception_type": type(exc).__name__, "exception_message": str(exc)}]}
    reliability.sweep_outcome(result)
    return result


# name → (description, JSON-Schema for arguments, handler)
def capability_health_operation(args: dict):
    """Bound the complete MCP operation, including persistence and ledger reads."""
    import threading
    import contextvars
    import time
    from .. import reliability
    from spendguard.manage import routing

    response_deadline = time.monotonic() + reliability.HEALTH_OVERALL_DEADLINE_S
    deadline = max(time.monotonic(), response_deadline - HEALTH_MCP_RESPONSE_RESERVE_S)
    reasons = reliability.SweepReasonAccumulator()
    progress = {"settlement_backlog": routing.settlement_backlog_health(),
                "lanes": {}, "metered": {}, "actions": [], "causes": [],
                "warmup_s": None, "lane_scheduling": {}, "partial_reason": "health operation deadline exceeded",
                "summary": {"lanes_up": 0, "lanes_total": 0, "metered_up": 0, "metered_total": 0, "down": []},
                "note": "Health operation exceeded its overall deadline; results are partial."}
    completed = threading.Event()

    def run_health_operation():
        try:
            progress.update(_health_operation_until_deadline(args, deadline, progress, reasons))
        except Exception as exc:
            reasons.record_health_cause("unreviewed", "health operation",
                                        f"health operation failed: {exc!r}", exception=exc)
            progress.update({"error": repr(exc), "partial_reason": f"health operation failed: {exc!r}"})
            progress["causes"] = reasons.snapshot_health_causes()
            progress["outcome_reasons"] = reasons.snapshot_sweep_reasons()
            reliability.sweep_outcome(progress, reasons=reasons)
            logging.getLogger(__name__).exception("Health MCP operation failed")
        finally:
            completed.set()

    global _mcp_health_operation_thread, _mcp_health_operation_stop
    with _mcp_background_start_lock:
        if _mcp_health_operation_stop is None:
            _mcp_health_operation_stop = threading.Event()
        from spendguard.store.configuration import (
            EXIT_PHASE_LEDGER_WORKERS, register_configured_package_exit_stop,
        )
        start_health = not _mcp_health_operation_stop.is_set() and register_configured_package_exit_stop(
            "mcp_health_operations", EXIT_PHASE_LEDGER_WORKERS, stop_mcp_health_operation_thread)
        if start_health:
            _mcp_health_operation_thread = threading.Thread(
                target=contextvars.copy_context().run, args=(run_health_operation,),
                name="spendguard-mcp-health", daemon=True)
            _mcp_health_operation_threads.append(_mcp_health_operation_thread)
            _mcp_health_operation_thread.start()
    if start_health:
        completed.wait(max(0.0, response_deadline - time.monotonic()))
    # After the interpreter-exit stop, no health thread restarts: the unset
    # `completed` falls through to the deadline-exceeded partial result below.
    if not completed.is_set():
        result = {**progress, "causes": list(progress.get("causes", []))}
        for cause in reasons.snapshot_health_causes():
            if cause not in result["causes"]:
                result["causes"].append(cause)
        result["causes"].append({"kind": "unreviewed", "source": "health operation",
                                               "reason": "health operation deadline exceeded"})
        reasons.record_sweep_reason("health operation deadline exceeded")
        result["outcome_reasons"] = reasons.snapshot_sweep_reasons()
        reliability.sweep_outcome(result, reasons=reasons)
        result["note"] = "Health operation exceeded its overall deadline; results are partial."
        return result
    return dict(progress)


def _cached_health_reconciliation_lines(reasons=None):
    # Same read-only cached ledger verdict as doctor: never turn health into a live billing pull.
    try:
        from .. import ledger_sync
        batch_verdict = ledger_sync.cached_batch_verdict()
        batch_health = {"line": ledger_sync.render_batch_completeness_status(batch_verdict), "verdict": batch_verdict}
        cached_ledger_health = ledger_sync.cached_leak_line()
        if cached_ledger_health and cached_ledger_health[0]:
            line, age = cached_ledger_health
            if "% accounted" in line:
                line = line.replace("% accounted", "% dollar coverage of priced batches")
                line += " (cached coverage period may be unspecified)"
            cached_ledger_health = (line, age)
        ledger_health = ({"status": "unknown", "line": "leak status UNKNOWN — run `spendguard doctor --live`",
                          "age_s": None} if cached_ledger_health is None else
                         {"status": "stale" if cached_ledger_health[1] > ledger_sync.LEAK_CACHE_STALE_AFTER_SECONDS else "cached",
                          "line": ("STALE — " if cached_ledger_health[1] > ledger_sync.LEAK_CACHE_STALE_AFTER_SECONDS else "") + (cached_ledger_health[0] or "nothing to compare"),
                          "age_s": cached_ledger_health[1]})
    except Exception as exc:
        if reasons is not None:
            reasons.record_health_cause("unreviewed", "health reconciliation",
                                        f"health reconciliation failed: {exc!r}", exception=exc)
        batch_health = {"line": f"batch completeness: not evaluated — check failed ({exc})", "verdict": None}
        ledger_health = {"status": "unknown", "line": "leak status UNKNOWN — check could not run",
                         "age_s": None, "error": repr(exc)}
    return ledger_health, batch_health


def read_spend_deadletter_review_for_health():
    """Keep the health surface available if a spool cannot be inspected."""
    from spendguard.manage.admission import resolve_spend_event_retry_paths
    from spendguard.store.money_ledger import spend_deadletter_review_health
    try:
        return spend_deadletter_review_health(resolve_spend_event_retry_paths())
    except OSError as exc:
        return {"error": repr(exc)}


def _health_operation_until_deadline(args, deadline, progress, reasons=None):
    from .. import reliability
    if reasons is None:
        reasons = reliability.SweepReasonAccumulator()
    progress["deadletter_review"] = read_spend_deadletter_review_for_health()
    run = args.get("run", HEALTH_DEFAULT_RUN)
    timeout_s = int(args.get("timeout_s") or HEALTH_DEFAULT_TIMEOUT_S)
    # DEGRADE, NEVER CRASH. The reachability surface is the thing you CALL to learn what is healthy, so it must not be
    # the thing that breaks: a code/attr error here (e.g. the skewed-install pricing.OUTPUT_FLOOR AttributeError) returns
    # a LABELLED internal-error result, not a raw exception that blanks the whole tool. sweep() is isolated below; the
    # remediate/persist steps are best-effort and never take down a sweep that already succeeded.
    try:
        res = reliability.sweep(run=run, timeout_s=timeout_s, deadline=deadline, reasons=reasons)
    except Exception as e:
        reasons.record_health_cause("unreviewed", "health sweep",
                                    f"health sweep internal error: {e!r}", exception=e)
        progress["causes"] = reasons.snapshot_health_causes()
        progress["outcome_reasons"] = reasons.snapshot_sweep_reasons()
        logging.getLogger(__name__).exception("Health-check sweep failed")
        failed = {"warmup_s": None, "lane_scheduling": {},
                "partial_reason": f"health sweep internal error: {e!r}", "error": f"health-check internal error: {e!r}",
                "diagnostic": {"exception": repr(e), "traceback": traceback.format_exc()},
                "note": "the reachability surface hit an internal error and DEGRADED (it did not crash); fix the error "
                        "or update a skewed install, then re-run.",
                "lanes": {}, "metered": {}, "actions": [],
                "summary": {"lanes_up": 0, "lanes_total": 0, "metered_up": 0, "metered_total": 0, "down": []}}
        failed["causes"] = reasons.snapshot_health_causes()
        reliability.sweep_outcome(failed, reasons=reasons)
        return failed
    reliability.sweep_outcome(res)
    for reason in res.get("outcome_reasons", []):
        reasons.record_sweep_reason(reason)
    progress.update({"lanes": res["lanes"], "metered": res["metered"], "causes": list(res.get("causes", [])),
                     "warmup_s": res.get("warmup_s"), "lane_scheduling": res.get("lane_scheduling", {}),
                     "partial_reason": res.get("partial_reason"), "outcome_reasons": res.get("outcome_reasons", []),
                     "setup_error": res.get("setup_error")})
    lanes_up = sum(1 for d in res["lanes"].values() if d.get("reachable"))
    met_up = sum(1 for d in res["metered"].values() if d.get("reachable"))
    down = ([f"lane:{k}" for k, d in res["lanes"].items() if not d.get("reachable")]
            + [f"metered:{k}" for k, d in res["metered"].items() if not d.get("reachable")])
    actions = None
    health_diagnostic = None
    health_write_error = None
    health_read_error = None
    try:
        if run and down and args.get("remediate", True):
            actions = reliability.remediate(res, deadline=deadline, reasons=reasons)  # cached agentic fixes share the sweep deadline
        progress.update({"actions": actions or [], "summary": {"lanes_up": lanes_up,
                         "lanes_total": len(res["lanes"]), "metered_up": met_up,
                         "metered_total": len(res["metered"]), "down": down}})
        if run and not res.get("setup_error"):
            stale_hours = reliability.config._cfg_get(
                "reliability", "health_stale_hours", reliability.HEALTH_STALE_DEFAULT_HOURS)
            health_read_error = reliability._read_health_alert_snapshot(stale_hours, reasons=reasons)[2]
            if not health_read_error:
                health_read_error = reliability._attach_deadline_prior_results(res, reasons=reasons)
            if health_read_error:
                reasons.record_sweep_reason(f"health read failed: {health_read_error}")
                progress["health_read_error"] = health_read_error
                reliability.sweep_outcome(progress, read_error=health_read_error)
            if reliability._persist_health_with_reasons(res, actions, reasons) is False:
                health_write_error = "health write failed; results were not persisted"
                reasons.record_sweep_reason(health_write_error)
    except Exception as e:
        health_write_error = f"health remediation or write failed: {e!r}"
        reasons.record_health_cause("unreviewed", "health remediation or write",
                                    health_write_error, exception=e)
        health_diagnostic = {"exception": repr(e), "traceback": traceback.format_exc()}
        logging.getLogger(__name__).exception("Health-check remediation or persistence failed")
        actions = actions or None                         # best-effort: a remediate/persist hiccup never blanks a good sweep
    res["outcome_reasons"] = reasons.snapshot_sweep_reasons()
    reliability.sweep_outcome(res, read_error=health_read_error, write_failed=health_write_error)
    progress["outcome_reasons"] = res["outcome_reasons"]
    progress["causes"] = list(res["causes"])
    if health_read_error:
        progress["health_read_error"] = health_read_error
    if health_write_error:
        progress["health_write_error"] = health_write_error
    ledger_health, batch_health = _cached_health_reconciliation_lines(reasons=reasons)
    if ledger_health and ledger_health.get("error"):
        reasons.record_sweep_reason(f"health reconciliation failed: {ledger_health['error']}")
    res["outcome_reasons"] = reasons.snapshot_sweep_reasons()
    if ledger_health and ledger_health.get("error"):
        res.setdefault("causes", []).append({"kind": "unreviewed", "source": "health reconciliation",
                                            "reason": f"health reconciliation failed: {ledger_health['error']}"})
    for action in actions or []:
        if action.get("timed_out"):
            res.setdefault("causes", []).append({"kind": "unreviewed", "source": "health remediation",
                                                "reason": str(action.get("reason") or "remediation timed out")})
    reliability.sweep_outcome(res, read_error=health_read_error, write_failed=health_write_error, reasons=reasons)
    return {"warmup_s": res.get("warmup_s"), "lane_scheduling": res.get("lane_scheduling", {}),
        "deadletter_review": progress.get("deadletter_review"),
        "partial_reason": res.get("partial_reason") or "; ".join(res["outcome_reasons"]) or None,
            "outcome_reasons": res["outcome_reasons"],
            **{key: res[key] for key in ("causes", "outcome", "status", "partial", "exit_code", "label")},
            **({"setup_error": res["setup_error"]} if res.get("setup_error") else {}),
            **({"health_read_error": health_read_error} if health_read_error else {}),
            **({"health_write_error": health_write_error} if health_write_error else {}),
            **({"diagnostic": health_diagnostic} if health_diagnostic is not None else {}),
            "note": ("live reachability + the FIX for each down resource (agentic, cached) — lanes $0, the metered "
                     "pings cost ~a few $0.0001; each probe is bounded by timeout_s so a dead endpoint fails fast. "
                     + ("The result is also cached so a down lane surfaces in the receipt" if not (health_write_error or res.get("setup_error"))
                        else "The result could not be cached for the receipt") if run
                     else "estimate only (run=false) — $0, no probe"),
            "lanes": res["lanes"], "metered": res["metered"], "ledger": ledger_health,
            "batch_completeness": batch_health,
            "actions": [{"resource": a["resource"], "kind": a["kind"], "reason": a.get("reason"), "issue": a.get("issue"),
                         "fix": a.get("fix"), "command": a.get("command"),
                         **({"timed_out": a["timed_out"]} if "timed_out" in a else {}),
                         **({"diagnostic": a["diagnostic"]} if "diagnostic" in a else {})} for a in (actions or [])],
            "summary": {"lanes_up": lanes_up, "lanes_total": len(res["lanes"]),
                        "metered_up": met_up, "metered_total": len(res["metered"]), "down": down}}


def capability_savings_operation(args: dict):
    from .. import guard
    s = guard.saved_since()
    ds = guard.decisions_summary()
    shed = guard.shed_summary()
    return {"note": ("what spendguard SAVED — a THIRD axis, kept SEPARATE from real-$ spend and est-value and NEVER "
                     "summed into either. 'certain' is measured (cache / cascade / gate-block avoided-spend); "
                     "'counterfactual' is the est saving from best-value / advisor model swaps, each priced vs what "
                     "the caller WOULD have run. 'shed' is substitutable work routed OFF a capped/overage/shed lane: "
                     "avoided_overage_usd is REAL money avoided (a plan on paid overage would have billed), "
                     "quota_preserved_usd is est-value moved to another free lane (NOT real money) — a separate axis, "
                     "never summed with avoided_overage. $0, read-only."),
            "certain_usd": s.get("certain"), "counterfactual_usd": s.get("counterfactual"),
            "total_guarded_usd": s.get("total"), "by_source": s.get("by_source"),
            "decisions": ds.get("decisions"), "saved_by_intent": ds.get("by_intent"),
            "shed": shed}


def capability_version_operation(args: dict):
    """Which spendguard COMMIT this server process is running, the green pointer it should be on, and whether it
    is STALE — the $0 signal behind 'always serve the latest with the best'. A git-SHA compare + a small file
    read; a stale server hands off to a fresh process on its next request (auto-respawn)."""
    import os
    import resource
    from pathlib import Path
    from spendguard.platform._version import __version__
    from .. import config
    from spendguard.platform import platform_accessors as _platform_accessors
    import spendguard.manage.admission.admission_accessors as gate
    # Multiple records: preserve the first version in Python's site lookup order.
    records = _platform_accessors.installed_interpreter_distribution_records()
    return {**_platform_accessors.resolve_release_status(), "pid": os.getpid(),
            "imported_version": __version__,
            "metadata_version": records[0][1] if records else None,
            "http_tool_list_refresh": ("HTTP is stateless and cannot notify clients when tool schemas change. "
                                       "After a server respawn, the tool list may have changed — reconnect "
                                       "and request tools/list again."),
            "gate_enforcing": bool(not config.disabled() and gate.resolve__enforcement_armed()),
            "ledger_path": str(Path(config.db_path()).resolve()),
            **config.report_ledger_connection_counts(),
            "descriptor_soft_limit": resource.getrlimit(resource.RLIMIT_NOFILE)[0]}


def capability_route_cost_operation(args: dict):
    """TRUE-cost batch-vs-lane-vs-combo routing split for an intent at volume N — wraps route_economics.report (the
    same computation the `route-cost` CLI prints), so the MCP answer and the CLI can never disagree. $0."""
    from .. import route_economics
    return route_economics.route_report(args["intent"], int(args["n"]), in_tok=args.get("in_tok"), out_tok=args.get("out_tok"),
                                        lane=args.get("lane"), batch_model=args.get("batch_model"))


def capability_route_realized_operation(args: dict):
    """REALIZED routing history from the calls ledger; read-only and $0, not a projection."""
    from .. import route_realized
    reader = route_realized.route_realized_report
    result = reader(args["intent"], since=args.get("since"),
                    as_of=args.get("as_of"), limit=args.get("limit", 20))
    return project_legacy_mcp_envelope(reader, result, dict(result))


def capability_route_horizon_operation(args: dict):
    """HORIZON plan (item C) for a whole job SET — allocate groups across lane / batch / metered-realtime over the
    plan's reset-window horizon, honouring each group's URGENCY and the SHARED lane budget. Wraps
    route_horizon.horizon_report (the same computation the `route-horizon` CLI prints), so MCP and CLI never disagree. $0."""
    from .. import route_horizon
    return route_horizon.horizon_report(args.get("groups") or [], lane=args.get("lane"),
                                        batch_model=args.get("batch_model"), realtime_model=args.get("realtime_model"))


def capability_plan_queue_operation(args: dict):
    """The $0 PREDICTIVE planner + async BATCH-JOB tracker state — the MCP twin of `spendguard plan-queue`, wrapping
    the same queue_planner.tick() (forecast of which vendor is about to 429, which intents to OFFLOAD to the Batch API
    and how to chunk them, which to PACE) plus _execution_accessors.resolve_status() (open/settled/failed async batch jobs). DECIDES
    only; the drain executes — so this is safe to call any time. $0, read-only arithmetic on live governor + queue state."""
    from .. import queue_planner
    t = queue_planner.tick()
    try:
        t["batch_jobs"] = _execution_accessors.resolve_status()
    except Exception:
        t["batch_jobs"] = {}
    return t


def capability_run_jobs_operation(args: dict):
    """The whole-job contract (whole_job): hand spendguard a SET of jobs + a GOAL and it plans (batch vs lane vs
    metered, capability-matched per schema), budget-gates, executes, and returns. SPEND-SAFE for an agent surface:
    with NO goal.budget_usd it returns the PLAN + estimate ONLY ($0, executed=False) — never an unbounded fan; pass
    goal.budget_usd to EXECUTE (the budget is the estimate-first cap: an over-estimate or an unpriceable group is
    refused before any spend)."""
    from .. import whole_job
    jobs = args.get("jobs") or []
    goal = args.get("goal") if isinstance(args.get("goal"), dict) else {}
    if goal.get("budget_usd") is None:
        p = whole_job.plan_jobs(jobs, goal)
        return {"executed": False, "plan": p["plan"], "est_usd": p["est_usd"],
                "priced_est_usd": p["priced_est_usd"], "unpriced": p["unpriced"], "bad_jobs": p["bad_jobs"],
                "note": "estimate only ($0) — pass goal.budget_usd to EXECUTE (the budget is the cap)."}
    return {"executed": True, **whole_job.run_jobs(jobs, goal)}


def capability_delegate_operation(args: dict):
    """Offload a SELF-CONTAINED subtask through the same two-hop engine as the delegate CLI."""
    from .. import delegate_router
    task = args.get("task")
    files = args.get("files")
    provider = args.get("provider", "auto")
    max_lines = args.get("max_lines")
    execute = bool(args.get("execute", False))
    if not execute:
        return delegate_router.delegate_task(
            task, files=files, intent=args.get("intent"), provider=provider, execute=False, cwd=args.get("cwd"),
            max_lines=max_lines)
    classification = delegate_router.classify_task(task, files=files, provider=provider)
    if classification.get("kind") != "agentic":
        return delegate_router.delegate_task(
            task, files=files, intent=args.get("intent"), provider=provider, execute=True, cwd=args.get("cwd"),
            max_lines=max_lines)
    import os
    cwd = args.get("cwd")
    if cwd is None or not os.path.isabs(os.path.expanduser(os.fspath(cwd))):
        return delegate_router.delegate_task(
            task, files=files, intent=args.get("intent"), provider=provider, execute=True, cwd=cwd,
            max_lines=max_lines)
    from .. import delegate_jobs
    fingerprint = delegate_router.delegate_route_fingerprint(task, files=files, provider=provider,
                                                             max_lines=delegate_router._delegate_result_line_limit(max_lines))
    job_id = delegate_jobs.find_inflight_delegate_job(fingerprint, cwd)
    if job_id is None:
        started = delegate_router.start_delegate_job(
            task, files=files, intent=args.get("intent"), provider=provider, cwd=cwd, max_lines=max_lines)
        if started.get("state") != "running":
            return started
        job_id = started["job_id"]
    return delegate_router.wait_for_delegate_job_handoff(job_id)


def capability_delegate_status_operation(args: dict):
    """Read durable status for an agentic delegate job."""
    from .. import delegate_jobs
    return delegate_jobs.read_delegate_job(args.get("job_id"))


def capability_delegate_result_operation(args: dict):
    """Collect the complete durable result for an agentic delegate job."""
    from .. import delegate_jobs
    return delegate_jobs.read_delegate_job_result(args.get("job_id"))


_tool_ledger_read = capability_ledger_read_operation
_tool_delegate = capability_delegate_operation
_tool_delegate_status = capability_delegate_status_operation
_tool_delegate_result = capability_delegate_result_operation
_tool_version = capability_version_operation
_tool_health = capability_health_operation
_tool_savings = capability_savings_operation
_tool_route_cost = capability_route_cost_operation
_tool_route_realized = capability_route_realized_operation
_tool_route_horizon = capability_route_horizon_operation
_tool_plan_queue = capability_plan_queue_operation
_tool_run_jobs = capability_run_jobs_operation
_tool_advise = capability_advise_operation
_tool_models = capability_models_operation
_tool_recommend = capability_recommend_operation
_tool_bakeoff = capability_bakeoff_operation
_tool_stability = capability_stability_operation
_tool_vision = capability_vision_operation
_tool_spend_overview = capability_spend_overview_operation
_tool_overage_status = capability_overage_status_operation
_tool_top_conversations = capability_top_conversations_operation
_tool_conversation_cost = capability_conversation_cost_operation
_tool_compaction_candidates = capability_compaction_candidates_operation
_tool_dispatch_state = capability_dispatch_state_operation
_tool_config = capability_config_operation


from collections import UserDict as _MCPUserDict
from types import MappingProxyType as _MCPMappingProxyType


class MCPRegistrationInventory(_MCPUserDict):
    """Require the registration door even for direct inventory assignment."""

    def __init__(self):
        from .capability_registry import CAPABILITIES
        from functools import partial
        from .capability_surface_generation import (capability_variant_export_name, capture_capability_tool_call)

        self.__entries = {}
        self.__frozen = False
        self.__legacy = frozenset(
            item["name"] for item in json.loads(
                _mcp_resource_files(__package__).joinpath(MCP_LEGACY_ALLOWLIST_RESOURCE).read_text(encoding="utf-8")
            )["tools"]
        )
        self.__generated = {
            (capability.id, capability_variant_export_name(capability, variant)): partial(
                capture_capability_tool_call, variant)
            for capability in CAPABILITIES
            if next(surface for surface in capability.surfaces if surface.surface == "MCP").absence_classification
            != "DELIBERATE"
            for variant in capability.variants
            if not any(surface == "MCP" for surface, _ in variant.surface_restrictions)
        }

    def generated_mcp_binding(self, capability_id, name):
        return self.__generated[(capability_id, name)]

    @property
    def data(self):
        return _MCPMappingProxyType(self.__entries)

    def register_declared_mcp_entry(self, name, entry, capability_id):
        if self.__frozen:
            raise ValueError("MCP dispatch is frozen")
        permitted = name in self.__legacy if capability_id is None else (capability_id, name) in self.__generated
        if not permitted:
            raise ValueError(f"MCP tool {name!r} is not declared; declare its capability in the registry")
        if capability_id is not None and entry[2] is not self.__generated[(capability_id, name)]:
            raise ValueError(f"MCP tool {name!r} handler is not its generated registry binding")
        if name in self.__entries:
            raise ValueError(f"Duplicate MCP tool {name!r}")
        self.__entries[name] = entry

    def freeze_mcp_inventory(self):
        self.__entries = _MCPMappingProxyType(dict(self.__entries))
        self.__frozen = True
        return self.__entries

    def __setitem__(self, name, entry):
        raise ValueError(f"MCP tool {name!r} must be declared in the registry and registered through the door")


def register_mcp_tool(dispatch, name, entry, *, capability_id=None):
    """Register only a declared capability variant or a named legacy contract."""
    dispatch.register_declared_mcp_entry(name, entry, capability_id)


def mcp_declared_setting_default(section, key):
    """Read a tool setting's declared default when publishing its schema."""
    from ..store.configuration import sections
    return next(setting["default"] for setting in sections()[section] if setting["key"] == key)


def build_registry_mcp_tool_dispatch():
    """Use canonical legacy contracts and additive capability variants."""
    from .capability_cli_projection_models import capability_legacy_mcp_export
    from .capability_registry import MCP_CONTRACTS, resolve_capability_callable
    from .capability_surface_generation import build_generated_capability_tools

    dispatch, coverage = build_generated_capability_tools(register_mcp_tool, MCPRegistrationInventory())
    for contract in MCP_CONTRACTS:
        tool_name, tool_reference, capability_ids = capability_legacy_mcp_export(contract)
        def invoke_legacy_contract(arguments, reference=tool_reference):
            return resolve_capability_callable(reference)(arguments)
        schema = {**contract.schema, "properties": {
            name: {**declaration, "description": declaration.get("description") or
                   f"{name}: {declaration.get('type', 'JSON')} argument for {contract.name}."}
            for name, declaration in contract.schema.get("properties", {}).items()
        }}
        for declaration in schema["properties"].values():
            setting_reference = declaration.pop("default_setting", None)
            if setting_reference is not None:
                declaration["default"] = mcp_declared_setting_default(*setting_reference)
        parameter_docs = "\n".join(
            f"{name}: {declaration['description']}" for name, declaration in schema["properties"].items())
        description = contract.description + ("\nArguments:\n" + parameter_docs if parameter_docs else "\nTakes no arguments.")
        register_mcp_tool(dispatch, tool_name, (description, schema, invoke_legacy_contract))
        for capability_id in capability_ids:
            if capability_id is not None:
                coverage.setdefault(capability_id, []).append(tool_name)
    return dispatch.freeze_mcp_inventory(), coverage


from importlib.resources import files as _mcp_resource_files
from .capability_registry import CAPABILITIES as _MCP_CAPABILITIES
from .capability_surface_generation import capability_variant_export_name as _mcp_variant_name

MCP_LEGACY_ALLOWLIST_RESOURCE = "mcp_legacy_allowlist.json"
MCP_LEGACY_NAMES = frozenset(
    item["name"] for item in json.loads(
        _mcp_resource_files(__package__).joinpath(MCP_LEGACY_ALLOWLIST_RESOURCE).read_text(encoding="utf-8")
    )["tools"]
)
MCP_GENERATED_IDENTITIES = frozenset(
    (capability.id, _mcp_variant_name(capability, variant))
    for capability in _MCP_CAPABILITIES
    if next(surface for surface in capability.surfaces if surface.surface == "MCP").absence_classification != "DELIBERATE"
    for variant in capability.variants
    if not any(surface == "MCP" for surface, _ in variant.surface_restrictions)
)
_TOOLS, CAPABILITY_MCP_COVERAGE = build_registry_mcp_tool_dispatch()
CAPABILITY_MCP_TOOL_IDENTITIES = {
    name: (capability_id, name)
    for capability_id, names in CAPABILITY_MCP_COVERAGE.items() for name in names
}
CAPABILITY_MCP_DISPATCH = {
    identity: _TOOLS[name][2] for name, identity in CAPABILITY_MCP_TOOL_IDENTITIES.items()
}

# ── JSON-RPC / MCP protocol ──

def _ok(rid, result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _err(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _tool_result(payload, is_error=False):
    """An MCP tools/call result: the JSON payload as a text content block (universally readable) AND as
    structuredContent (for clients that consume it typed). isError flags a tool-level failure without breaking
    the protocol frame."""
    return {"content": [{"type": "text", "text": json.dumps(payload, default=str)}],
            "structuredContent": payload if isinstance(payload, dict) else {"result": payload},
            "isError": bool(is_error)}


def _capture_mcp_request_handler(tools):
    def handle(req):
        from ..store.configuration import begin_use, finish_use, use_argument_metadata
        from spendguard.store.spend_search.ledger_read_accessors import resolve_ledger_request_scope as ledger_request_scope
        from spendguard.platform import release_version
        from ..egress import redact
        method = req.get("method") if isinstance(req, dict) else None
        params = (req.get("params") or {}) if isinstance(req, dict) else {}
        name = params.get("name") if isinstance(params, dict) else None
        known_method = method in ("initialize", "initialized", "notifications/initialized",
                                  "ping", "tools/list", "tools/call")
        known_tool = method == "tools/call" and isinstance(name, str) and name in tools
        operation = name if known_tool else method if known_method and method != "tools/call" else "(unknown)"
        arguments = use_argument_metadata(params.get("arguments") or {}) if known_tool else {}
        if operation == "(unknown)":
            arguments["operation"] = {"length": len(name if method == "tools/call" and isinstance(name, str)
                                                    else method if isinstance(method, str) else "")}
        client_info = params.get("clientInfo") if method == "initialize" and isinstance(params, dict) else None
        client_name = client_info.get("name") if isinstance(client_info, dict) else _MCP_USE_CLIENT.get()
        surface = _MCP_USE_SURFACE.get()
        http_status = (HTTPStatus.ACCEPTED if isinstance(req, dict) and "id" not in req
                       else HTTPStatus.OK) if surface == "mcp-http" else None
        state = begin_use(surface, operation, arguments, client_name=client_name,
                          version=release_version, error_scrubber=redact, serving_request=True)
        try:
            response = _dispatch_mcp_request(req, ledger_request_scope())
            if response is None:
                finish_use(state, "ok", http_status=http_status)
            elif "error" in response:
                code = response["error"]["code"]
                finish_use(state, "not found" if code in (-32601, -32602) else "failed",
                           http_status=http_status, error=ValueError("request failed"))
            elif response.get("result", {}).get("isError"):
                finish_use(state, "failed", http_status=http_status, error=RuntimeError("tool error"))
            else:
                finish_use(state, "ok", http_status=http_status)
            return response
        except BaseException as exc:
            finish_use(state, "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed", error=exc)
            raise

    def _dispatch_mcp_request(req, request_ledger_scope):
        """One JSON-RPC request dict → its response dict, or None for a notification (no id → no reply). Pure and
        side-effect-free apart from the tool call itself, so the whole protocol is testable without a live pipe."""
        if not isinstance(req, dict) or req.get("jsonrpc") != "2.0":
            return _err(req.get("id") if isinstance(req, dict) else None, -32600, "invalid JSON-RPC 2.0 request")
        method, rid = req.get("method"), req.get("id")
        is_notification = "id" not in req
        if method == "initialize":
            if not isinstance(req.get("params") or {}, dict):
                return _err(rid, -32602, "invalid params")
            from spendguard.platform._version import __version__
            from spendguard.platform import platform_accessors as _platform_accessors
            client_ver = (req.get("params") or {}).get("protocolVersion")
            _sv = _platform_accessors.resolve_served_sha() or {}
            _ver = __version__ + (f"+{_sv['short']}" if _sv.get("short") else "")
            return _ok(rid, {"protocolVersion": client_ver or PROTOCOL_VERSION,
                             # listChanged: this server may send notifications/tools/list_changed (serve_stdio does,
                             # after its first substantive request) so a client re-fetches tools/list — the path by
                             # which a tool ADDED in an auto-respawn becomes visible without a manual reconnect.
                             "capabilities": {"tools": {"listChanged": True}},
                             "serverInfo": {"name": "spendguard", "version": _ver},
                             # `instructions` is the MCP-standard way a server tells the client how to use it — so the
                             # surface is self-documenting, not something a caller has to reverse-engineer.
                             "instructions": (
                                 "spendguard's model-advisor, answered from THIS machine's own measured LLM usage.\n"
                                 "• spendguard_advise(intent) — rank models you've USED for a job-type by $/good "
                                 "(cost at the quality it held). $0.\n"
                                 "• spendguard_models() — the priced catalogue. $0.\n"
                                 "• spendguard_recommend(intent, k, quality_bar?, budget_usd?) — agentic top-K on the "
                                 "cost×quality frontier; infers how much precision the job needs. SPENDS a small, "
                                 "meta-capped LLM call — it estimates first and refuses over budget_usd.\n"
                                 "• spendguard_bakeoff(intent, candidates, budget_usd?) — measure cost×quality for a "
                                 "SLATE of untried models on a sample of the intent's tasks; records the result so "
                                 "advise/recommend include them after. Makes REAL metered calls — returns an estimate "
                                 "unless you pass budget_usd.\n"
                                 "• spendguard_savings() — the THIRD axis: what spendguard SAVED (certain measured + "
                                 "counterfactual from best-value/advisor swaps), by source. Kept SEPARATE from real-$ and "
                                 "est-value, never summed. $0.\n"
                                 "• spendguard_route_realized(intent, since?, as_of?, limit?) — REALIZED calls-ledger "
                                 "routing history; $0/read-only, distinct from route_cost/route_horizon projections.\n"
                                 "• spendguard_health(run?, timeout_s?) — BOUNDED reachability of every $0 subscription "
                                 "lane + every metered provider; one hung endpoint fails fast (timeout_s), never wedges. "
                                 "Lanes $0, metered pings ~pennies.\n"
                                 "• spendguard_delegate(task, files?, intent?, provider?, execute?) — offload a "
                                 "SELF-CONTAINED subtask to another provider plan; dry-run by default. It does NOT "
                                 "reroute this calling agent's own turns.\n"
                                 "TO MAKE SPENDGUARD PICK FOR YOU on a real call (not just advise): the programmatic API "
                                 "(_execution_accessors.resolve_call / vendor_call) takes reasoning='best-value' with an intent — it resolves "
                                 "the cheapest (model, effort) whose measured quality holds for that intent, and books the "
                                 "saving vs the counterfactual. Learn the per-intent effort with `spendguard effort-titrate "
                                 "<intent>` (CLI, estimate-first).\n"
                                 "An 'intent' is a job-type label (e.g. 'loinc-typing', 'code-review') — the same tag "
                                 "your calls are recorded under. Every result carries its own `note`/`caveats` "
                                 "explaining coverage and what to run next.\n"
                                 "\nSPEND & CONVERSATIONS (from this account's Claude Code transcripts + reconciled "
                                 "invoices — all $0, read-only):\n"
                                 "• spendguard_spend_overview() — REAL $ out the door vs est-value (plan-covered), the "
                                 "two axes kept separate, never summed.\n"
                                 "• spendguard_overage_status() — are we on PAID overage right now (weekly cap hit → "
                                 "billing per-token), plus real overage $ by month.\n"
                                 "• spendguard_top_conversations(by, limit) — what used the tokens, ranked by est-value "
                                 "or by real overage $.\n"
                                 "• spendguard_conversation_cost(conversation_id) — price one conversation.\n"
                                 "• spendguard_compaction_candidates(limit) — conversations expensive to keep alive, "
                                 "the $/turn re-read cost, and the ready-to-paste /compact command to save it.")})
        if method in ("notifications/initialized", "initialized"):
            return None                                    # a notification — acknowledged by silence
        if method == "ping":
            return _ok(rid, {})
        if method == "tools/list":
            return _ok(rid, {"tools": [{"name": n, "description": d, "inputSchema": s} for n, (d, s, _fn) in tools.items()]})
        if method == "tools/call":
            params = req.get("params") or {}
            name = params.get("name")
            entry = tools.get(name)
            if not entry:
                return _err(rid, -32602, f"unknown tool {name!r} — have: {', '.join(tools)}")
            _d, _s, fn = entry
            try:
                with request_ledger_scope:
                    payload = fn(params.get("arguments") or {})
                return _ok(rid, _tool_result(payload))
            except Exception as e:
                # a TOOL failure is reported as an isError result (the model can read it), not a transport error
                return _ok(rid, _tool_result({"error": f"{type(e).__name__}: {e}",
                                              "error_type": type(e).__name__}, is_error=True))
        if is_notification:
            return None                                    # unknown notification → ignore, never reply
        return _err(rid, -32601, f"method not found: {method}")

    return handle


handle = _capture_mcp_request_handler(_TOOLS)


def _auto_respawn_enabled():
    """Should a STALE server exit between requests so the client respawns it on the latest gate-green code? Env
    SPENDGUARD_MCP_AUTO_RESPAWN wins, else config advisor.mcp_auto_respawn. Default ON — this is the whole point
    of 'always serve the latest with the best'. Turn it OFF to pin a process to its current version (e.g. to
    reproduce a bug against a known commit)."""
    import os
    from .. import config
    v = os.getenv("SPENDGUARD_MCP_AUTO_RESPAWN")
    if v is not None:
        return v.strip().lower() not in ("0", "false", "no", "off")
    return bool(config._cfg_get("advisor", "mcp_auto_respawn", True))


def _arm_and_verify_mcp_daemon_gate():
    """Deliberately import and gate core SDKs, independent of import-time auto-install policy."""
    import importlib
    import spendguard.manage.admission.admission_accessors as gate

    gate.resolve_install()
    for sdk_package in gate.resolve_core_gated_sdk_packages():
        try:
            importlib.import_module(sdk_package)
        except ImportError:
            continue
    if not gate.resolve__enforcement_armed():
        raise _admission_refusal_errors.SpendGateRefused(
            "spendguard MCP daemon startup refused: the spend gate is NOT enforcing in this interpreter. "
            f"Interpreter: {sys.executable}. Launch the daemon from a venv with llm-spendguard and the required "
            "LLM SDK extras installed, unset GATE_DISABLE, and run `spendguard doctor` until it reports "
            "`ENFORCING HERE: YES`. SPENDGUARD_NO_AUTOINSTALL may remain set; daemon startup arms explicitly."
        )


MCP_STDIO_FRESHNESS_POLL_SECONDS = 1.0


def _mcp_stdio_input_lines(inp):
    """Yield lines while allowing the serving thread to check freshness when idle."""
    import os
    import select

    try:
        descriptor = inp.fileno()
    except (AttributeError, OSError, ValueError):
        yield from inp
        return
    pending = bytearray()
    while True:
        readable, _, _ = select.select([descriptor], [], [], MCP_STDIO_FRESHNESS_POLL_SECONDS)
        if not readable:
            yield None
            continue
        byte = os.read(descriptor, 1)
        if not byte:
            if pending:
                yield pending.decode(inp.encoding or "utf-8", errors=inp.errors or "strict")
            return
        pending.extend(byte)
        if byte == b"\n":
            yield pending.decode(inp.encoding or "utf-8", errors=inp.errors or "strict")
            pending.clear()


def serve_stdio(inp=None, outp=None):
    """Read newline-delimited JSON-RPC from stdin, write responses to stdout — the MCP stdio transport. Blocking;
    ends on EOF. A malformed line gets a parse-error reply and the loop continues (one bad frame never kills the
    server).

    DRAIN-AND-CUTOVER (auto-respawn): after each response is flushed — so we are BETWEEN requests with nothing in
    flight — if a newer gate-green commit has been deployed AND a fresh process would actually serve it
    (release.should_respawn, which is loop-safe), the server EXITS. The MCP client respawns it on its next request,
    now running the latest code. Exiting here (never mid-request) means no request is dropped. This is what makes
    'always serve the latest' true for a long-running stdio server; disable with SPENDGUARD_MCP_AUTO_RESPAWN=0."""
    _arm_and_verify_mcp_daemon_gate()
    from spendguard.platform import platform_accessors as _platform_accessors
    from ..launchd_labels import MCP_STDIO_LAUNCHD_LABEL
    _platform_accessors.resolve_register_consumer(role=_platform_accessors.CONSUMER_ROLE_DAEMON,
                            supervision_mode=_platform_accessors.SUPERVISION_LAUNCHD,
                            supervision_ref=MCP_STDIO_LAUNCHD_LABEL)
    inp = inp or sys.stdin
    outp = outp or sys.stdout
    respawn_on_deploy = _auto_respawn_enabled()
    announced = False
    client_name = None
    for line in _mcp_stdio_input_lines(inp):
        if line is None:
            if _auto_respawn_enabled() and _platform_accessors.resolve_should_respawn():
                return
            continue
        if not line.strip():
            continue
        try:
            req = json.loads(line)
        except Exception as e:
            outp.write(json.dumps(_err(None, -32700, f"parse error: {e}")) + "\n"); outp.flush()
            continue
        if isinstance(req, dict) and req.get("method") == "initialize":
            params = req.get("params")
            client_info = params.get("clientInfo") if isinstance(params, dict) else None
            if isinstance(client_info, dict):
                client_name = client_info.get("name")
        client_token = _MCP_USE_CLIENT.set(client_name)
        try:
            resp = handle(req)
        finally:
            _MCP_USE_CLIENT.reset(client_token)
        if resp is not None:
            outp.write(json.dumps(resp, default=str) + "\n"); outp.flush()
        if respawn_on_deploy and _platform_accessors.resolve_should_respawn():
            st = _platform_accessors.resolve_release_status()
            sys.stderr.write("[spendguard] mcp: a newer green commit was deployed (%s vs served %s) — exiting to "
                             "hand off to a fresh process on the latest code.\n"
                             % ((st.get("green") or {}).get("short"), (st.get("served") or {}).get("short")))
            sys.stderr.flush()
            return
        # NUDGE THE CLIENT TO RE-LIST TOOLS ONCE — so a tool ADDED since it cached tools/list (e.g. because this
        # process just auto-respawned onto newer code) appears WITHOUT a manual reconnect. Sent only after the
        # first SUBSTANTIVE request, never during the initialize/initialized handshake, as an MCP
        # notifications/tools/list_changed (we advertised capabilities.tools.listChanged). Harmless if the client
        # re-lists on its own or ignores it. Skipped above when we are handing off — the fresh process announces.
        _method = req.get("method") if isinstance(req, dict) else None
        if not announced and _method not in (None, "initialize", "initialized", "notifications/initialized"):
            outp.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}) + "\n")
            outp.flush()
            announced = True


def register_client(remove=False, *, _tools=_TOOLS):
    """Register (or unregister) spendguard as a stdio MCP server in the Claude Code client config, so its tools
    are reachable from every repo. Mirrors exactly how symgrep / 7thsense / ccwatch are registered — a top-level
    `mcpServers` entry in ~/.claude.json — and both the executable path (via receipt._spendguard_bin, resolved
    from the running install, never hardcoded) and the write (via config.update_json: atomic + emacs-style backup
    + never silently clobbering an unparseable file) are borrowed from the code that already does this well."""
    import pathlib

    from .. import config
    from ..receipt import _spendguard_bin

    p = pathlib.Path.home() / ".claude.json"
    key = "spendguard"
    if remove and not p.exists():
        print(f"nothing to remove — {p} does not exist")
        return 0

    def mutate(cfg):
        servers = cfg.setdefault("mcpServers", {})
        if remove:
            servers.pop(key, None)
        else:
            # `spendguard mcp` runs the stdio server on the SAME (gated) interpreter that owns this executable,
            # so the spend-capable advisor tools stay under the gate.
            servers[key] = {"type": "stdio", "command": _spendguard_bin(), "args": ["mcp"], "env": {}}
        return cfg

    # update_json returns None when it DECLINES the write (e.g. the existing config won't parse — it is left
    # intact rather than clobbered). Report that honestly instead of claiming a success that didn't happen.
    written = config.update_json(p, mutate, reason=("unregister" if remove else "register") + " spendguard MCP server")
    if written is None:
        print(f"could NOT update {p} (it exists but does not parse as JSON — left untouched). "
              f"Fix or remove that file, then re-run.")
        return 1
    if remove:
        print(f"unregistered spendguard MCP server from {p}")
    else:
        print(f"registered spendguard MCP server in {p}  (command: {_spendguard_bin()} mcp)")
        print(f"  → restart Claude Code (or reconnect MCP) to pick up all {len(_tools)} tools")
    return 0


def _prewarm_codex_daemon():
    try:
        import threading

        from ..manage.token_operations import token_operations_accessors

        if not _execution_accessors.resolve__daemon_enabled():
            return

        def _run():
            try:
                token_operations_accessors.resolve_ensure_running()
                print("[spendguard] codex app-server daemon pre-warmed", file=sys.stderr, flush=True)
            except Exception as err:
                print(f"[spendguard] codex daemon pre-warm failed (non-fatal): {str(err)[:80]}",
                      file=sys.stderr, flush=True)

        global _codex_prewarm_thread, _codex_prewarm_stop
        if _codex_prewarm_stop is not None and _codex_prewarm_stop.is_set():
            # After the interpreter-exit stop, no pre-warm thread restarts.
            return
        print("[spendguard] pre-warming codex app-server daemon (background)…", file=sys.stderr, flush=True)
        with _mcp_background_start_lock:
            if _codex_prewarm_stop is None:
                _codex_prewarm_stop = threading.Event()
            from spendguard.store.configuration import (
                EXIT_PHASE_LEDGER_WORKERS, register_configured_package_exit_stop,
            )
            if _codex_prewarm_stop.is_set() or not register_configured_package_exit_stop(
                    "codex_prewarm", EXIT_PHASE_LEDGER_WORKERS, stop_codex_prewarm_thread):
                return
            _codex_prewarm_thread = threading.Thread(target=_run, name="spendguard-codex-prewarm", daemon=True)
            _codex_prewarm_thread.start()
    except Exception as err:
        print(f"[spendguard] codex daemon pre-warm failed (non-fatal): {str(err)[:80]}",
              file=sys.stderr, flush=True)


def mcp_http_transport_response(request, response):
    """Do not promise notifications on stateless HTTP's request/response-only transport."""
    if isinstance(request, dict) and request.get("method") == "initialize" and response:
        response["result"]["capabilities"]["tools"]["listChanged"] = False
    return response


def build_mcp_http_handler():
    """The `POST /mcp` request handler for the warm HTTP daemon, as a module-level factory so the exact
    over-the-wire response SHAPE is testable without binding the real :4913 daemon or pre-warming codex. Routes
    every POST through the SAME handle() as the stdio transport (stdio + http stay in lockstep)."""
    _arm_and_verify_mcp_daemon_gate()
    from http.server import BaseHTTPRequestHandler

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):            # structured use records live in the configured home
            pass

        def do_HEAD(self):
            """Advertise a mutation-free attestation protocol without dispatch or self-heal."""
            from ..store.configuration import begin_use, finish_use
            from spendguard.platform import release_version
            from ..egress import redact
            state = begin_use("mcp-http", "HEAD", {"route": {"length": len(self.path)}},
                              version=release_version, error_scrubber=redact, serving_request=True)
            status = HTTPStatus.OK if self.path.rstrip("/") == "/mcp" else HTTPStatus.NOT_FOUND
            try:
                self.send_response(status)
                if status == HTTPStatus.OK:
                    self.send_header(MCP_READ_ONLY_ATTESTATION_HEADER, MCP_READ_ONLY_ATTESTATION_HEADER_VALUE)
                self.send_header(HTTP_CONTENT_LENGTH_HEADER, str(0))
                self.end_headers()
            except BaseException as exc:
                finish_use(state, "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed", error=exc)
                raise
            else:
                finish_use(state, "ok" if status == HTTPStatus.OK else "not found", http_status=status)

        def _send(self, body, code=HTTPStatus.OK):
            data = (body or "").encode("utf-8")
            self.send_response(code)
            self.send_header(HTTP_CONTENT_TYPE_HEADER, JSON_CONTENT_TYPE)
            self.send_header(HTTP_CONTENT_LENGTH_HEADER, str(len(data)))
            self.end_headers()
            if data:
                self.wfile.write(data)

        def _send_accepted(self):
            # A JSON-RPC NOTIFICATION (e.g. notifications/initialized) carries NOTHING to return. Per the MCP
            # Streamable HTTP transport, a POST that contains only notifications/responses MUST be answered with
            # `202 Accepted` and NO body — and crucially NOT a `200` with an empty `application/json` body. A
            # strict client (codex's app-server rmcp `StreamableHttpClientWorker`) that sees
            # `200 + Content-Type: application/json` will try to serde_json-parse the body; zero bytes then raise
            # "Deserialize error: EOF while parsing a value at line 1 column 0, when send initialized notification",
            # the rmcp transport worker quits fatally ("Transport channel closed"), and the app-server reconnects
            # in a loop (the warm-daemon churn). A bare 202 tells the client there is nothing to read.
            self.send_response(HTTPStatus.ACCEPTED)
            self.send_header(HTTP_CONTENT_LENGTH_HEADER, str(0))
            self.end_headers()

        def do_POST(self):
            from ..store.configuration import begin_use, finish_use
            from spendguard.platform import release_version
            from ..egress import redact
            if self.path.rstrip("/") != "/mcp":
                state = begin_use("mcp-http", "POST", {"route": {"length": len(self.path)}},
                                  version=release_version, error_scrubber=redact, serving_request=True)
                self._send(json.dumps(_err(None, -32601, "not found: POST /mcp")), HTTPStatus.NOT_FOUND)
                finish_use(state, "not found", http_status=HTTPStatus.NOT_FOUND)
                return
            try:
                n = int(self.headers.get(HTTP_CONTENT_LENGTH_HEADER) or 0)
                req = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            except Exception as e:
                state = begin_use("mcp-http", "POST /mcp", version=release_version, error_scrubber=redact,
                                  serving_request=True)
                self._send(json.dumps(_err(None, -32700, f"parse error: {e}")))
                finish_use(state, "failed", http_status=HTTPStatus.OK, error=e)
                return
            token = _MCP_USE_SURFACE.set("mcp-http")
            try:
                with _mcp_http_request_ledger_lifetime(self.connection):
                    resp = mcp_http_transport_response(req, handle(req))
            finally:
                _MCP_USE_SURFACE.reset(token)
            if isinstance(req, dict) and JSON_RPC_ID_MEMBER not in req:
                self._send_accepted()          # NEVER a 200 with an empty application/json body (kills strict rmcp)
            else:
                self._send(json.dumps(resp, default=str))

    return _Handler


def serve_http(host="127.0.0.1", port=4913):
    """MCP over HTTP (stdlib, stateless POST /mcp → the SAME handle() the stdio transport uses) — one WARM daemon every
    session CONNECTS to via urllib instead of spawning a `spendguard mcp` stdio copy per session (the per-session
    spawn that accumulates). Dependency-free (http.server), matching spendguard's portable surfaces and ccwatch's
    in-board /mcp. Threaded so concurrent clients are independent; each request is self-contained (no session state).
    Carries the SAME deploy self-heal as serve_stdio: after a response is flushed (between requests, nothing in
    flight), if a newer green commit was deployed the process exits so the supervisor respawns it on the latest code."""
    from .mcp_fd_lifecycle import (mcp_descriptor_policy, raise_mcp_descriptor_soft_limit,
                                   enforce_mcp_descriptor_headroom, MCPDescriptorPressureError,
                                   service_mcp_spend_deadletters)
    target, fraction, poll_interval = mcp_descriptor_policy()
    raise_mcp_descriptor_soft_limit(target)
    service_mcp_spend_deadletters()
    handler_class = build_mcp_http_handler()
    from http.server import ThreadingHTTPServer
    from spendguard.platform import platform_accessors as _platform_accessors
    from ..launchd_labels import MCP_HTTP_LAUNCHD_LABEL
    _platform_accessors.resolve_register_consumer(role=_platform_accessors.CONSUMER_ROLE_DAEMON,
                            supervision_mode=_platform_accessors.SUPERVISION_LAUNCHD,
                            supervision_ref=MCP_HTTP_LAUNCHD_LABEL)
    _prewarm_codex_daemon()
    class DescriptorGuardedMCPHTTPServer(DrainableThreadedHTTPServer, ThreadingHTTPServer):
        def service_actions(self):
            from spendguard.platform import platform_accessors as _platform_accessors
            if _auto_respawn_enabled():
                _platform_accessors.resolve_exit_if_stale(
                    logging.getLogger(__name__).warning, can_exit=self.close_if_idle)
            enforce_mcp_descriptor_headroom(fraction)
            service_mcp_spend_deadletters()

    with DescriptorGuardedMCPHTTPServer((host, port), handler_class) as server:
        try:
            serve_http_until_interrupted(server, poll_interval=poll_interval)
        except MCPDescriptorPressureError:
            logging.getLogger(__name__).exception("Stopping MCP HTTP daemon for supervised descriptor recovery")


def cmd(argv=None, *, install_http=None, migrate_http=None):
    import argparse
    ap = argparse.ArgumentParser(prog="spendguard mcp",
                                 description="spendguard's tools over MCP: the model-advisor plus read-only spend & "
                                             "compaction queries. Default stdio JSON-RPC; --http serves one WARM "
                                             "daemon sessions connect to. Register with `spendguard install-mcp`.")
    add_registered_cli_argument(ap, 'mcp/mcp_server.cmd/ap/--http')
    import os as _os
    add_registered_cli_argument(ap, 'mcp/mcp_server.cmd/ap/--host', default=_os.environ.get('SPENDGUARD_MCP_HOST', '127.0.0.1'))
    add_registered_cli_argument(ap, 'mcp/mcp_server.cmd/ap/--port', type=int, default=int(_os.environ.get('SPENDGUARD_MCP_PORT', '4913')))   # family: 4900 ccwatch · 4910 7thsense · 4911 symgrep · 4912 honestreview · 4913 spendguard
    add_registered_cli_argument(ap, 'mcp/mcp_server.cmd/ap/--install-http')
    add_registered_cli_argument(ap, 'mcp/mcp_server.cmd/ap/--migrate-http')
    add_registered_cli_argument(ap, 'mcp/mcp_server.cmd/ap/--apply')
    args = ap.parse_args(argv)
    if sum((args.http, args.install_http, args.migrate_http)) > 1:
        ap.error("--http, --install-http and --migrate-http are mutually exclusive")
    if args.apply and not args.migrate_http:
        ap.error("--apply requires --migrate-http")
    if args.install_http or args.migrate_http:
        if install_http is None or migrate_http is None:
            ap.error("HTTP service management requires the CLI entrypoint")
        from ..platform.host_scheduler_boundary import HostSchedulerAuthority
        authority = HostSchedulerAuthority()
        result = (install_http(port=args.port, authority=authority) if args.install_http
                  else migrate_http(apply=args.apply, authority=authority))
        print(json.dumps(result, indent=2, default=str))
        return 0
    if args.http:
        # WARM SHARED DAEMON = SINGLETON (one per port): a second start detects the incumbent (flock) and exits 0, so a
        # supervisor can (re)start it idempotently, never racing http.server into a bind "address already in use".
        from .. import config
        try:
            _cm = config.single_instance_lock(f"spendguard-mcp-http-{args.port}")
        except Exception:
            _cm = None
        if _cm is not None:
            with _cm as _got:
                if not _got:
                    sys.stderr.write(f"spendguard mcp: a warm HTTP daemon is already serving on :{args.port} — not "
                                     f"starting a second (the warm daemon is a singleton; connect to the running one).\n")
                    return 0
                serve_http(args.host, args.port)
        else:
            serve_http(args.host, args.port)
        return 0
    serve_stdio()
    return 0
