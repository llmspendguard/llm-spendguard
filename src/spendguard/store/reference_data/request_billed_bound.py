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
})
_TEXT_BLOCK_TYPES = frozenset({"text", "tool_use", "tool_result"})
_OUTPUT_CAP_FIELDS = ("max_tokens", "max_completion_tokens", "max_output_tokens")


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
    _require_boundable_messages(request)
    _require_boundable_tools(provider, request)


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


def _bounded_anthropic_structured_input(model, provider, request, input_tokens):
    """A vendor-added grammar prompt cannot exceed the recorded input context window."""
    # Anthropic says structured output adds a hidden system prompt but gives no
    # token count for it. Pricing only the serialized request would therefore
    # claim an upper bound smaller than a possible bill. A successful request
    # cannot consume more input than the recorded model context window, so use
    # that entire window when format is present. Unknown window means no bound.
    if provider != "anthropic" or not (request.get("output_config") or {}).get("format"):
        return input_tokens
    from .model_catalog import model_record
    record = model_record(model) or {}
    window = (record.get("context_window") or {}).get("value")
    if not _positive_request_cap(window):
        raise UnboundedRequestCost("unknown_input_window", "structured-output prompt overhead lacks a bounded context window")
    return max(input_tokens, window)


def _strict_request_rate_bound(rates, input_tokens, cap):
    """Price all input at the most expensive supported cache and context tier."""
    # Haiku's long-context tier has higher input, output, and cache rates.
    # A strict ceiling cannot rely on a guessed prompt-token threshold: the
    # vendor's hidden prompt could cross it. Charge the full request at the
    # highest applicable tier and the highest input cache state. Fraction
    # keeps decimal rate arithmetic exact until the final upward float step.
    long_context = rates.get("long_context")
    if isinstance(long_context, dict):
        rates = {**rates, **long_context}
    fresh_rate = Fraction(str(rates["in_"]))
    cached_rate = Fraction(str(rates.get("cached_in") or rates["in_"]))
    write_rate = max(Fraction(str(rates.get("cache_write_1h") or rates.get("cache_write") or rates["in_"])),
                     fresh_rate * Fraction(str(pricing.CACHE_WRITE_1H_MULTIPLIER)))
    output_rate = Fraction(str(rates["out"]))
    if any(rate < 0 for rate in (fresh_rate, cached_rate, write_rate, output_rate)):
        raise UnboundedRequestCost("unknown_price", "invalid rate")
    exact = (Fraction(input_tokens) * max(fresh_rate, cached_rate, write_rate)
             + Fraction(cap) * output_rate) / Fraction(pricing.ONE_MILLION)
    return math.nextafter(float(exact), math.inf)


def strict_request_billed_bound(model: str, provider: str, request: dict) -> float:
    """Return an upward-rounded realtime dollar bound for one supported text request.

    Unknown rates, unsupported request shapes, and providers without established reasoning-cap
    behavior raise UnboundedRequestCost with a named ``reason``.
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
    try:
        rates = pricing.price(model, provider=provider)
        if rates.get("provider") != provider:
            raise UnboundedRequestCost("unknown_price", "model price is not provider-qualified")
        input_tokens = _bounded_anthropic_structured_input(model, provider, request, input_tokens)
        return _strict_request_rate_bound(rates, input_tokens, cap)
    except UnboundedRequestCost:
        raise
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise UnboundedRequestCost("unknown_price", "model has no usable realtime price") from exc
