"""Per-model learnings — verified facts + quirks, AUTO-APPLIED whenever a model is used/tested/reviewed.

A fact that exists but isn't applied is useless (e.g. "gpt-5 wants reasoning='none'" sitting in memory
while a call burns its whole budget on reasoning and returns empty). So this module is the single place
that (a) knows each model family's quirks, (b) lets verified per-model learnings be stored and override
the defaults, and (c) APPLIES them to a call's kwargs automatically. experiment/cache-test/compare call
apply_call_params() so they can't forget.

Family rules below are the seed (verified facts); `add_fact()` stores model-specific learnings (e.g. an
experiment that proved reasoning='minimal' is cheapest at equal accuracy, or that a tier under-performs on
an intent) which then surface in `profile()` and CLI. Per-model best-practices are highly shareable.
"""
import json
import re
from spendguard.store.money_ledger.ledger_write_decorators import serialize_ledger_function


# ordered family rules — first match wins; later stored facts override fields
_RULES = [
    # VERIFIED 2026-06-14: the literal "no reasoning" value DIFFERS by model and the wrong one is a hard 400.
    (r"^gpt-5\.5", dict(provider="openai", reasoning="none", tokens_param="max_completion_tokens",
        cache="auto", cache_min=1024,
        note="gpt-5.5: reasoning_effort='none' (verified) — 'minimal' is REJECTED (400). Rejects max_tokens "
             "(use max_completion_tokens). OpenAI auto-caches ≥1024-tok static-first prefix (read 0.5x).")),
    (r"^(gpt-5|o[1345])", dict(provider="openai", reasoning="minimal", tokens_param="max_completion_tokens",
        cache="auto", cache_min=1024,
        note="gpt-5 mini/nano + o-series: reasoning_effort='minimal' (verified) — 'none' is REJECTED (400); "
             "without it reasoning eats the budget → EMPTY output. Rejects max_tokens (use max_completion_tokens). "
             "OpenAI auto-caches ≥1024-tok static-first prefix (read 0.5x).")),
    # The OpenAI catch-all (any gpt- not matched by a specific rule above, incl. future gpt-N families). tokens_param
    # is max_completion_tokens: modern OpenAI chat models REJECT max_tokens with a hard 400 ("use max_completion_tokens
    # instead") and it is what the realtime path sends UNCONDITIONALLY (adapters._bounded_create), so batch — which
    # renames via this rule — must agree or it misroutes every unlisted family (gpt-6.1-sol: 1,930/1,930 HTTP 400 on a
    # real batch). max_completion_tokens is accepted by every current chat model, so this is safe as the default; the
    # mandatory batch pre-flight (submit.guarded_submit) catches any rare model that still wants max_tokens as ONE error.
    (r"^gpt-", dict(provider="openai", reasoning=None, tokens_param="max_completion_tokens", cache="auto", cache_min=1024,
        note="OpenAI chat default: max_completion_tokens (modern + future gpt-N REJECT max_tokens; same param the "
             "realtime path sends). OpenAI auto-caches ≥1024-tok identical static-first prefix (read 0.5x).")),
    # VERIFIED 2026-08-25 against the live metered endpoint (generativelanguage v1beta/openai): reasoning is a
    # PARAMETER here, not a mandatory floor — reasoning=None so a DIRECT call sends nothing and gets Gemini's own
    # default thinking; reasoning_effort_ok marks that low/medium/high ARE accepted (pass through). 'minimal' is a
    # hard 400 ("Thinking level MINIMAL"), so its measured floor is 'none' (accepted). On the agy LANE the SAME
    # effort rides the model-id SUFFIX (…-flash-medium) instead — see adapters._compose/_split_gemini_reasoning.
    (r"^gemini-", dict(provider="gemini", reasoning=None, reasoning_effort_ok=True, reasoning_floor="none",
        tokens_param="max_completion_tokens", cache="?", cache_min=1024,
        note="Gemini metered (OpenAI-compat): effort = reasoning_effort param (low/medium/high verified accepted; "
             "'minimal' REJECTED 400 → maps to 'none'); DIRECT call sends none → default thinking. agy lane spells "
             "the same tier as a model-id suffix (…-medium).")),
    (r"^claude-(haiku|3-5-haiku|3-haiku)", dict(provider="anthropic", reasoning=None, tokens_param="max_tokens",
        cache="explicit", cache_min=2048,
        note="Anthropic Haiku cache minimum = 2048 tokens; explicit cache_control (read 0.1x / write 1.25x), static-first.")),
    (r"^claude-", dict(provider="anthropic", reasoning=None, tokens_param="max_tokens", cache="explicit", cache_min=1024,
        note="Anthropic Opus/Sonnet cache minimum = 1024 tokens; explicit cache_control (read 0.1x / write 1.25x), static-first.")),
]


