"""Apply context-local billed reservations at the existing SDK call door."""

import functools
import json
import math
from urllib.parse import urlsplit

from .billed_ceiling_scope import (_billed_ceiling_lock, current_billed_ceiling_active, refuse_unbounded_billed_request,
                                   reserve_billed_request, settle_billed_request)

# The SDK inserts this transport-control header when its raw-response API is
# used. It does not describe model input. All other headers remain subject to
# strict content validation, since they may affect provider behavior or cost.
_SDK_RAW_RESPONSE_HEADERS = {"X-Stainless-Raw-Response": "true"}


def _scoped_sdk_provider(client):
    from ...generate.execution import provider_default_api_roots
    address = urlsplit(str(getattr(client, "base_url", "")))
    matches = [name for name, root in provider_default_api_roots.items()
               if (address.scheme, address.netloc) == (urlsplit(root).scheme, urlsplit(root).netloc)]
    if len(matches) != 1:
        refuse_unbounded_billed_request("unknown_provider", "SDK endpoint is not a known metered provider")
    return matches[0]


def _reserve_sdk_billed_request(resource, args, request):
    from ...store.call_corpus import resolve_calls_current
    from ...store.reference_data import UnboundedRequestCost, strict_request_billed_bound

    if args:
        refuse_unbounded_billed_request("unsupported_content", "positional SDK request parameters")
    client = getattr(resource, "_client", None)
    if getattr(client, "max_retries", None) != 0:
        refuse_unbounded_billed_request("sdk_retries_enabled", "SDK retries must be zero")
    provider = _scoped_sdk_provider(client)
    model = request.get("model")
    priced_request = request
    if request.get("extra_headers") == _SDK_RAW_RESPONSE_HEADERS:
        priced_request = {key: value for key, value in request.items() if key != "extra_headers"}
    try:
        amount = strict_request_billed_bound(model, provider, priced_request)
    except UnboundedRequestCost as exc:
        refuse_unbounded_billed_request(exc.reason, str(exc))
    intent = (resolve_calls_current() or {}).get("intent") or ""
    return reserve_billed_request(intent, model, amount), provider, model


def _settle_sdk_billed_result(reservation, result, act_fn):
    from . import admission_accessors as _sdk_result_accessors
    from ...store.reference_data import realtime_cost

    token, provider, model = reservation
    # Raw SDK responses carry usage in the parsed object; preserve the original
    # response for the caller while accounting from that same parsed payload.
    bearer = _sdk_result_accessors.resolve__usage_bearer(result)
    usage = getattr(bearer, "usage", None)
    counts = act_fn(bearer)
    if not usage or not counts or None in counts:
        settle_billed_request(token, outcome="unknown_usage")
        return
    if provider == "anthropic" and (getattr(usage, "cache_creation_input_tokens", 0)
                                     or getattr(usage, "cache_read_input_tokens", 0)):
        settle_billed_request(token, outcome="unknown_cache_usage")
        return
    actual = realtime_cost(model, counts[0], counts[1], provider=provider)
    settle_billed_request(token, actual, outcome="reported_usage")


def _settle_sdk_billed_failure(reservation, error):
    # Anthropic documents failed API requests as unbilled, while client
    # disconnects and timeouts may still be charged:
    # https://support.claude.com/en/articles/8977456-how-do-i-pay-for-my-claude-api-usage
    if reservation[1] == "anthropic":
        import anthropic

        if isinstance(error, anthropic.APIStatusError):
            settle_billed_request(reservation[0], 0, outcome="unbilled_provider_error")
            return
    settle_billed_request(reservation[0], outcome="unknown_charge")


def scoped_sdk_call_wrapper(orig, act_fn, is_async):
    """Wrap a gated SDK send; calls outside an active scope remain untouched."""
    if is_async:
        @functools.wraps(orig)
        async def async_billed_sdk_call(resource, *args, **request):
            with _billed_ceiling_lock:
                active = current_billed_ceiling_active()
            reservation = _reserve_sdk_billed_request(resource, args, request) if active else None
            if reservation is None:
                return await orig(resource, *args, **request)
            try:
                result = await orig(resource, *args, **request)
            except BaseException as error:
                _settle_sdk_billed_failure(reservation, error)
                raise
            _settle_sdk_billed_result(reservation, result, act_fn)
            return result
        return async_billed_sdk_call

    @functools.wraps(orig)
    def sync_billed_sdk_call(resource, *args, **request):
        with _billed_ceiling_lock:
            active = current_billed_ceiling_active()
        reservation = _reserve_sdk_billed_request(resource, args, request) if active else None
        if reservation is None:
            return orig(resource, *args, **request)
        try:
            result = orig(resource, *args, **request)
        except BaseException as error:
            _settle_sdk_billed_failure(reservation, error)
            raise
        _settle_sdk_billed_result(reservation, result, act_fn)
        return result
    return sync_billed_sdk_call


