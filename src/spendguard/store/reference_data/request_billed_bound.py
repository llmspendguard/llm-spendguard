"""Strict, fail-closed upper bounds for supported text-generation requests."""
import json
import math
from fractions import Fraction

from . import pricing


class UnboundedRequestCost(ValueError):
    """A request cannot be bounded from the available pricing or wire parameters."""

    def __init__(self, reason, detail):
        self.reason = reason
        super().__init__(f"{reason}: {detail}")


_TEXT_REQUEST_FIELDS = frozenset({
    "model", "messages", "system", "max_tokens", "max_completion_tokens", "max_output_tokens",
    "temperature", "top_p", "top_k", "stop", "stop_sequences", "stream", "stream_options",
    "tools", "tool_choice", "output_config", "parallel_tool_calls", "response_format", "metadata", "user",
    "reasoning_effort", "thinking", "seed", "frequency_penalty", "presence_penalty", "logit_bias",
    "logprobs", "top_logprobs", "n", "store", "service_tier",
    "prompt_cache_options", "cache_control",
})
_TEXT_BLOCK_TYPES = frozenset({"text", "tool_use", "tool_result"})
_OUTPUT_CAP_FIELDS = ("max_tokens", "max_completion_tokens", "max_output_tokens")
_CACHE_WRITE_RATE_FIELDS = frozenset(("cache_write", "cache_write_1h", "cache_write_12h"))


def _require_boundable_text_content(content):
    if isinstance(content, str) or content is None:
        return
    if not isinstance(content, list):
        raise UnboundedRequestCost("unsupported_content", "content is not text or text blocks")
    for block in content:
        if not isinstance(block, dict) or block.get("type") not in _TEXT_BLOCK_TYPES:
            raise UnboundedRequestCost("unsupported_content", "non-text or opaque content block")
        if block["type"] == "tool_result":
            _require_boundable_text_content(block.get("content"))
        elif block["type"] == "text" and not isinstance(block.get("text"), str):
            raise UnboundedRequestCost("unsupported_content", "text block lacks text")


def _require_boundable_request_shape(provider, request):
    if provider not in ("openai", "anthropic"):
        raise UnboundedRequestCost("reasoning_outside_cap", "provider cap behavior is not established")
    if not isinstance(request, dict) or set(request) - _TEXT_REQUEST_FIELDS:
        raise UnboundedRequestCost("unsupported_content", "unknown request parameters")
    if request.get("service_tier") not in (None, "default"):
        raise UnboundedRequestCost("unknown_price", "service tier has no established rate")
    if request.get("n", 1) != 1:
        raise UnboundedRequestCost("unsupported_content", "multiple completions are not bounded")
    _require_boundable_prompt_cache_options(provider, request.get("prompt_cache_options"))
    if request.get("cache_control") is not None and provider != "anthropic":
        raise UnboundedRequestCost("unsupported_content", "top-level cache control is vendor-specific")
    _require_boundable_messages(request)
    _require_boundable_tools(provider, request)


def _require_boundable_prompt_cache_options(provider, cache_options):
    """Reject cache modes and lifetimes whose wire behavior is not priced here."""
    if cache_options is not None:
        if provider != "openai" or not isinstance(cache_options, dict):
            raise UnboundedRequestCost("unsupported_content", "unsupported prompt cache options")
        if set(cache_options) - {"mode", "ttl"} or cache_options.get("mode") not in (None, "implicit", "explicit"):
            raise UnboundedRequestCost("unsupported_content", "unsupported prompt cache options")
        if cache_options.get("ttl") not in (None, "30m", "12h"):
            raise UnboundedRequestCost("unsupported_content", "unsupported prompt cache lifetime")


def _require_boundable_messages(request):
    messages = request.get("messages")
    if not isinstance(messages, list):
        raise UnboundedRequestCost("unsupported_content", "messages must be a list")
    for message in messages:
        if not isinstance(message, dict):
            raise UnboundedRequestCost("unsupported_content", "message is not an object")
        if set(message) - {"role", "content", "name", "tool_calls", "tool_call_id", "refusal", "function_call"}:
            raise UnboundedRequestCost("unsupported_content", "message contains opaque fields")
        _require_boundable_text_content(message.get("content"))
    _require_boundable_text_content(request.get("system"))


def _require_boundable_tools(provider, request):
    for tool in request.get("tools") or ():
        if not isinstance(tool, dict) or tool.get("type") not in (None, "function"):
            raise UnboundedRequestCost("unsupported_content", "server-side or opaque tool")
        if provider == "openai" and tool.get("type") != "function":
            raise UnboundedRequestCost("unsupported_content", "unsupported tool type")