def _db():
    # Reuse learn's pooled connection, whose schema includes model_facts.
    from ... import learn
    return learn


def _family(model):
    for pat, d in _RULES:
        if re.match(pat, str(model or "")):
            return dict(d)
    return dict(provider="?", reasoning=None, tokens_param="max_tokens", cache="?", cache_min=1024, note="")


@serialize_ledger_function
def add_fact(model, key, value, confidence=0.9, source="manual", verified=True):
    """Store a per-model learning (overrides the family default for `key`). e.g. add_fact('gpt-5-nano',
    'reasoning','minimal', source='experiment') or ('gpt-5-nano','quality:phase23','3% match vs gpt-5.5')."""
    if key.startswith("image_token_rule:"):
        value = _validated_image_rule_fact(model, key, value)
        source = value["source"]
        if not verified:
            raise ValueError("measured image rule must be verified")
    L = _db()
    with L._lock:
        # TYPE SURVIVES THE ROUND TRIP. str(value) turned every fact into text, and profile() lets facts
        # override family defaults — so storing a numeric fact like cache_min_tokens=4096 replaced an int
        # default with "4096", and the next `prefix >= p["cache_min_tokens"]` compared int to str: a
        # TypeError on Python 3, or a silently wrong answer anywhere the value is used in a truthy test
        # (bool("False") is True, which is the same bug for a boolean fact). JSON keeps the type; the
        # reader below falls back to the raw text so rows already written as bare strings still load.
        L._insights_db().execute("INSERT OR REPLACE INTO model_facts VALUES (?,?,?,?,?,?,?)",
                        (model, key, json.dumps(value), float(confidence), source,
                         1 if verified else 0, learn_now()))
        L._insights_db().commit()


def _validated_image_rule_fact(model, key, value):
    """Turn measurement evidence and proposed parameters into a verified catalogue fact."""
    from .image_token_rule_math import evaluate_image_patch_rule, evaluate_image_tile_rule

    try:
        measurement = value["measurement"]
        plan = measurement["plan"]
        points = measurement["measurements"]
        detail = key.removeprefix("image_token_rule:")
        if plan["model"] != model or plan["detail"] != detail or not detail:
            raise ValueError("measurement identity does not match fact")
        evaluators = {"patch": evaluate_image_patch_rule, "openai_tile": evaluate_image_tile_rule}
        if value["kind"] not in evaluators or not value["provider"] or not points:
            raise ValueError("a provider, supported rule and measurements are required")
        cap = value["measured_cap"]
        if not isinstance(cap, int) or isinstance(cap, bool) or cap <= 0:
            raise ValueError("measured cap must be a positive cell count")
        ids = [measurement["baseline"]["ledger_id"]]
        record = {"provider": value["provider"], "model": model, "detail": detail,
                  "kind": value["kind"], "parameters": value["parameters"],
                  "basis": "measured", "measured_points": points, "measured_cap": cap}
        for point in points:
            if "input_tokens" in measurement["baseline"] and "input_tokens" in point:
                if point["input_tokens"] - measurement["baseline"]["input_tokens"] != point["image_input_tokens"]:
                    raise ValueError("measurement does not agree with baseline")
            if evaluators[value["kind"]](record, point["width"], point["height"]) != point["image_input_tokens"]:
                raise ValueError("rule does not reproduce every measured point")
            ids.append(point["ledger_id"])
        if any(not isinstance(item, str) or not item for item in ids):
            raise ValueError("every measurement needs a ledger id")
        record["source"] = ",".join(ids)
        return record
    except (KeyError, TypeError, ArithmeticError) as exc:
        raise ValueError("invalid measured image rule evidence") from exc


@serialize_ledger_function
def clear_fact(model, key):
    """Delete a per-model learning — for a fact recorded WRONG (e.g. an auto-heal that learned an implausible
    max_output from a NON-budget 400) that must stop overriding the family/table value. Returns rows removed; after
    this the model falls back to the family default and can re-learn correctly."""
    L = _db()
    with L._lock:
        cur = L._insights_db().execute("DELETE FROM model_facts WHERE model=? AND key=?", (model, key))
        L._insights_db().commit()
        return cur.rowcount