def scoped_sdk_stream_reservation(resource, args, request):
    """Reserve a streaming request before manager creation."""
    with _billed_ceiling_lock:
        active = current_billed_ceiling_active()
    return _reserve_sdk_billed_request(resource, args, request) if active else None


class BilledStreamManager:
    """Settle an SDK stream independently of ledger accounting."""

    def __init__(self, inner, reservation, final_attr, act_fn):
        self.inner, self.reservation = inner, reservation
        self.final_attr, self.act_fn = final_attr, act_fn
        self.done = False

    def finish_billed_stream(self, message=None):
        if not self.done:
            self.done = True
            if message is None:
                settle_billed_request(self.reservation[0], outcome="unknown_stream_charge")
            else:
                _settle_sdk_billed_result(self.reservation, message, self.act_fn)

    def __enter__(self):
        try:
            return BilledMessageStream(self.inner.__enter__(), self, False)
        except BaseException as error:
            self.done = True
            _settle_sdk_billed_failure(self.reservation, error)
            raise

    def __exit__(self, *args):
        try:
            return self.inner.__exit__(*args)
        finally:
            self.finish_billed_stream()

    async def __aenter__(self):
        try:
            return BilledMessageStream(await self.inner.__aenter__(), self, True)
        except BaseException as error:
            self.done = True
            _settle_sdk_billed_failure(self.reservation, error)
            raise

    async def __aexit__(self, *args):
        try:
            return await self.inner.__aexit__(*args)
        finally:
            self.finish_billed_stream()


class BilledMessageStream:
    """Observe the provider's final message without changing stream iteration."""

    def __init__(self, inner, owner, is_async):
        self.inner, self.owner, self.is_async = inner, owner, is_async

    def __getattr__(self, name):
        value = getattr(self.inner, name)
        if name != self.owner.final_attr:
            return value
        if self.is_async:
            async def async_billed_final_message(*args, **kwargs):
                result = await value(*args, **kwargs)
                self.owner.finish_billed_stream(result)
                return result
            return async_billed_final_message

        def sync_billed_final_message(*args, **kwargs):
            result = value(*args, **kwargs)
            self.owner.finish_billed_stream(result)
            return result
        return sync_billed_final_message

    def __iter__(self):
        return iter(self.inner)

    def __aiter__(self):
        return self.inner.__aiter__()


def wrap_billed_stream_manager(manager, reservation, final_attr, act_fn):
    return BilledStreamManager(manager, reservation, final_attr, act_fn) if reservation else manager


def scoped_unsupported_sdk_wrapper(orig, is_async):
    """Fail closed on SDK surfaces whose charges cannot be bounded here."""
    def check():
        with _billed_ceiling_lock:
            if current_billed_ceiling_active():
                refuse_unbounded_billed_request("unsupported_surface", "SDK surface has no strict billed bound")

    if is_async:
        @functools.wraps(orig)
        async def async_unsupported_sdk_call(*args, **kwargs):
            check()
            return await orig(*args, **kwargs)
        return async_unsupported_sdk_call

    @functools.wraps(orig)
    def sync_unsupported_sdk_call(*args, **kwargs):
        check()
        return orig(*args, **kwargs)
    return sync_unsupported_sdk_call


# The longest ordinary token in the locally available cl100k_base and
# o200k_base vocabularies is 128 bytes. Use that as a conservative assumption
# in characters, but other model vocabularies need not obey it. Callers needing
# a hard guarantee must supply output_chars instead.
_ASSUMED_OUTPUT_CHARS_PER_TOKEN = 128
_WORST_JSON_CHARACTER = "\x00"


