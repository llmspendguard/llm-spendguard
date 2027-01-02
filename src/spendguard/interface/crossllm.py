"""`spendguard.ask` — the ONE stable way to run a cross-LLM query, so external callers never reach into
vendor_call internals to fan out across models.

(The module is `crossllm` and the function is `ask`: a module named `ask` would be SHADOWED in the package
namespace by `from .crossllm import ask`, the exact module-vs-function collision the estimate/estimate_cost
note in __init__ exists to prevent. The public surface is the function `spendguard.ask`.)

This is the public surface over the primitives that already exist (`_execution_accessors.resolve_fan_out` / `first_ok` /
`consensus`) plus the two things every real cross-LLM caller re-implements badly:

  1. ESTIMATE-FIRST ADMISSION. Before firing, estimate the metered spend (lanes are $0 and excluded); if a
     `budget_usd` is given and the estimate exceeds it, REFUSE with the number instead of spending and finding
     out. Spend is a scheduling input, not just an after-the-fact record.
  2. AN HONEST RESULT. `AskResult` exposes the answers that came back, per-vendor coverage, and `complete` —
     and NEVER lets a truncated/empty/errored call be read as an answer (it inherits vendor_call's Result.text
     invariant). A caller cannot accidentally count a failure as a reviewer.

Concurrency/rate limiting is automatic: every call routes through the dispatch governor (dispatch.py), so
`ask` over many items at once queues per vendor/lane instead of thrashing. The caller does nothing for that.

    import spendguard
    r = spendguard.ask("Review this file for bugs.\n\n" + src,
                       vendors=["anthropic:claude-opus-4-8", "openai:gpt-5.5",
                                "moonshot:kimi-k3", "zai:glm-5.3"],
                       schema=FINDINGS_SCHEMA, budget_usd=0.50)
    if not r.complete:
        print("partial coverage:", r.by_vendor)     # honest — some vendors may have failed
    for text in r.answers:                          # only OK results; failures are never in here
        ...
"""
import spendguard.manage.admission.spend_refusal_error as _admission_refusal_errors
from spendguard.generate.execution import execution_accessors as _execution_accessors

from .capability_cli_parsing import add_registered_cli_argument
from .. import pricing, config
from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors

# Named defaults (a value with a name, overridable per call) — never a literal at a call site.
_DEFAULT_DEADLINE_S = 200.0        # per-vendor default when the caller names none; time_budget refines it per model
_BUDGET_EST_OUTPUT_TOKENS = 4000   # OUTPUT tokens, PRE-FLIGHT COST ESTIMATE ONLY — NOT a send-time max_tokens cap, and
                                   # NOT any input bound. The real call floors OUTPUT at _execution_accessors.TOKEN_FLOOR (32k) and the
                                   # ledger bills ACTUAL tokens; this figure only prices the fan-out before it runs.
_CHARS_PER_TOKEN = 4               # rough INPUT-token proxy for that same estimate; the real input count is metered downstream


class BudgetRefused(_admission_refusal_errors.SpendGateRefused):
    """The estimated metered cost of this fan-out exceeds the caller's `budget_usd`. Raised BEFORE any spend —
    the estimate-first rail, applied to a cross-LLM query. Carries the estimate and the breakdown.

    Subclasses SpendGateRefused ON PURPOSE: a budget refusal IS a deliberate spend refusal, so it must propagate
    through every fail-open / degrade handler by CONSTRUCTION (the doctrine in _admission_refusal_errors.SpendGateRefused), not by being
    remembered in an enumerated `except (…)` tuple that drifts. gate.deliberate_stop_types() therefore covers it
    automatically, and a handler catching SpendGateRefused now catches an over-budget refusal too."""

    def __init__(self, estimate, budget, detail):
        self.estimate, self.budget, self.detail = estimate, budget, detail
        # An unpriced metered vendor (detail value None) is refused for a DIFFERENT reason than an over-budget
        # estimate: the cost is UNKNOWN, not merely too high, so say so honestly rather than implying "$0 > budget".
        self.unpriced = [v for v, c in detail.items() if c is None]
        why = (f"UNKNOWN price for metered vendor(s) {self.unpriced} — the estimate cannot bound the spend"
               if self.unpriced else
               f"estimated metered cost ${estimate:.4f} exceeds budget ${budget:.4f}")
        super().__init__(
            f"{why} — refusing before spend (budget ${budget:.4f}). Per-vendor est: {detail}. "
            f"Raise budget_usd, drop the vendor, sync-prices for it, or route it to a $0 lane.")