def facts(model):
    L = _db()
    with L.insights_ledger_op() as model_facts_reader:
        return {k: (_decode_fact(v), c, src, bool(ver)) for k, v, c, src, ver in
                model_facts_reader.execute("SELECT key,value,confidence,source,verified FROM model_facts WHERE model=?",
                                (model,)).fetchall()}


from . import reference_data_accessors as _reference_data_accessors

_reference_data_accessors.set_model_facts_resolver(facts)


def _decode_fact(raw):
    """Stored fact -> its original Python value. Rows written before add_fact stored JSON are bare strings
    (e.g. `minimal`, not `"minimal"`), which json.loads rejects — those load as the string they always were,
    so an existing store keeps working rather than raising on first read."""
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def canonical_model_id(name):
    """Resolve authored catalog spellings and retirement links; preserve unknown names.

    Reuse the catalog's alias/lane-spelling resolver rather than inventing model-name
    heuristics. Broken retirement chains are named gaps, never guessed canonicals.
    """
    from . import model_catalog
    from ... import config
    record = model_catalog.model_record(name, resolve_retired=True, on_synonym_gap=config.warn_once)
    return record["id"] if record else name


def profile(model):
    """Family defaults merged with stored per-model facts (facts win)."""
    model = canonical_model_id(model)
    p = _family(model)
    p["model"] = model
    from . import model_catalog
    declared = model_catalog.reasoning(model) or {}
    for authored, applied in (("effort_ok", "reasoning_effort_ok"), ("reasoning_floor", "reasoning_floor")):
        if declared.get(authored) is not None and p.get("reasoning") is None:
            p[applied] = declared[authored]
    f = facts(model)
    for k, (v, _c, _src, _ver) in f.items():
        p[k] = v
    p["_facts"] = f
    return p


def normalize_reasoning(model, level):
    """Map a STANDARD ordinal reasoning level → the reasoning_effort value THIS model actually accepts, so ONE knob
    (minimal|low|medium|high) works across OpenAI's inconsistent naming. Only the FLOOR varies per model — gpt-5.5
    wants 'none', gpt-5 mini/nano + o-series want 'minimal' (both VERIFIED against 400s in the family rules above);
    low/medium/high are the OpenAI API's own universal values. Returns: the model's verified FLOOR for level
    'minimal'; 'low'/'medium'/'high' unchanged; None for a NON-reasoning model (drop the param); the caller's value
    unchanged for an unrecognised level (their explicit choice — the send-side ladder still guards a 400).

    This is the OPENAI-FAMILY half, where the naming inconsistency the user hit actually lives. Anthropic (extended
    thinking = a token BUDGET, and it conflicts with a forced-tool schema) and Gemini (reasoning = a model-id SUFFIX,
    on the lane path) use different mechanisms and are normalised once MEASURED — never guessed (the models.py rule)."""
    lv = (level or "").strip().lower()
    if lv not in ("minimal", "low", "medium", "high"):
        return level                              # unrecognised → pass through; the caller meant it
    prof = profile(model)
    floor = prof.get("reasoning")
    if floor is not None:                          # a MANDATORY-floor model (gpt-5.5='none', gpt-5-nano/o-series='minimal')
        if lv == "minimal" and floor != "?":
            return floor                          # this model's VERIFIED lowest effort ('none' | 'minimal')
        return lv                                 # low|medium|high are the API's own universal values
    # No mandatory floor. A model that nonetheless ACCEPTS reasoning_effort (measured — e.g. Gemini metered) passes
    # the tier through; a DIRECT call never reaches here (reasoning falsy), so this only ever honors an EXPLICIT tier
    # and never forces one. 'minimal' maps to the model's measured floor when it has one (Gemini: 'minimal' 400s →
    # 'none'). A model with neither a floor nor reasoning_effort_ok is a verified NON-reasoning model → drop the param.
    if prof.get("reasoning_effort_ok"):
        return (prof.get("reasoning_floor") or lv) if lv == "minimal" else lv
    if prof.get("reasoning_effort_ok") is False:
        return None
    return level                                  # no fact: let the provider's unsupported-setting path decide