def _eval_pricing_request(judge, prompt, schema, output_cap):
    """Reconstruct the adapter's schema request for metered preflight pricing."""
    from spendguard.generate.execution import provider_for, cacheable_system, json_schema_request
    from spendguard.store.reference_data import apply_model_call_params
    from .billed_ceiling_scope import _EVAL_SYS, _canonical_eval_request_model
    judge = _canonical_eval_request_model(judge)
    provider = provider_for(judge)
    raw = judge.split(":", 1)[-1]
    if provider == "anthropic":
        system = ([{"type": "text", "text": _EVAL_SYS, "cache_control": {"type": "ephemeral"}}]
                  if cacheable_system(_EVAL_SYS) else _EVAL_SYS)
        request = {"model": raw, "max_tokens": output_cap, "system": system,
                   "messages": [{"role": "user", "content": prompt}]}
        schema_request = json_schema_request(provider, schema, model=raw)
        schema_prompt = schema_request.pop("_schema_prompt", None)
        schema_request.pop("_schema_fallback_reason", None)
        if schema_prompt:
            request["messages"][-1]["content"] += "\n" + schema_prompt
        request.update(schema_request)
        apply_model_call_params(raw, request, dialect="anthropic")
    else:
        request = {"model": raw, "max_tokens": output_cap,
                   "messages": [{"role": "system", "content": _EVAL_SYS},
                                {"role": "user", "content": prompt}]}
        schema_request = json_schema_request("openai" if provider == "openai" else "compat",
                                             schema, model=raw)
        schema_prompt = schema_request.pop("_schema_prompt", None)
        if schema_prompt:
            request["messages"][0]["content"] += "\n\n" + schema_prompt
        request.update(schema_request)
        apply_model_call_params(raw, request, dialect="openai")
    return provider, raw, request


def plan_actual_eval_billed(bar, sample, judge, shared_context=""):
    """Price the actual sample's shared judging plan, without making a call."""
    from spendguard.generate.execution import resolve_output_budget
    from spendguard.store.reference_data import strict_request_billed_bound, UnboundedRequestCost
    from .billed_ceiling_scope import _EVAL_SCHEMA, _eval_prompt_fits
    from .sample_judging import _plan_sample_judge_requests
    try:
        output_cap = resolve_output_budget(judge)
        plan = _plan_sample_judge_requests(judge, bar, sample, _eval_prompt_fits, _EVAL_SCHEMA,
                                           shared_context=shared_context)
        if plan["failure"]:
            return {"strict": None, "reason": plan["failure"], "plan": plan, "components": []}
        components = []
        for part in plan["requests"]:
            provider, raw, request = _eval_pricing_request(judge, part["prompt"], part["schema"], output_cap)
            amount, price_basis = strict_request_billed_bound(raw, provider, request, with_basis=True)
            components.append({"kind": part["kind"], "strict": amount, "request": request,
                               "provider": provider, "model": raw, "price_basis": price_basis})
        total = math.nextafter(math.fsum(c["strict"] for c in components), math.inf)
        return {"strict": total, "reason": None, "plan": plan, "components": components,
                "size_basis": plan["size_basis"], "price_basis": components[0]["price_basis"]}
    except UnboundedRequestCost as exc:
        return {"strict": None, "reason": exc.reason, "plan": None, "components": []}
    except (ValueError, TypeError, KeyError) as exc:
        return {"strict": None, "reason": str(exc), "plan": None, "components": []}


def _validate_eval_estimate_inputs(bar, task_inputs, judged_model, output_chars, output_tokens):
    if (output_chars is None) == (output_tokens is None):
        raise ValueError("provide exactly one of output_chars or output_tokens")
    value = output_chars if output_chars is not None else output_tokens
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("output bound must be a nonnegative integer")
    return _validate_eval_task_inputs(bar, task_inputs, judged_model), value


def _validate_eval_task_inputs(bar, task_inputs, judged_model):
    if not isinstance(judged_model, str) or not judged_model:
        raise ValueError("judged_model must be a nonempty model id")
    inputs = list(task_inputs)
    if not inputs or not all(isinstance(item, str) for item in inputs):
        raise ValueError("task_inputs must contain one or more strings")
    if not isinstance(bar, str) or not bar.strip():
        raise ValueError("bar must be nonempty")
    return inputs


def _eval_estimate_components(priced, judge):
    from spendguard.analyze.cost_estimation import provider_char_ratio, expected_output_tokens
    from spendguard.generate.execution import resolve_output_budget
    from spendguard.store.reference_data import realtime_cost
    counts = {kind: 0 for kind in ("decidability", "chunk", "whole")}
    components = []
    expected = 0.0
    for entry in priced["components"]:
        counts[entry["kind"]] += 1
        request = entry["request"]
        cap = resolve_output_budget(judge)
        out, basis = expected_output_tokens(judge, max_tokens=cap)
        inp = max(1, round(len(json.dumps(request, ensure_ascii=False)) / provider_char_ratio(entry["provider"])))
        estimate = (entry["strict"] if priced.get("price_basis") else
                    realtime_cost(entry["model"], inp, out, provider=entry["provider"]))
        expected += estimate
        components.append({"kind": entry["kind"], "strict": entry["strict"], "expected": estimate,
                           "expected_output_basis": basis})
    return counts, components, expected