class ModelPreflightRefused(_admission_refusal_errors.SpendGateRefused):
    """A named model id is NOT callable as written — STALE (renamed), UNPRICED, or an UNKNOWN provider — refused
    BEFORE any spend, the model-validity twin of BudgetRefused. A batch that would otherwise pay for a whole run of
    failures (the gemini-3-flash → gemini-3-flash-preview case) stops HERE with each bad id and its fix. Subclasses
    SpendGateRefused so it propagates through every fail-open handler by construction, and carries the preflight rows."""

    def __init__(self, bad_rows):
        self.bad = list(bad_rows)
        detail = "; ".join(f"{r.get('spec')}: {r.get('note')}" for r in self.bad)
        super().__init__(f"refusing before spend — {len(self.bad)} model id(s) not callable as written: {detail}")


def _preflight_partition(vlist):
    """Preflight every named model and split (usable, unmet) — the HONEST-PARTIAL gate. `usable` is the subset
    callable AS WRITTEN (served + priced), in the caller's order; `unmet` is the model_preflight rows for the rest
    (stale / unpriced / unknown), each carrying its fix. ask() then calls only the usable models and marks each
    unmet one in the result (PREFLIGHT_UNMET) — one bad id no longer refuses the WHOLE cross-LLM batch; the batch
    is refused only when NOTHING is callable. Re-checked on EVERY call, never memoized, so a mid-process change is
    caught on the next call. Cheap: served_check is cache-first ($0) and a clean served id makes no agentic call."""
    import spendguard.manage.admission.admission_accessors as model_preflight
    resolved = {}
    decisions = {}
    for vendor, requested in vlist:
        decision = {}
        resolved[(vendor, requested)] = _execution_accessors.resolve_request_model_successor(vendor, requested, decision, kind="chat")
        decisions[(vendor, requested)] = decision
    rows = {r.get("spec"): r for r in model_preflight.resolve_preflight_models(
        [f"{v}:{resolved[(v, m)]}" for v, m in vlist])}
    usable, unmet = [], []
    for v, m in vlist:
        decision = decisions[(v, m)]
        r = rows.get(f"{v}:{resolved[(v, m)]}")
        if decision.get("error"):
            unmet.append({"spec": f"{v}:{m}", "provider": v, "model": m, "usable": False, **decision})
            continue
        if r and not r.get("usable") and r.get("price") is None:
            try:
                pricing.price_or_estimated_bound(resolved[(v, m)], v)
            except KeyError:
                pass
            else:
                r = {**r, "usable": True}
        if r is None or r.get("usable"):     # no row is not a NO — let the actual call surface it, don't drop silently
            usable.append((v, m))
        else:
            unmet.append(r)
    return usable, unmet


def _inject_unmet(fan, unmet_rows):
    """Append an honest PREFLIGHT_UNMET coverage row for each model that failed preflight (never called, never
    spent), so the caller sees in by_vendor WHICH model was skipped and why. mode='all' → `complete` goes False
    (not every requested vendor answered); mode='first' → completeness stays need-met (an uncalled model cannot
    un-meet it). The un-called models cost $0 and carry no text (the Result invariant holds)."""
    for r in unmet_rows:
        res = _execution_accessors.Result(_execution_accessors.PREFLIGHT_UNMET, r.get("provider") or "?", r.get("model") or "?",
                                 error=r.get("error") or r.get("note") or "not callable as written (failed preflight)",
                                 substitution_notice=r.get("substitution_notice"))
        fan["results"].append(res)
        fan["failed"].append(res)
    if unmet_rows and "need" not in fan:     # 'need' present ⇒ mode='first'; absent ⇒ mode='all'
        fan["n"] = len(fan["results"])
        fan["complete"] = (fan["n_ok"] == fan["n"])
    return fan