def tokens_param(model, *, dialect=None):
    """THE one place that decides the OUTPUT-budget parameter NAME for a model's request body — read by BOTH call
    doors (realtime adapters._call_once AND the Batch builder via apply_call_params) so the two can never drift. That
    drift is exactly what sent gpt-6.1-sol 1,930/1,930 HTTP 400s: the batch door emitted `max_tokens` while realtime
    emitted `max_completion_tokens`. Anthropic Messages takes `max_tokens`; every Chat-Completions / OpenAI-compatible
    endpoint (openai, moonshot, z.ai, gemini) takes `max_completion_tokens` — modern ones REJECT max_tokens, and legacy
    ones still accept max_completion_tokens, so it is universally safe on the chat dialect. `dialect` wins when the
    caller knows the request SHAPE ('openai'|'anthropic'); else the family-rule provider decides. A MEASURED per-model
    fact (add_fact(model,'tokens_param',…)) still overrides for a genuine exception, but the family-rule DEFAULT never
    forces legacy max_tokens onto a chat model — that was the latent miss for kimi-k3 / glm-5.2, which match no rule and
    so inherited the provider='?' default `max_tokens` while only the realtime hardcode kept them working."""
    model = canonical_model_id(model)
    shape = dialect or profile(model).get("provider")
    if shape == "anthropic":
        return "max_tokens"
    fact = facts(model).get("tokens_param")                 # a DELIBERATE measured fact may override (never the default)
    return fact[0] if (fact and fact[0] in ("max_tokens", "max_completion_tokens")) else "max_completion_tokens"


def apply_call_params(model, kw, *, dialect=None):
    """Mutate a chat-call kwargs dict to use the model correctly — the AUTO-APPLY that prevents the
    'forgot reasoning=none → empty output' class of bug. Returns kw.

    THE ONLY PLACE that turns a per-model fact into a request parameter. Every caller — adapters, experiment,
    cascade — comes through here. A second implementation is not a shortcut, it is a fact store that some
    calls consult and others do not, which is indistinguishable from having no fact at all on the paths that
    skipped it: measured, adapters.call carried its own inlined copy of this lookup while THIS function sat
    unused on the one path where the empty-output bug actually happened.

    `dialect` is the request SHAPE the caller has already chosen ('openai' for anything speaking Chat
    Completions — openai, moonshot, z.ai — or 'anthropic' for the Messages API). It must be passed by anyone
    who knows it, because the fallback (inferring from the model name via the family rules) answers '?' for
    every model no rule matches. Silently, and in exactly the wrong direction: `kimi-k3` and `glm-5.2` both
    have MEASURED reasoning facts written by an A/B, both speak the OpenAI shape, and both infer provider='?'
    — so name-inference alone would drop the very facts the A/B was run to establish."""
    p = profile(model)
    shape = dialect or p.get("provider")
    cap_param = tokens_param(model, dialect=shape)
    other_cap_param = "max_tokens" if cap_param == "max_completion_tokens" else "max_completion_tokens"
    if other_cap_param in kw:
        kw.setdefault(cap_param, kw[other_cap_param])
        kw.pop(other_cap_param)
    eff = p.get("reasoning")
    # '?' is the family-rule miss marker, not a tier any endpoint accepts. Sending it is a 400.
    if shape == "openai" and eff and eff != "?":
        kw.setdefault("reasoning_effort", eff)          # an explicit caller argument still wins
    return kw


def cache_min(model):
    """The minimum cacheable-prefix length (tokens) for a model, from the family rules (the ONE home for cache facts) —
    below this, prompt caching silently does nothing. None for a model whose family is unknown (cache=='?'), so a
    caller can stay conservative (assume no caching) rather than guess. This is the SSOT for the value estimate.py used
    to duplicate (and had drifted on: it claimed opus=4096 where the verified Anthropic minimum is 1024)."""
    p = _family(model)
    return p.get("cache_min") if p.get("cache") != "?" else None