def _positive_request_cap(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _request_output_cap(provider, request):
    caps = [(field, request[field]) for field in _OUTPUT_CAP_FIELDS if request.get(field) is not None]
    if len(caps) != 1 or not _positive_request_cap(caps[0][1]):
        raise UnboundedRequestCost("missing_output_cap", "a single positive integer output cap is required")
    field, cap = caps[0]
    if provider == "anthropic" and field != "max_tokens":
        raise UnboundedRequestCost("missing_output_cap", "Anthropic requires max_tokens")
    if provider == "openai" and field != "max_completion_tokens":
        raise UnboundedRequestCost("reasoning_outside_cap", "reasoning-inclusive completion cap required")
    return cap


def _request_bound_with_optional_basis(bound, rate_basis, with_basis):
    """Keep the original numeric door while letting planners retain an estimate's provenance."""
    return (bound, rate_basis) if with_basis else bound


def _bounded_structured_format_input(provider, request, input_tokens):
    """Add the measured allowance for Anthropic and the same estimate elsewhere."""
    format_sent = ((provider == "anthropic" and (request.get("output_config") or {}).get("format"))
                   or (provider != "anthropic" and (request.get("response_format") or {}).get("type") == "json_schema"))
    if not format_sent:
        return input_tokens
    from .model_catalog import ANTHROPIC_FORMAT_PROMPT_ALLOWANCE_TOKENS
    return input_tokens + ANTHROPIC_FORMAT_PROMPT_ALLOWANCE_TOKENS


def _request_nested_dicts(node):
    """Visit each object in the request's nested wire shape."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _request_nested_dicts(value)
    elif isinstance(node, list):
        for value in node:
            yield from _request_nested_dicts(value)


def _request_cache_ttl(request):
    """Read explicit Anthropic cache markers from the bounded request tree."""
    ttl = None
    for node in _request_nested_dicts(request):
        marker = node.get("cache_control")
        if marker is None:
            continue
        if (not isinstance(marker, dict) or marker.get("type") != "ephemeral"
                or marker.get("ttl") not in (None, "5m", "1h")):
            raise UnboundedRequestCost("unsupported_content", "unsupported cache marker")
        ttl = "1h" if marker.get("ttl") == "1h" else ttl or "5m"
    return ttl


def _require_boundable_openai_breakpoint(marker):
    if (not isinstance(marker, dict) or marker.get("mode") != "explicit"
            or marker.get("ttl") not in (None, "30m", "12h")
            or set(marker) - {"mode", "ttl"}):
        raise UnboundedRequestCost("unsupported_content", "unsupported cache breakpoint")


def _request_openai_breakpoint_ttl(request, cache_options):
    """Find the longest lifetime an explicit OpenAI breakpoint can write."""
    ttl = None
    for node in _request_nested_dicts(request):
        marker = node.get("prompt_cache_breakpoint")
        if marker is None:
            continue
        _require_boundable_openai_breakpoint(marker)
        effective_ttl = marker.get("ttl") or cache_options.get("ttl") or "30m"
        ttl = "12h" if effective_ttl == "12h" else ttl or "30m"
    return ttl


def _request_cache_write_key(provider, cache_ttl, cache_options):
    """Map the requested lifetime onto the catalogue's distinct write price."""
    if provider == "openai" and (cache_ttl == "12h" or cache_options.get("mode") != "explicit"
                                 and cache_options.get("ttl") == "12h"):
        return "cache_write_12h"
    if cache_ttl == "1h":
        return "cache_write_1h"
    return "cache_write"


def _request_may_write_cache(rates, cache_ttl, cache_options):
    """Use the recorded model behavior; unknown behavior retains the safe write bound."""
    if cache_options.get("mode") == "explicit":
        return cache_ttl is not None
    behavior = rates.get("cache_write_behavior")
    return (cache_ttl is not None or behavior == "implicit"
            or behavior is None and rates.get("cache_write") is not None)


def _request_prompt_tier_rates(rates, input_tokens):
    """Use the future catalogue tier selector when present, then the current tier shape."""
    prompt_tier = getattr(pricing, "price_card_rates_for_prompt", None)
    if prompt_tier is not None:
        return prompt_tier(rates, input_tokens)
    long_context = rates.get("long_context")
    return ({**rates, **long_context} if isinstance(long_context, dict)
            and input_tokens > long_context["threshold_prompt_tokens"] else rates)


def _nonnegative_request_token_rates(*rates):
    """Reject malformed catalogue rates before reserving the cost ceiling."""
    if any(rate < 0 for rate in rates):
        raise UnboundedRequestCost("unknown_price", "invalid rate")


def _request_upper_token_rates(rates, provider, request, input_tokens):
    """Choose the reachable price tier and input token classes for this request."""
    rates = _request_prompt_tier_rates(rates, input_tokens)
    fresh_rate = Fraction(str(rates["in_"]))
    cached_rate = Fraction(str(rates.get("cached_in") or rates["in_"]))
    cache_options = request.get("prompt_cache_options") or {}
    cache_ttl = (_request_cache_ttl(request) if provider == "anthropic"
                 else _request_openai_breakpoint_ttl(request, cache_options))
    cache_key = _request_cache_write_key(provider, cache_ttl, cache_options)
    may_write = _request_may_write_cache(rates, cache_ttl, cache_options)
    write_basis = None
    if may_write and rates.get(cache_key) is None:
        write_rate, write_basis = _estimated_vendor_cache_write_rate(provider, cache_key, fresh_rate)
    else:
        write_rate = Fraction(str(rates[cache_key])) if may_write else None
    output_rate = Fraction(str(rates["out"]))
    _nonnegative_request_token_rates(fresh_rate, cached_rate, output_rate,
                                     *(() if write_rate is None else (write_rate,)))
    return max(fresh_rate, cached_rate, *(() if write_rate is None else (write_rate,))), output_rate, write_basis


def _estimated_vendor_cache_write_rate(provider, cache_key, fresh_rate):
    """Use the highest catalogued vendor write rate for this lifetime, else its highest write/input ratio."""
    from .model_catalog import chat_models
    lifetime_rates = []
    ratios = []
    for vendor, model in chat_models(provider):
        try:
            card = pricing.price(model, provider=vendor)
        except pricing.PriceUnknownError:
            continue
        if card.get(cache_key) is not None:
            lifetime_rates.append(Fraction(str(card[cache_key])))
        input_rate = card.get("in_")
        if input_rate:
            ratios.extend(Fraction(str(value)) / Fraction(str(input_rate))
                          for key, value in card.items() if key in _CACHE_WRITE_RATE_FIELDS and value is not None)
    if lifetime_rates:
        return max(lifetime_rates), f"estimated cache write rate: highest {provider} {cache_key} catalogue rate"
    if ratios:
        return fresh_rate * max(ratios), f"estimated cache write rate: highest {provider} write/input catalogue ratio"
    raise UnboundedRequestCost("unknown_price", f"no {provider} cache write price or ratio is catalogued")


def strict_request_billed_bound(model: str, provider: str, request: dict, *, with_basis=False) -> float:
    """Return an upward-rounded realtime dollar bound for one supported text request.

    Unsupported request shapes and providers without established reasoning-cap behavior raise
    UnboundedRequestCost with a named ``reason``. Unknown model rates use a catalog bound.
    """
    _require_boundable_request_shape(provider, request)
    if request.get("model") != model:
        raise UnboundedRequestCost("unknown_price", "request model differs from priced model")
    cap = _request_output_cap(provider, request)
    try:
        payload = json.dumps(request, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        input_tokens = len(payload.encode("utf-8"))
    except (TypeError, ValueError, UnicodeError) as exc:
        raise UnboundedRequestCost("unsupported_content", "request is not serializable text") from exc
    # Rate uncertainty changes the price bound, while the request-shape checks above still guard the wire payload.
    try:
        rates, rate_basis = pricing.price_or_estimated_bound(model, provider)
        if rates.get("provider") != provider:
            raise UnboundedRequestCost("unknown_price", "model price is not provider-qualified")
        input_tokens = _bounded_structured_format_input(provider, request, input_tokens)
        input_rate, output_rate, write_basis = _request_upper_token_rates(rates, provider, request, input_tokens)
        exact = (Fraction(input_tokens) * input_rate
                 + Fraction(cap) * output_rate) / Fraction(pricing.ONE_MILLION)
        bound = math.nextafter(float(exact), math.inf)
        basis = f"{rate_basis}; {write_basis}" if write_basis else rate_basis
        return _request_bound_with_optional_basis(bound, basis, with_basis)
    except UnboundedRequestCost:
        raise
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise UnboundedRequestCost("unknown_price", "model has no usable realtime price") from exc