def _parse_vendors(vendors):
    """Accept ["vendor:model", ...] or [("vendor","model"), ...]; return [(vendor, model)]. A model id may itself
    contain ':' (some providers namespace) — only the FIRST ':' splits vendor from model."""
    out = []
    for v in vendors:
        if isinstance(v, (tuple, list)):
            if len(v) != 2:
                raise ValueError(f"vendor spec {v!r} must be (vendor, model)")
            out.append((str(v[0]).strip(), str(v[1]).strip()))
        elif isinstance(v, str) and ":" in v:
            vendor, model = v.split(":", 1)
            out.append((vendor.strip(), model.strip()))
        else:
            raise ValueError(f"vendor spec {v!r} must be 'vendor:model' or (vendor, model)")
    if not out:
        raise ValueError("ask() needs at least one vendor — pass vendors=['vendor:model', ...] or set a default "
                         "panel in config `ask.default_vendors` (env SPENDGUARD_ASK_DEFAULT_VENDORS)")
    return out


def _default_vendors():
    """The configured default panel ('vendor:model,vendor:model' in config `ask.default_vendors`, or env
    SPENDGUARD_ASK_DEFAULT_VENDORS), or []. NO hardcoded model ids — spendguard does not presume a model
    catalogue; a deployment names its own panel ONCE and then callers can omit `vendors` and just pick a count."""
    import os
    raw = os.environ.get("SPENDGUARD_ASK_DEFAULT_VENDORS")
    if raw is None:
        try:
            from .. import config
            raw = config._cfg_get("ask", "default_vendors", None)
        except Exception:
            raw = None
    return [v.strip() for v in str(raw).split(",") if v.strip()] if raw else []


def _is_metered(vendor):
    """True when this vendor is NOT riding an active $0 subscription lane — i.e. the call actually bills.
    A lane ($0, kind=subscription) contributes nothing to the budget estimate."""
    try:
        return not _execution_accessors.resolve__lane_for((vendor or "").strip().lower())
    except Exception:
        return True                    # unknown → treat as metered (conservative: never under-count a budget)


def _estimate_metered(vlist, prompt, system, est_output_tokens, price_basis=None):
    """(total_usd, {vendor:usd|None}, [unpriced_vendor]) — the zero-spend pre-flight estimate of the metered
    vendors only. Lanes are $0 and omitted; a metered vendor whose price can't be looked up gets detail None and
    is listed in `unpriced` (so a budget guard can refuse rather than read the gap as $0). Deliberately coarse
    and slightly high (a budget guard, not the ledger): a fixed output figure, a char/4 input proxy."""
    in_tok = (len(prompt or "") + len(system or "")) // _CHARS_PER_TOKEN
    out_tok = int(est_output_tokens or _BUDGET_EST_OUTPUT_TOKENS)
    detail, total, unpriced = {}, 0.0, []
    for vendor, model in vlist:
        if not _is_metered(vendor):
            detail[vendor] = 0.0
            continue
        try:
            decision = {}
            used = _execution_accessors.resolve_request_model_successor(vendor, model, decision, kind="chat")
            if decision.get("error"):
                raise ValueError(decision["error"])
            try:
                raw = pricing.realtime_cost(used, in_tok, out_tok, provider=vendor)
            except KeyError:
                raw = None
            basis = None
            if raw is None:
                card, basis = pricing.price_or_estimated_bound(used, vendor)
                raw = pricing.price_card_token_cost(card, in_tok, out_tok, 0, False, model=used)
            if price_basis is not None:
                price_basis[vendor] = basis
        except Exception:
            raw = None
        if raw is None:
            # UNKNOWN price on a metered vendor. Estimating it as $0 (the old `or 0.0`) would let a budget_usd
            # guard PASS and then spend without bound — an unverifiable cost is not a $0 cost. Mark it unpriced so
            # ask() refuses when a budget is set.
            unpriced.append(vendor)
            detail[vendor] = None
            continue
        c = float(raw)
        detail[vendor] = round(c, 6)
        total += c
    return round(total, 6), detail, unpriced