def reasons_by_default(model):
    """True iff this model emits HIDDEN reasoning tokens on a plain call — so an output cap sized from the VISIBLE
    answer length is consumed by thinking before a word is written, and the reply comes back EMPTY (the family rules
    above name this exact failure: 'without it reasoning eats the budget → EMPTY output'). Fact/rule-driven, never a
    guess: a MANDATORY reasoning floor (gpt-5.x='none', gpt-5-nano/o-series='minimal') means it ALWAYS reasons; a
    stored reasoning fact (an A/B wrote kimi-k3='auto', glm-5.2='high') says the same. `reasoning_effort_ok` ALONE
    (Gemini metered) does NOT qualify — a direct call sends no effort and gets only light default thinking.

    Used by adapters._call_guarded to FLOOR a reasoning model's output budget (a ceiling is billed on ACTUAL tokens,
    so over-provisioning costs nothing while under-provisioning destroys the call). See adapters.TOKEN_FLOOR."""
    # A model's reasoning nature is the SAME whether the id is bare (kimi-k3) or provider-qualified
    # (moonshot:kimi-k3), but family rules + measured facts are keyed by the BARE id — so a prefixed id must fall
    # back to its bare form, else a reasoning model called as 'provider:model' never gets the output FLOOR and
    # TRUNCATES (measured: moonshot:kimi-k3 burned $7.10 in cut-off calls while bare kimi-k3 was correctly floored).
    cands = [model]
    if isinstance(model, str) and ":" in model:
        cands.append(model.split(":", 1)[-1])
    from . import model_catalog
    for mid in cands:
        record = model_catalog.model_record(mid) or {}
        if (record.get("reasoning") or {}).get("reasons_by_default") is True:
            return True
        p = profile(mid)
        fl = p.get("reasoning")
        if (fl and fl != "?") or p.get("_facts", {}).get("reasoning"):   # a mandatory floor OR a measured fact ⇒ reasons
            return True
    return False


def mark_ineffective(model, intent, reason, confidence=0.85):
    """Record that a model just doesn't work for an intent (or globally if intent falsy) — so future
    experiments/recommendations skip it instead of re-paying to rediscover it."""
    add_fact(model, f"ineffective:{intent or '*'}", reason, confidence=confidence, source="experiment", verified=True)


def mark_gen_unsupported(model, knob, reason="deprecated"):
    """Record that a vendor's metered API does NOT honor a generation knob (temperature / top_p / seed) for `model`.
    The vendor SAID SO — a 400 like '`temperature` is deprecated for this model' — so it is a MEASURED fact, not a
    guess (Claude 5, e.g. claude-haiku-5-5, deprecated both temperature and top_p; measured 2026-10-09). Keyed by the
    BARE id (strip a provider: prefix) so 'anthropic:claude-haiku-5-5' and 'claude-haiku-5-5' share it. adapters.
    generation_support subtracts these, so the determinism SSOT reflects REALITY and self-heals for any future model."""
    mid = model.split(":", 1)[-1] if isinstance(model, str) and ":" in model else model
    add_fact(mid, f"gen_unsupported:{knob}", reason, confidence=0.99, source="measured-400", verified=True)


def unsupported_gen_knobs(model):
    """The generation knobs a recorded fact says `model` does NOT honor (see mark_gen_unsupported), as a set. Checks the
    bare id too, so a provider-qualified id resolves the same fact."""
    out = set()
    cands = [model]
    if isinstance(model, str) and ":" in model:
        cands.append(model.split(":", 1)[-1])
    for mid in cands:
        for k in facts(mid):
            if k.startswith("gen_unsupported:"):
                out.add(k.split(":", 1)[1])
    return out


def ineffective(model, intent):
    """(reason, confidence, ts) if model is known-ineffective for this intent or globally, else None."""
    f = facts(model)
    L = _db()
    for key in (f"ineffective:{intent}", "ineffective:*"):
        if key in f:
            v, c, _src, _ver = f[key]
            with L.insights_ledger_op() as ledger_read_handle:
                r = ledger_read_handle.execute("SELECT ts FROM model_facts WHERE model=? AND key=?", (model, key)).fetchone()
            return (v, c, r[0] if r else None)
    return None


def record_effort(model, intent, effort, confidence=0.9, source="effort-bakeoff"):
    """Record the CHEAPEST reasoning effort that HOLDS quality for (model, intent) — the effort twin of the
    token-budget titration. Keyed per-intent in the SAME fact store (like mark_ineffective), so one model can
    carry a different effort per job-type. Auto-applied at the call chokepoint (adapters._call_guarded) whenever a
    caller uses this intent WITHOUT an explicit effort — analogous to how the reasoning-budget floor is applied.
    The verdict is produced by the effort bake-off's agentic judgement over the A/B, never a hand-picked cutoff."""
    add_fact(model, f"effort:{intent or '*'}", effort, confidence=confidence, source=source, verified=True)


