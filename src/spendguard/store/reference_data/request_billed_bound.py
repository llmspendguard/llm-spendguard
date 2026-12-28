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
    "tools", "tool_choice", "parallel_tool_calls", "response_format", "metadata", "user",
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


def _request_bound_with_optional_basis(bound, rate_basis, with_basis):
    """Keep the original numeric door while letting planners retain an estimate's provenance."""
    return (bound, rate_basis) if with_basis else bound


def strict_request_billed_bound(model: str, provider: str, request: dict, *, with_basis=False):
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
        fresh_rate = Fraction(str(rates["in_"]))
        cached_rate = Fraction(str(rates.get("cached_in") or rates["in_"]))
        write_rate = max(Fraction(str(rates.get("cache_write") or rates["in_"])),
                         fresh_rate * Fraction(str(pricing.CACHE_WRITE_1H_MULTIPLIER)))
        output_rate = Fraction(str(rates["out"]))
        if any(rate < 0 for rate in (fresh_rate, cached_rate, write_rate, output_rate)):
            raise UnboundedRequestCost("unknown_price", "invalid rate")
        exact = (Fraction(input_tokens) * max(fresh_rate, cached_rate, write_rate)
                 + Fraction(cap) * output_rate) / Fraction(pricing.ONE_MILLION)
        bound = math.nextafter(float(exact), math.inf)
        return _request_bound_with_optional_basis(bound, rate_basis, with_basis)
    except UnboundedRequestCost:
        raise
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise UnboundedRequestCost("unknown_price", "model has no usable realtime price") from exc