class AskResult:
    """The honest outcome of a cross-LLM query. Thin, read-only view over a vendor_call fan-out dict; every
    property that could leak a failure-as-answer is guarded by vendor_call's own Result.text invariant."""

    __slots__ = ("_fan", "mode", "estimate", "run_id", "estimate_basis")

    def __init__(self, fan, mode, estimate=None, estimate_basis=None):
        self._fan, self.mode, self.estimate = fan, mode, estimate
        self.estimate_basis = estimate_basis
        # STORED, not a getter. The run's id is DATA copied off the fan-out dict — deliberately an attribute,
        # not a run_id() method, so it never shares a bare CALLABLE name with vendor_call.run_id, which GENERATES
        # the process run id (NAME_REGISTRY: run_id=COLLISION — a reader and a generator are different jobs).
        self.run_id = fan.get("run_id")

    @property
    def complete(self):
        """True only when the run got what it asked for — all vendors (mode='all') or `need` of them
        (mode='first'). The single flag a caller must branch on; consensus() enforces it too."""
        return self._fan["complete"]

    @property
    def n(self):
        return self._fan["n"]

    @property
    def n_ok(self):
        return self._fan["n_ok"]

    @property
    def results(self):
        return list(self._fan["results"])

    @property
    def ok_results(self):
        """The OK Result objects (kind == 'ok'). Their `.text` is readable; failures are never in here. Named
        `ok_results`, not `ok`, so a list-of-results ACCESSOR never shares a bare name with Result.ok, the
        success BOOLEAN (NAME_REGISTRY: ok=COLLISION — a list getter and a predicate are different jobs)."""
        return list(self._fan["ok"])

    @property
    def failed(self):
        return list(self._fan["failed"])

    @property
    def answers(self):
        """Just the answer strings that actually came back. Safe by construction: only OK results carry text."""
        return [r.text for r in self._fan["ok"]]

    @property
    def by_vendor(self):
        """{vendor: kind} across every vendor asked — the coverage map. A caller reads this to see WHO failed
        and WHY (ok/truncated/empty/refused/transport_error/deadline_exceeded/governor_unavailable/schema_violation/unfunded)."""
        return {r.vendor: r.kind for r in self._fan["results"]}

    @property
    def cost(self):
        """Actual $ billed across this fan-out (lanes contribute $0), summed from the per-call Result costs."""
        return round(sum(float(r.cost or 0) for r in self._fan["results"]), 6)

    def consensus(self, require=None):
        """The OK results, but only if enough vendors answered THIS run — else raises NotOk. Defaults to all
        (mode='all') or `need` (mode='first'). This is the call that refuses a false N-of-N."""
        return _execution_accessors.resolve_consensus(self._fan, require=require)

    def as_dict(self):
        """Machine-readable and HONEST: answers carry text; failures carry kind + error, never text. This is
        what a CLI --json or an external service serializes — a failure can never serialize as an answer."""
        return {
            "run_id": self.run_id, "mode": self.mode, "complete": self.complete,
            "n": self.n, "n_ok": self.n_ok, "cost": self.cost, "estimate": self.estimate,
            **({"estimate_basis": self.estimate_basis} if self.estimate_basis else {}),
            "results": [
                ({"vendor": r.vendor, "model": r.model, "kind": r.kind, "text": r.text,
                  "cost": r.cost, "latency": round(r.latency, 2), "elapsed_s": r.elapsed_s,
                  "attempts": r.attempts, "run_id": r.run_id, "in_tok": r.in_tok, "out_tok": r.out_tok,
                  "in_tok_basis": r.in_tok_basis, "prompt_consumption": r.prompt_consumption,
                  **r.deadline_fields,
                  **{key: getattr(r, key) for key in ("substitution_notice", "setting_warnings")
                     if getattr(r, key) is not None}} if r.ok else
                 # FULL failure detail honestreview logs verbatim — http_status separates a 429/529 overload from a
                 # 400 rejection, provider_error carries the vendor's real reason, attempts/finish_reason/text_head
                 # say what happened. A failed vendor still NEVER carries `text` (no false success on the wire).
                 {"vendor": r.vendor, "model": r.model, "kind": r.kind, "error": r.error,
                  "http_status": r.http_status, "provider_error": r.provider_error,
                  "stop_reason": r.stop_reason, "finish_reason": r.finish_reason,
                  "attempts": r.attempts, "text_head": r.text_head, "in_tok": r.in_tok, "out_tok": r.out_tok,
                  "elapsed_s": r.elapsed_s, "latency": round(r.latency, 2), "run_id": r.run_id,
                  "in_tok_basis": r.in_tok_basis, "prompt_consumption": r.prompt_consumption,
                  **r.deadline_fields,
                  **{key: getattr(r, key) for key in ("substitution_notice", "setting_warnings")
                     if getattr(r, key) is not None}})
                for r in self._fan["results"]],
        }

    def __repr__(self):
        return f"<AskResult {self.n_ok}/{self.n} ok complete={self.complete} ${self.cost}>"