def effort_for(model, intent):
    """The learned cheapest-holding effort ordinal for (model, intent) — the intent-specific fact first, then a
    global effort fact — else None. None means 'not measured yet': the caller/chokepoint then falls back to the
    model's FAMILY FLOOR (never forces an effort), exactly the 'default to the floor until measured' rule."""
    f = facts(model)
    for key in ([f"effort:{intent}"] if intent else []) + ["effort:*"]:
        if key in f:
            return f[key][0]
    return None


# Anthropic extended thinking is a token BUDGET, not an effort ordinal. Two API constraints bound it (a request
# violating either 400s), so they are floors, not tunables: budget_tokens must be >= _THINK_API_MIN, and max_tokens
# must EXCEED the budget — so a slice of visible-output room is always reserved.
_THINK_API_MIN = 1024
_THINK_OUTPUT_FLOOR = 512


def thinking_budget(model, reasoning, max_tokens):
    """Extended-thinking budget_tokens for an Anthropic-shape model (claude-*, or z.ai GLM's Anthropic-compatible
    endpoint) at ordinal `reasoning` — from a MEASURED fact, NEVER a guessed fraction. This is the models.py rule
    stated in normalize_reasoning's docstring: "Anthropic (extended thinking = a token BUDGET) ... normalised once
    MEASURED — never guessed." The budget comes from a `thinking:<ordinal>` fact (then `thinking:*`) written by a
    measured run (add_fact(model, 'thinking:high', 8000, source='experiment')); until one exists there is NO
    thinking (the honest 'default until measured' behaviour, same as effort_for).

    Returns None when: reasoning is falsy / 'minimal' / 'none'; there is no measured fact for the model; the fact
    is non-numeric or <= 0; or max_tokens cannot fit the API minimum plus the output floor. A fact larger than a
    small max_tokens is TRIMMED to fit (reserving output room); one that cannot reach the API minimum yields no
    thinking. The clamps are API constraints, not choices."""
    lv = (reasoning or "").strip().lower()
    if lv in ("", "minimal", "none"):
        return None
    f = facts(model)
    val = None
    for key in (f"thinking:{lv}", "thinking:*"):
        if key in f:
            val = f[key][0]
            break
    if val is None:
        return None
    try:
        budget = int(val)
    except (TypeError, ValueError):
        return None
    if budget <= 0:
        return None
    if max_tokens:                                    # the API requires max_tokens > budget — reserve output room
        budget = min(budget, int(max_tokens) - _THINK_OUTPUT_FLOOR)
    if budget < _THINK_API_MIN:
        return None                                   # cannot satisfy the API minimum → no thinking (honest default)
    return budget


def _rejected_param(err):
    """The request parameter a provider's error names as invalid — read from the SDK's TYPED fields, or "".

    `param` is a documented field with a fixed shape in the OpenAI-compatible error envelope
    (`{"error": {"message", "type", "param", "code"}}`), so reading it is parsing a known schema. The
    human-readable `message` beside it is prose each provider words as it likes — "does not support",
    "is not acceptable", "invalid value for" — and matching on that phrasing meant every rewording
    silently disabled healing. Nothing here looks at the message.

    Returns "" for anything without those fields (a bare string, a network error), and "" means do not
    heal — an error we cannot attribute to a parameter is not one to fix by guessing."""
    def _from_body():
        body = getattr(err, "body", None)
        if isinstance(body, dict):
            e = body.get("error")
            if isinstance(e, dict):
                return e.get("param")
        return None

    def _from_response():
        resp = getattr(err, "response", None)
        if resp is None:
            return None
        e = (resp.json() or {}).get("error")
        return e.get("param") if isinstance(e, dict) else None

    for get in (lambda: getattr(err, "param", None), _from_body, _from_response):
        try:
            v = get()
        except Exception:
            continue
        if v:
            return str(v)
    return ""


_EFFORT_LADDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")   # the reasoning ordinal, floor→ceiling


def _pick_effort(tier, accepted):
    """The value in `accepted` (efforts an endpoint VERIFIABLY takes) that best serves the requested `tier`, on the
    fixed reasoning ordinal — a floor request ('minimal'/'none') → the LOWEST accepted; a named tier → that tier if
    accepted, else the nearest accepted at-or-below it, else the lowest. None if `accepted` is empty. Ordinal
    arithmetic on a DEFINED scale (the enumerated efforts), never a judgement about prose — so a literal pick is
    right here, not an LLM. It is what turns 'the endpoint rejected minimal and accepts none/low/…' into a value."""
    acc = [e for e in _EFFORT_LADDER if e in set(accepted or ())]
    if not acc:
        return None
    t = (tier or "").strip().lower()
    if t in ("minimal", "none", ""):
        return acc[0]                                    # the lowest effort this endpoint accepts
    if t in acc:
        return t
    idx = _EFFORT_LADDER.index(t) if t in _EFFORT_LADDER else 0
    below = [e for e in acc if _EFFORT_LADDER.index(e) <= idx]
    return below[-1] if below else acc[0]                # nearest accepted at-or-below the tier, else the floor