def _eval_estimate_chunk_envelope(priced, judge, bar, sample, shared_context):
    """Bound the whole alternative and any redistributed chunk.

    Greedy chunk boundaries can only advance when item lengths decrease:
    each shorter suffix of a previously fitting chunk also fits. Therefore the
    maximal rendered sample bounds the number of chunks and their total bytes.
    A particular chunk can nevertheless grow as its boundary moves.
    """
    from spendguard.generate.execution import resolve_output_budget
    from spendguard.store.reference_data import strict_request_billed_bound
    from .billed_ceiling_scope import _EVAL_SCHEMA
    from .sample_judging import (_eval_sample_prompt, _prepare_eval_sample, _eval_chunk_prompt,
                                 _eval_render_item, _EVAL_CHUNK_SCHEMA)

    cap = resolve_output_budget(judge)
    def component(kind, prompt, schema):
        provider, raw, request = _eval_pricing_request(judge, prompt, schema, cap)
        return {"kind": kind, "strict": strict_request_billed_bound(raw, provider, request),
                "request": request, "provider": provider, "model": raw}

    _, body = _prepare_eval_sample(sample)
    whole = component("whole", _eval_sample_prompt(bar, body, shared_context), _EVAL_SCHEMA)
    if whole["strict"] > priced["strict"]:
        return [whole], math.nextafter(whole["strict"], math.inf), whole["strict"]
    # All maximal items bound any redistributed chunk, regardless of fit. This
    # synthetic request pays the output budget once and is never submitted.
    entries = [{"key": key, "item": _eval_render_item(item)} for key, item in enumerate(sample)]
    chunk = component("chunk", _eval_chunk_prompt(_WORST_JSON_CHARACTER * len(bar), entries, shared_context),
                      _EVAL_CHUNK_SCHEMA)
    preflight = max(part["strict"] for part in priced["components"] if part["kind"] == "decidability")
    largest = min(priced["strict"], max(preflight, chunk["strict"], whole["strict"]))
    return priced["components"], priced["strict"], largest


def estimate_eval_billed_cost(bar, task_inputs, judged_model, *, output_chars=None, output_tokens=None, model=None,
                              shared_context=""):
    """Estimate a retry-free eval without network or spend.

    The strict figure bounds retry-free judging when each actual item is exactly
    {'input': task_text, 'output': output_text}, with output_text a string of at
    most output_chars Unicode characters. Mapping
    items are rendered with json.dumps(ensure_ascii=False, sort_keys=True), then
    chunk entries are JSON-rendered again. Extra mapping fields invalidate the
    bound. output_tokens uses an assumed characters-per-token conversion, not a
    guaranteed tokenizer bound; provide output_chars for a hard size bound.
    Chunk counts describe the plan for the maximum-size rendered sample.
    The largest single request also covers redistribution between chunks.
    """
    from .billed_ceiling_scope import gate_eval_model
    inputs, value = _validate_eval_estimate_inputs(bar, task_inputs, judged_model, output_chars, output_tokens)
    judge = gate_eval_model(model)
    size = value if output_chars is not None else value * _ASSUMED_OUTPUT_CHARS_PER_TOKEN
    sample = [{"input": item, "output": _WORST_JSON_CHARACTER * size} for item in inputs]
    priced = plan_actual_eval_billed(bar.strip(), sample, judge, shared_context=shared_context)
    largest = None
    if priced["reason"] is None and priced["plan"]["method"] == "chunked":
        parts, total, largest = _eval_estimate_chunk_envelope(priced, judge, bar.strip(), sample, shared_context)
        priced = {**priced, "components": parts, "strict": total}
    counts, components, expected = _eval_estimate_components(priced, judge)
    return {"strict": priced["strict"], "expected": expected if priced["reason"] is None else None,
            "expected_basis": "estimate: calibrated provider characters per token", "request_counts": counts, "eval_model": judge,
            "largest_request_strict": largest if largest is not None else max((entry["strict"] for entry in components), default=None),
            "components": components, "output_size_basis": "characters" if output_chars is not None else "assumed",
            "size_basis": priced.get("size_basis"), "price_basis": priced.get("price_basis"),
            "reason": priced["reason"]}