def ask(prompt, *, vendors=None, n=None, schema=None, system=None, purpose="ask", deadline_s=None,
        budget_usd=None, mode="all", require=None, max_tokens=None, est_output_tokens=None, preflight=True,
        refuse_billed=False):
    """Ask N models the same prompt; return an honest AskResult. The stable public entry point for cross-LLM work.

    vendors        : ["vendor:model", ...] or [("vendor","model"), ...]. Omit to use the configured default
                     panel (config `ask.default_vendors`) — then just pick a count with `n`.
    n              : HOW MANY of the vendors to actually use — the caller decides the panel size (2 for a quick
                     check, the full list for high stakes). The first `n` as ordered, so put must-haves first.
    schema         : optional JSON Schema — an OK result that violates it becomes SCHEMA_VIOLATION, not an answer
    mode           : "all"  → wait for every vendor (fan_out); complete == everyone answered
                     "first"→ return as soon as `require` (default 1) answer (first_ok); complete == need met
    budget_usd     : if set, REFUSE (BudgetRefused) when the pre-flight metered estimate exceeds it — before spend
    deadline_s     : seconds you will wait per vendor. Honoured up to the route's declared ceiling (measurement may
                     lengthen it, never shorten it). Omit it for the budget measured for each model.
    max_tokens     : omit it — the measured output cap (32K floor, clamped to the model max) is used
    preflight      : HARD GATE (default on) — every named model must be callable AS WRITTEN (served + priced) before
                     any spend; a stale/unpriced/unknown id is refused with its fix (ModelPreflightRefused). Validated
                     once per vendor-set per process. Pass preflight=False only when the caller already preflighted.

    Never raises for a vendor failure (those are honest kinds in the result); raises only for a caller error
    (bad vendor spec / no vendors), a refused budget (BudgetRefused), or a model not callable as written
    (ModelPreflightRefused) — both deliberate, both BEFORE any spend."""
    if vendors is None:
        vendors = _default_vendors()
    vlist = _parse_vendors(vendors)
    if n is not None:
        # THE CALLER PICKS HOW MANY LLMs. Deterministic — the first `n` as ordered, so the caller controls
        # priority (put the must-have models first). Fewer than asked is fine; more than the list uses all.
        k = max(1, int(n))
        if k < len(vlist):
            vlist = vlist[:k]
    unmet = []
    if preflight:
        # HONEST-PARTIAL gate, before the estimate and any spend: split usable (callable AS WRITTEN — served +
        # priced) from unmet (stale/unpriced/unknown). We spend only on the usable ones and mark each unmet one in
        # the result, so one bad id no longer refuses the WHOLE batch. The batch is refused (ModelPreflightRefused)
        # ONLY when NOTHING is callable — there is then no partial coverage to give. A stale/unpriced id still never
        # costs a run of failures: it is never called at all.
        requested = vlist
        vlist, unmet = _preflight_partition(vlist)
        if not vlist:
            if budget_usd is not None:
                estimate, detail, unpriced = _estimate_metered(requested, prompt, system, est_output_tokens)
                if unpriced or estimate > float(budget_usd):
                    raise BudgetRefused(estimate, float(budget_usd), detail)
            raise ModelPreflightRefused(unmet)
    estimate_basis = {}
    estimate, detail, unpriced = _estimate_metered(vlist, prompt, system, est_output_tokens, estimate_basis)
    if budget_usd is not None and (estimate > float(budget_usd) or unpriced):
        # Refuse on EITHER an over-budget estimate OR an unpriceable metered vendor: a vendor whose price we
        # cannot look up estimates to $0, and a $0 estimate would sail past any budget and then spend unbounded.
        raise BudgetRefused(estimate, float(budget_usd), detail)
    with config.scoped_intent_cap(purpose or _call_corpus_accessors.resolve_calls_current().get("intent"), budget_usd):
        dl = float(deadline_s or _DEFAULT_DEADLINE_S)
        if mode == "first":
            fan = _execution_accessors.resolve_first_ok(vlist, prompt, deadline_s=dl, need=int(require or 1), purpose=purpose,
                                       system=system, schema=schema, max_tokens=max_tokens,
                                       no_metered_fallback=refuse_billed, requested_deadline_s=deadline_s,
                                       **({"wait_for_inflight": True} if budget_usd is not None else {}))
        elif mode == "all":
            fan = _execution_accessors.resolve_fan_out(vlist, prompt, deadline_s=dl, purpose=purpose, system=system,
                                      schema=schema, max_tokens=max_tokens,
                                      no_metered_fallback=refuse_billed, requested_deadline_s=deadline_s)
        else:
            raise ValueError(f"mode must be 'all' or 'first', not {mode!r}")
        if budget_usd is not None:
            for result in fan.get("results", []):
                if result.kind == _execution_accessors.GATE_REFUSED:
                    raise _admission_refusal_errors.SpendGateRefused(result.error)
        return AskResult(_inject_unmet(fan, unmet), mode, estimate=estimate, estimate_basis=estimate_basis)