def _optional_model_effort_discovery(model, provider):
    """Allow unavailable discovery while preserving deliberate spending stops."""
    from . import reference_data_accessors as _rda
    try:
        return (_rda.resolve_effort_discovery(provider(), str(model).split(":", 1)[-1]) or {}).get("accepted")
    except Exception as error:
        if _rda.resolve_deliberate_stop(error):
            raise
        return None


def heal_reasoning(model, kw, err):
    """If a call failed while sending a reasoning_effort this model does not take, substitute a value it DOES take
    and return True so the caller retries. Else False.

    Three things were wrong here, and all three came from guessing rather than consulting the table this
    module already maintains:

    1. IT READ THE PROVIDER'S PROSE. `"does not support" not in e` decided whether an error was about this
       parameter. That is a judgement about the meaning of a free-text message that providers word however
       they like — "is not acceptable", "invalid value for", "unsupported parameter" — and each rewording
       silently turns healing off. Nothing is parsed now: the question "is there a better value to send?"
       is answered from the capability table, which is a fact we own.
    2. IT FLIPPED A COIN BETWEEN TWO LITERALS. `"none" if sent == "minimal" else "minimal"` is only correct
       when the sent value is one of those two. Send "low", "high", or None — all real values — and it
       "healed" to "minimal", which for the gpt-5.5 family is precisely the value that gets rejected. It
       could therefore retry with the same failure, or swap a working value for a broken one.
    3. IT RECORDED THE GUESS AS VERIFIED. add_fact(..., verified=True) was written BEFORE the retry, so a
       value that had never once succeeded entered the fact store as verified truth — and facts beat family
       defaults in profile(), so one bad heal poisons every later call for that model. The fact is now
       written unverified, and only confirm_reasoning() below — called after a retry actually succeeds —
       marks it verified.

    Retries are bounded structurally: after healing, kw holds the table's value, so the next call finds
    want == sent and returns False. No attempt counter to get out of step."""
    if "reasoning_effort" not in kw:
        return False
    if _rejected_param(err) != "reasoning_effort":
        # Healing on ANY failure is worse than the substring it replaced: a transient rate-limit would flip
        # the literal, the retry would succeed for unrelated reasons, and confirm_reasoning() would write the
        # wrong value into the fact store as VERIFIED — poisoning every later call for this model. The
        # provider says which parameter it rejected in a typed field; that is what gets read.
        return False
    body = getattr(err, "body", None)
    rejection = body.get("error", body) if isinstance(body, dict) else {}
    if isinstance(rejection, dict) and rejection.get("code") == "unsupported_parameter":
        return False  # The typed refusal rules out every value; let the setting-drop path report it.
    sent = kw.get("reasoning_effort")
    want = profile(model).get("reasoning")
    if want and want not in ("?", sent):
        kw["reasoning_effort"] = want          # the family/fact value DIFFERS from what failed → try it (no probe)
        add_fact(model, "reasoning", want, source=f"auto-heal(retry after {sent!r} failed)", verified=False)
        return True
    # The family value is ABSENT, '?', or IS the value that just failed — a model on a scale the family rule does
    # NOT know (gpt-5.4-nano: the seed says 'minimal', the endpoint REJECTS it, so want==sent and the old code gave
    # up, dropping the tier). DISCOVER what this endpoint actually accepts (empirical, cached, nearly-free — a
    # rejected param bills nothing) and pick a value that PRESERVES the requested tier. Recorded UNVERIFIED;
    # confirm_reasoning marks it verified once a retry with it actually succeeds, so one good heal serves every
    # later call (and normalize_reasoning, so a BATCH builder reading it sends the right value up front).
    _acc = _optional_model_effort_discovery(model, lambda: model.split(":", 1)[0] if ":" in model else
                                           (profile(model).get("provider") or ""))
    pick = _pick_effort(sent, _acc)
    if not pick or pick == sent:
        return False                           # discovery unavailable, or its only accepted value is the one that failed
    kw["reasoning_effort"] = pick
    add_fact(model, "reasoning", pick, source=f"auto-heal(discovered accepted={_acc}; after {sent!r})", verified=False)
    return True


