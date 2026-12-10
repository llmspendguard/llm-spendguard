"""Apply context-local billed reservations at the existing SDK call door."""

import functools
from urllib.parse import urlsplit

from .billed_ceiling_scope import (current_billed_ceiling_active, refuse_unbounded_billed_request,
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
            if not current_billed_ceiling_active():
                return await orig(resource, *args, **request)
            reservation = _reserve_sdk_billed_request(resource, args, request)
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
        if not current_billed_ceiling_active():
            return orig(resource, *args, **request)
        reservation = _reserve_sdk_billed_request(resource, args, request)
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
    if current_billed_ceiling_active():
        return _reserve_sdk_billed_request(resource, args, request)
    return None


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