_ASK_VISION_MAX_TOTAL_IMAGE_BYTES = 48 * 1024 * 1024   # bound total image bytes before load so the estimate can't OOM
_ASK_VISION_OUT_EST = 1024                             # conservative per-vendor OUTPUT tokens for the estimate


def ask_vision(prompt, images, vendors, *, schema=None, system=None, budget_usd=None, checkpoint=None,
               deadline_s=None, intent="ask-vision", max_out_tokens=None):
    """Ask N vision models to label the SAME image(s) — a DURABLE cross-vendor panel.

    ask() runs a SYNCHRONOUS fan (fan_out): a crash mid-panel loses every paid result and rerunning re-pays. Vision
    calls are expensive (pixel-priced), so this panel instead rides bulk_delegate's durable core — each vendor's call
    is CHECKPOINTED per-vendor (keyed by content+model), so a crash RESUMES without re-paying the vendors that already
    answered. Each vendor gets the same prompt+image on its own vision model (lanes are text-only → the metered API).

    Estimate-first: with NO budget_usd it returns ONLY the estimate (0 spend); pass budget_usd to run — refused
    (BudgetRefused, a deliberate stop) BEFORE any spend if the summed estimate exceeds it. `vendors` are
    vision-capable 'vendor:model' ids (or (vendor,model) tuples). Total image bytes are capped before load.

    Returns {results:[{vendor,text,cost,executor,error}], ok, n, n_ok, complete, estimate_usd} — or the estimate."""
    import os
    from .. import pricing, lane_balance
    vlist = [v if isinstance(v, str) else f"{v[0]}:{v[1]}" for v in (vendors or [])]
    if not vlist:
        raise ValueError("ask_vision needs at least one vendor (a vision-capable 'vendor:model')")
    imgs = list(images or [])
    if not imgs:
        raise ValueError("ask_vision needs at least one image (a file path or data: URL)")
    # SIZE guard BEFORE load (bytes only) so the estimate's image load cannot OOM
    total = 0
    for idx, im in enumerate(imgs):
        try:
            total += len(im) if (isinstance(im, str) and im.startswith("data:")) else os.path.getsize(im)
        except Exception as e:
            raise ValueError(f"image[{idx}] unreadable ({type(e).__name__}: {str(e)[:60]})")
    if total > _ASK_VISION_MAX_TOTAL_IMAGE_BYTES:
        raise ValueError(f"images total {total // 1024}KB exceeds the {_ASK_VISION_MAX_TOTAL_IMAGE_BYTES // 1024}KB "
                         f"cap — send fewer/smaller images")
    # per-vendor ESTIMATE (image tokens are provider-aware; conservative output)
    loaded = [_execution_accessors.resolve__load_image(i) for i in imgs]
    out_est = int(max_out_tokens or _ASK_VISION_OUT_EST)
    per, est, unpriced = [], 0.0, []
    for v in vlist:
        prov = _execution_accessors.resolve_provider_for(v)
        raw = v.split(":", 1)[1] if ":" in v else v
        from spendguard.analyze.cost_estimation import ImageTokenRuleMissing
        try:
            in_tok = _execution_accessors.resolve__image_input_tokens(loaded, prov, raw) + (len(prompt) + len(system or "")) // 4
        except ImageTokenRuleMissing as exc:
            unpriced.append(v)
            per.append({"vendor": v, "estimate_usd": None, "unpriced": True, "unruled": True, "note": str(exc)})
            continue
        # UNPRICED detection CONSISTENT with the estimate: cost_or_unpriced returns 0.0 AND records the model in
        # UNPRICED_SEEN when it has no price card. A $0 estimate for an unpriced vendor would sail past ANY budget_usd
        # and then spend unbounded (unpriced != free), so we refuse below. Reading the SAME call's side-effect (not a
        # separate price() lookup) keeps this in lockstep with the estimate the caller/tests actually see.
        _seen = pricing.UNPRICED_SEEN.get(v, 0)
        c = pricing.cost_or_unpriced(v, in_tok, out_est, batch=False, provider=prov)
        if pricing.UNPRICED_SEEN.get(v, 0) > _seen:
            unpriced.append(v)
        per.append({"vendor": v, "estimate_usd": round(c, 6), "unpriced": v in unpriced})
        est += c
    if budget_usd is None:                       # estimate-first: no budget → never spends
        return {"estimate_usd": None if unpriced else round(est, 6), "per_vendor": per, "n": len(vlist),
                "note": "estimate only — pass budget_usd to actually RUN the panel (each vendor is a metered vision call)."}
    if est > float(budget_usd) or unpriced:
        # Refuse on EITHER over-budget OR an unpriced/ambiguous vendor: an unpriceable metered vision model estimates to
        # $0, sails past any budget, then spends unbounded (unpriced != free). Mirrors ask()'s guard. Deliberate stop, BEFORE any spend.
        raise BudgetRefused(est, float(budget_usd), {p["vendor"]: p["estimate_usd"] for p in per})
    # DURABLE panel: one task per vendor (keyed per-vendor via model_for), same prompt+images, checkpointed/resumable
    with config.scoped_intent_cap(intent, budget_usd):
        rows = lane_balance.bulk_delegate(
            list(vlist), intent, images_for=lambda t: imgs, model_for=lambda t: t, prompt_for=lambda t: prompt,
            schema=schema, system=system, checkpoint=checkpoint, chunk_size=max(1, len(vlist)),
            deadline_s=float(deadline_s or 120.0), force=True)   # budget_usd is the spend gate; force skips the bulk test-gate
    results = [{"vendor": vlist[i], "text": r.get("text"), "cost": r.get("cost"),
                "executor": r.get("executor"), "error": r.get("error"), "reason": r.get("reason")}
               for i, r in enumerate(rows)]
    ok = [r for r in results if r["text"] and not r["error"]]
    return {"results": results, "ok": ok, "n": len(vlist), "n_ok": len(ok),
            "complete": len(ok) == len(vlist), "estimate_usd": round(est, 6)}