def confirm_reasoning(model, kw):
    """Mark the healed reasoning literal VERIFIED — call after a healed retry actually succeeded.

    Exists because heal_reasoning must not claim verification for a value that has not yet worked. Without
    this the store would only ever hold unverified heals, which is the other half of the same bug: a fact
    that is true and never promoted is as useless as one that is false and trusted."""
    v = kw.get("reasoning_effort")
    if v:
        add_fact(model, "reasoning", v, source="auto-heal(confirmed by successful retry)", verified=True)


def resolve_effort(model, level):
    """The reasoning_effort to SEND for `model` at ordinal `level`, resolved to a value the endpoint VERIFIABLY
    accepts — for a caller with NO per-request retry (a BATCH builder, which cannot heal per row the way
    adapters.call does). Realtime callers do NOT need this: adapters.call's send+heal ladder self-corrects and
    LEARNS. A batch build has one shot per request, so it should resolve up front.

    normalize_reasoning first (the family/fact value); then, for an OpenAI-shape endpoint, CONFIRM that value is
    accepted by DISCOVERING the accepted set (empirical, cached, nearly-free) — and if the family value is NOT
    accepted (the gpt-5.4-nano case: family says 'minimal', endpoint rejects it), pick a valid one that preserves
    the tier and RECORD it so normalize_reasoning agrees thereafter. Returns the value to send, or None to omit the
    parameter (a non-reasoning model). Discovery unavailable → the family value (best effort, unchanged)."""
    base = normalize_reasoning(model, level)
    prof = profile(model)
    if base is None or not (prof.get("provider") == "openai" or ":" in str(model)):
        return base                                      # non-reasoning model, or not an OpenAI-shape endpoint
    _acc = _optional_model_effort_discovery(model, lambda: str(model).split(":", 1)[0] if ":" in str(model)
                                           else prof.get("provider"))
    if _acc and base not in set(_acc):                   # the family value is NOT actually accepted → correct it
        pick = _pick_effort(level, _acc)
        if pick:
            add_fact(model, "reasoning", pick, source=f"resolve_effort(discovered accepted={_acc})", verified=False)
            return pick
    return base


def learn_now():
    from ... import learn
    return learn._now()


def cmd(argv=None):
    import sys
    argv = list(sys.argv[2:] if argv is None else argv)
    if argv and argv[0] == "add-fact":
        if len(argv) != 4:
            raise ValueError("models add-fact requires model, key and JSON file")
        with open(argv[3], encoding="utf-8") as fact_file:
            add_fact(argv[1], argv[2], json.load(fact_file))
        return 0
    if argv and argv[0] == "show":
        model = argv[1] if len(argv) > 1 else ""
        p = profile(model)
        from . import pricing
        try:
            rate = pricing.price(model)
            rate_summary = ("input=$%s/M output=$%s/M cached_input=$%s/M"
                            % (rate["in_"], rate["out"], rate.get("cached_in", "unpublished")))
        except pricing.PriceUnknownError as exc:
            rate_summary = "UNPRICED — %s" % exc
        print(f"model profile — {model}")
        for k in ("provider", "reasoning", "tokens_param", "cache", "cache_min"):
            print(f"  {k:<14} {p.get(k)}")
        print(f"  note           {p.get('note')}")
        print(f"  rate           {rate_summary}")
        if p.get("_facts"):
            print("  stored learnings:")
            for k, (v, c, src, ver) in p["_facts"].items():
                print(f"    {k:<22} {v}   ({src}, conf {c:.2f}{', verified' if ver else ''})")
        return 0
    # list known families + any models with stored facts
    print("model families (seed rules):")
    for pat, d in _RULES:
        print(f"  {pat:<28} reasoning={d['reasoning']}  tokens={d['tokens_param']}  cache={d['cache']}(min {d['cache_min']})")
    L = _db()
    with L.insights_ledger_op() as ledger_read_handle:
        rows = ledger_read_handle.execute("SELECT DISTINCT model FROM model_facts").fetchall()
    if rows:
        print("models with stored learnings: " + ", ".join(r[0] for r in rows))
    print("  `spendguard models show <model>` for the full profile.")
    return 0