def cmd(argv=None):
    """`spendguard ask` — run one prompt across models from the shell. Honest by construction: a non-ok vendor
    prints its FAILURE KIND, never text, and the exit code is 0 only when the run is complete."""
    import argparse
    import json as _json
    import sys as _sys
    ap = argparse.ArgumentParser(prog="spendguard ask",
                                 description="Run one prompt across multiple LLMs; honest per-vendor coverage.")
    add_registered_cli_argument(ap, 'ask/crossllm.cmd/ap/prompt')
    add_registered_cli_argument(ap, 'ask/crossllm.cmd/ap/--vendors')
    add_registered_cli_argument(ap, 'ask/crossllm.cmd/ap/--n', type=int)
    add_registered_cli_argument(ap, 'ask/crossllm.cmd/ap/--schema')
    add_registered_cli_argument(ap, 'ask/crossllm.cmd/ap/--system')
    add_registered_cli_argument(ap, 'ask/crossllm.cmd/ap/--purpose')
    add_registered_cli_argument(ap, 'ask/crossllm.cmd/ap/--deadline', type=float)
    add_registered_cli_argument(ap, 'ask/crossllm.cmd/ap/--budget', type=float)
    add_registered_cli_argument(ap, 'ask/crossllm.cmd/ap/--refuse-billed')
    add_registered_cli_argument(ap, 'ask/crossllm.cmd/ap/--mode')
    add_registered_cli_argument(ap, 'ask/crossllm.cmd/ap/--require', type=int)
    add_registered_cli_argument(ap, 'ask/crossllm.cmd/ap/--json')
    a = ap.parse_args(argv)
    prompt = a.prompt if a.prompt is not None else _sys.stdin.read()
    if not (prompt or "").strip():
        print("ask: no prompt (pass an argument or pipe it on stdin)", file=_sys.stderr)
        return 2
    vendors = [v.strip() for v in a.vendors.split(",") if v.strip()] if a.vendors else None
    schema = None
    if a.schema:
        with open(a.schema) as fh:
            schema = _json.load(fh)
    try:
        r = ask(prompt, vendors=vendors, n=a.n, schema=schema, system=a.system, purpose=a.purpose,
                deadline_s=a.deadline, budget_usd=a.budget, mode=a.mode, require=a.require,
                refuse_billed=a.refuse_billed)
    except BudgetRefused as e:
        print(f"ask: {e}", file=_sys.stderr)
        return 1
    if a.json:
        print(_json.dumps(r.as_dict(), indent=2))
        return 0 if r.complete else 1
    print(f"\n{r.n_ok}/{r.n} answered · complete={r.complete} · ${r.cost} · est ${r.estimate} · run {r.run_id}")
    for res in r.results:
        if res.ok:
            print(f"\n── {res.vendor}:{res.model}  [OK {res.latency:.0f}s ${res.cost or 0:.4f}] ──")
            print(res.text)
        else:
            print(f"\n── {res.vendor}:{res.model}  [{res.kind.upper()}] "
                  f"{res.error or res.stop_reason or ''}".rstrip())
    return 0 if r.complete else 1
