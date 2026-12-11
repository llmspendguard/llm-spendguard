"""Raw-HTTP capture — spend that bypasses the SDKs becomes visible.

The gate patches SDK surfaces; a `curl`-style `httpx`/`requests`/stdlib-`urllib` call straight at a
provider API in a gated venv used to be completely invisible (not estimated, not recorded, and — for
realtime — not even reconcilable without an admin key). This layer patches the HTTP clients themselves
for KNOWN provider hosts and, capture-first and strictly FAIL-OPEN:

  • parses usage out of KNOWN response shapes (chat/completions, responses, messages, embeddings)
    → records into the SAME realtime ledger as the SDK gate;
  • anything else to a provider host → a LOUD `raw_http_unmetered` audit event (feeds coverage/leak
    thinking: UNKNOWN spend stays visible, never $0-clean).

Outside a billed ceiling it never blocks or alters a request or response; this
layer exists so raw calls can't be SILENT. Double-count safety: the SDKs run on httpx underneath, so
every gated SDK wrapper sets a ContextVar while the real call runs and this layer skips those. The
scoped containment wrappers install even when optional recording is disabled, without enabling recording. Each
wrapper checks the destination before dispatch and preserves the original send method and response outside a scope.
Already-installed capture wrappers perform the same check themselves; repeated arming leaves either wrapper intact.
Future imports are also hooked, so importing an HTTP client after entering a scope cannot skip the pre-send check.
Containment reads the destination from the request object before dispatch. For urllib it applies the existing POST
selection used by capture, including Request instances and their explicit HTTP method. It does not consume a body,
alter a request, or parse a response. SDK traffic is exempt from this transport check only while the SDK door's
context marker is active, because the door has already performed its own reservation or refusal.

The scope-only transport wrapper is distinct from the ordinary capture wrapper. It exists when HTTP recording is
configured off, so entering a scope cannot accidentally turn recording on. Both synchronous and asynchronous
httpx sends are wrapped, alongside requests and urllib. An installed marker makes repeated entry idempotent. The
wrappers remain harmless after exit because the decision reads the current scope when a request is dispatched.

Provider attribution uses the same known-host mapping as ordinary raw HTTP capture. Unrecognized destinations are
outside this interception contract; a provider SDK that bypasses these transports has its own door or refusal path.
Underlying clients keep their original signatures, and an intercepted request is refused before any send occurs.
Bedrock uses botocore dispatch rather than these HTTP clients; its own operation predicate and containment wrapper
handle that separate path. The common scope tracks refusals from both paths in the same request snapshot.
The containment callback raises outside response capture's fail-open handler, so its refusal cannot be downgraded
to a warning after the request has been sent. Client transport errors otherwise continue to propagate normally.
Scope entry requires the gate's installer to be wired before these hooks are armed.
stdlib `urllib` patch (the SDKs never use urllib) hooks OpenerDirector.open — the single chokepoint every
`urlopen()` / `build_opener().open()` funnels through, so `from urllib.request import urlopen` callers are
covered too — and captures raw provider POSTs only (token spend is always a POST; GET reads never bill).
urllib's HTTPResponse is read-once (httpx/requests buffer; urllib does not), so it RE-SERVES the body on
the SAME response object and the caller still receives it unchanged.

FAIL-OPEN, WITH ONE EXCEPTION: a genuine malfunction is swallowed (capture must never break the caller's
already-completed call), but a DELIBERATE stop — a spend refusal / dispatch deadline
(gate.resolve_deliberate_stop_types) — is RE-RAISED, never downgraded to 'keep going' (the [deliberate-refusal
never fail-open] doctrine).

Knob: gate.http_capture = on|off (env SPENDGUARD_HTTP_CAPTURE, default on).
"""
import contextvars
import json
import os
import sys

from .urllib_capture_cleanup import capture_urllib_with_refusal_cleanup

# set by the SDK gate wrappers around the real call — HTTP-level capture skips SDK-originated traffic
in_sdk_call = contextvars.ContextVar("spendguard_in_sdk_call", default=False)

PROVIDER_HOSTS = {
    "api.openai.com": "openai",
    "api.anthropic.com": "anthropic",
    "generativelanguage.googleapis.com": "google",
}
_warned_paths = set()

# Bound the buffered read of a urllib response: big enough for a large embeddings batch, small enough that a
# pathological / oversized provider response cannot OOM the host. A body whose Content-Length exceeds this (or is
# unknown/chunked) is NOT drained — it is logged visible instead, so capture never trades a hang/OOM for a row.
_MAX_CAPTURE_BYTES = 64 * 1024 * 1024


def _enabled():
    v = os.environ.get("SPENDGUARD_HTTP_CAPTURE")
    if v is not None:
        return v.strip().lower() not in ("0", "off", "false", "no")
    try:
        from ... import config
        return str(config._cfg_get("gate", "http_capture", "on")).lower() != "off"
    except Exception:
        return True


def _is_deliberate_stop(e):
    """True iff `e` is a DELIBERATE stop — a spend refusal or dispatch deadline (gate.resolve_deliberate_stop_types). Such
    an exception must PROPAGATE out of a fail-open capture handler, never be swallowed as if it were a malfunction
    (the [deliberate-refusal never fail-open] doctrine — the CONCEPT, so a new refusal subclass is covered without
    editing an enumerated tuple). A genuine malfunction returns False → the caller swallows it so a bookkeeping
    hiccup never breaks the user's already-completed call."""
    try:
        import spendguard.manage.admission.admission_accessors as gate
        return isinstance(e, gate.resolve_deliberate_stop_types())
    except Exception:
        return False


def _usage_from_json(body):
    from .realtime_spend_recorder import extract_raw_http_usage
    return extract_raw_http_usage(body)


def _is_batch_control_path(path):
    from .realtime_spend_recorder import is_raw_http_batch_control_path
    return is_raw_http_batch_control_path(path)


def _capture(host, path, status, body_bytes):
    """Record one raw provider response. Known usage shape → realtime ledger; else a loud unmetered event."""
    try:
        provider = PROVIDER_HOSTS.get(host)
        if provider is None or status is None or int(status) >= 400:
            return
        got = None
        try:
            got = _usage_from_json(json.loads(body_bytes))
        except Exception:
            got = None
        import spendguard.manage.admission.admission_accessors as gate
        if got and (got[1] or got[2]):
            model, i, o = got
            gate.resolve__record_rt(model, {"model": model, "raw_http": True}, i, o, provider=provider)
            return
        key = (host, path.split("?")[0])
        intent = None
        try:
            from spendguard.store.call_corpus import call_corpus_accessors as _call_corpus_accessors
            intent = (_call_corpus_accessors.resolve_calls_current() or {}).get("intent")   # attribute the event to the live job when one is set
        except Exception:
            intent = None
        if _is_batch_control_path(key[1]):
            # A batch/file CONTROL-PLANE call (submission or status poll) carries no token usage BY NATURE — the
            # generation it sets up bills later and reconciles by batch_id. Recording it as "unmetered SPEND" is a
            # false leak signal, so log it as a benign control event (attributed), not the loud spend-invisible warning.
            gate.resolve__log({"kind": "batch_control_http", "provider": provider, "host": host, "path": key[1],
                       "intent": intent, "decision": "control_plane_no_usage"})
            return
        gate.resolve__log({"kind": "raw_http_unmetered", "provider": provider, "host": host,
                   "path": key[1], "intent": intent, "decision": "recorded_unmetered"})
        if key not in _warned_paths:
            _warned_paths.add(key)
            print(f"[spend_gate] WARN raw HTTP call to {host}{key[1]} carried no parseable usage — "
                  f"logged UNMETERED (spend invisible until reconcile; prefer the SDK so it's gated)",
                  file=sys.stderr)
    except Exception as e:
        if _is_deliberate_stop(e):                        # a spend refusal must surface, never be swallowed here
            raise
        # a genuine malfunction is swallowed — capture must never affect the caller


def _refuse_scoped_raw_provider(host):
    """Refuse captured provider traffic before send when its cost cannot be reserved."""
    if host not in PROVIDER_HOSTS or in_sdk_call.get():
        return
    refuse_scoped_captured_transport("raw_http_unreserved", "captured provider HTTP request cannot be reserved")


def refuse_scoped_captured_transport(reason, detail):
    """Route captured transport refusals through the admission-domain seam."""
    from spendguard.manage.admission import admission_accessors
    admission_accessors.resolve_refuse_unreserved_scoped_transport(reason, detail)


def _wrap_httpx_send(orig, is_async):
    import functools
    if is_async:
        @functools.wraps(orig)
        async def w(self, request, **kw):
            _refuse_scoped_raw_provider(request.url.host)
            r = await orig(self, request, **kw)
            if _enabled() and not in_sdk_call.get():
                try:
                    if request.url.host in PROVIDER_HOSTS and not kw.get("stream", False):
                        await r.aread()
                        _capture(request.url.host, request.url.path, r.status_code, r.content)
                except Exception as e:
                    if _is_deliberate_stop(e):
                        raise
            return r
    else:
        @functools.wraps(orig)
        def w(self, request, **kw):
            _refuse_scoped_raw_provider(request.url.host)
            r = orig(self, request, **kw)
            if _enabled() and not in_sdk_call.get():
                try:
                    if request.url.host in PROVIDER_HOSTS and not kw.get("stream", False):
                        r.read()
                        _capture(request.url.host, request.url.path, r.status_code, r.content)
                except Exception as e:
                    if _is_deliberate_stop(e):
                        raise
            return r
    w._spend_gated = True
    return w


def _wrap_requests_send(orig):
    import functools

    @functools.wraps(orig)
    def w(self, request, **kw):
        from urllib.parse import urlparse
        _refuse_scoped_raw_provider(urlparse(request.url or "").hostname)
        r = orig(self, request, **kw)
        if _enabled() and not in_sdk_call.get():
            try:
                from urllib.parse import urlparse
                u = urlparse(request.url or "")
                if u.hostname in PROVIDER_HOSTS and not kw.get("stream", False):
                    _capture(u.hostname, u.path, r.status_code, r.content)
            except Exception as e:
                if _is_deliberate_stop(e):
                    raise
        return r
    w._spend_gated = True
    return w


def _urllib_target(fullurl, data):
    return resolve_raw_urllib_target(fullurl, data)


def _capture_urllib(fullurl, data, resp):
    """Capture one raw stdlib-urllib provider response WITHOUT consuming it for the caller.

    urllib returns a read-once http.client.HTTPResponse (httpx/requests buffer; urllib does not), so we read the
    body then RE-SERVE the same bytes from a BytesIO on the response object — the caller's later .read()/.json()/
    iteration see the full body unchanged, and every other HTTPResponse method/attribute is preserved. Only a
    BOUNDED, non-streaming body from a billable POST to a known provider host is read: a stream (SSE), an oversized
    body, or an unknown-length (chunked) body is left UNTOUCHED and logged VISIBLE (never silently $0), so capture
    can never OOM, hang, or half-consume the caller. A read that fails is logged too — a billable call is never
    dropped in silence."""
    from urllib.parse import urlparse
    url, is_post = _urllib_target(fullurl, data)
    host = urlparse(url).hostname
    if host not in PROVIDER_HOSTS or not is_post:        # only billable POSTs to a known provider host
        return
    try:
        import spendguard.manage.admission.admission_accessors as budget
        if budget.resolve_is_reading_history():                  # a history read is not spend (reconcile/oracle downloads)
            return
    except Exception:
        pass
    path = urlparse(url).path.split("?")[0]
    status = getattr(resp, "status", None)
    if status is None:
        status = getattr(resp, "code", None)
    ctype, clen = "", None
    try:
        h = getattr(resp, "headers", None)
        if h is not None:
            ctype = (h.get("Content-Type", "") or "").lower()
            cl = h.get("Content-Length")
            clen = int(cl) if cl not in (None, "") else None
    except Exception:
        pass
    import spendguard.manage.admission.admission_accessors as gate
    # Whether a response is safe to read for usage is decided MECHANICALLY by its declared size — never by
    # classifying the content-type. A body is buffered only when it has a Content-Length within the cap; anything
    # else (a stream, which carries no Content-Length whether it is SSE or ndjson; an oversized body; or an
    # unknown length) is left UNDRAINED and logged VISIBLE, with the raw content-type recorded as CONTEXT (not a
    # decision). So capture never OOMs, hangs, or half-consumes the caller, and never records a $0-silent drop.
    if clen is None:
        reason = "recorded_unmetered_unbuffered"        # no Content-Length → a stream / chunked body: don't drain
    elif clen > _MAX_CAPTURE_BYTES:
        reason = "recorded_unmetered_oversized"
    else:
        reason = None
    if reason is not None:
        gate.resolve__log({"kind": "raw_http_unmetered", "provider": PROVIDER_HOSTS[host], "host": host,
                   "path": path, "content_type": ctype or None, "decision": reason})
        return
    try:
        body = resp.read()                               # bounded by the declared Content-Length (<= cap): a safe read
    except Exception as e:
        if _is_deliberate_stop(e):
            raise
        # a failed read must not silently drop a billable call — keep it VISIBLE (never counted as free).
        gate.resolve__log({"kind": "raw_http_unmetered", "provider": PROVIDER_HOSTS[host], "host": host,
                   "path": path, "decision": "recorded_unmetered_read_failed", "error": type(e).__name__})
        return
    import io
    buf = io.BytesIO(body)
    for _m in ("read", "readline", "readlines", "readinto"):   # re-serve the SAME bytes to the caller (read-once fix)
        try:
            setattr(resp, _m, getattr(buf, _m))
        except Exception:
            pass
    _capture(host, path, status, body)


def _wrap_urllib_open(orig):
    """Wrap urllib.request.OpenerDirector.open — the single chokepoint `urlopen()` and `build_opener().open()`
    both funnel through, so ALL raw-urllib callers are covered (patching `urlopen` alone misses a
    `from urllib.request import urlopen` binding and every custom opener). Do NOT also patch `urlopen`, or a call
    is captured twice."""
    import functools

    @functools.wraps(orig)
    def w(self, fullurl, data=None, *args, **kw):
        from urllib.parse import urlparse
        url, is_post = _urllib_target(fullurl, data)
        if is_post:
            _refuse_scoped_raw_provider(urlparse(url).hostname)
        resp = orig(self, fullurl, data, *args, **kw)
        if _enabled() and not in_sdk_call.get():
            capture_urllib_with_refusal_cleanup(_capture_urllib, _is_deliberate_stop, fullurl, data, resp)
        return resp
    w._spend_gated = True
    return w


def _install_imported_httpx_capture(httpx):
    """Wire a completed httpx import without importing its optional CLI dependencies at startup."""
    try:
        if not getattr(httpx.Client.send, "_spend_gated", False):
            httpx.Client.send = _wrap_httpx_send(httpx.Client.send, False)
        if not getattr(httpx.AsyncClient.send, "_spend_gated", False):
            httpx.AsyncClient.send = _wrap_httpx_send(httpx.AsyncClient.send, True)
    except Exception:
        pass


def _install_imported_requests_capture(requests):
    """Wire a completed requests import without loading its HTTP/charset stack for unrelated callers."""
    try:
        if not getattr(requests.Session.send, "_spend_gated", False):
            requests.Session.send = _wrap_requests_send(requests.Session.send)
    except Exception:
        pass


def install() -> bool:
    """Wire imported HTTP clients, or arm capture before their imports return; always wire stdlib urllib.

    The same post-import mechanism as the SDK gate preserves capture for clients imported later, without
    importing httpx's CLI/rendering dependencies or requests' HTTP/charset stack in every interpreter.
    Client wrappers remain idempotent and fail-open; urllib remains eager and needs no optional dependency.
    Returns True iff at least one client is now wrapped.
    """
    from spendguard.manage.admission.admission_accessors import resolve__register_gate_package_postimport as _register_gate_package_postimport

    _register_gate_package_postimport("httpx", _install_imported_httpx_capture)
    _register_gate_package_postimport("requests", _install_imported_requests_capture)
    wired = False
    try:
        import urllib.request                            # stdlib — always importable; OpenerDirector.open is the ONE
        if not getattr(urllib.request.OpenerDirector.open, "_spend_gated", False):   # chokepoint (urlopen calls it)
            urllib.request.OpenerDirector.open = _wrap_urllib_open(urllib.request.OpenerDirector.open)
        wired = True
    except Exception:
        pass
    return wired


def _arm_billed_ceiling_bedrock(_module):
    from .bedrock_adapter import _OPS, _STREAM_OPS
    from .bedrock_adapter import is_captured_bedrock_invocation
    from spendguard.manage.admission.admission_accessors import resolve_install_scoped_bedrock_containment
    if not resolve_install_scoped_bedrock_containment(
            _OPS | _STREAM_OPS, is_captured_bedrock_invocation, refuse_scoped_captured_transport):
        raise RuntimeError("Bedrock interception could not be installed")




def _arm_billed_ceiling_httpx(httpx):
    from spendguard.manage.admission.admission_accessors import resolve_install_scoped_transport
    resolve_install_scoped_transport(httpx.Client, "send", scoped_httpx_containment_host, _refuse_scoped_raw_provider)
    resolve_install_scoped_transport(httpx.AsyncClient, "send", scoped_httpx_containment_host,
                             _refuse_scoped_raw_provider, asynchronous=True)


def _arm_billed_ceiling_requests(requests):
    from spendguard.manage.admission.admission_accessors import resolve_install_scoped_transport
    resolve_install_scoped_transport(requests.Session, "send", scoped_requests_containment_host, _refuse_scoped_raw_provider)


def arm_billed_ceiling_transports():
    """Install scope-only transport interception before the ceiling opens."""
    import urllib.request
    from spendguard.manage.admission.admission_accessors import resolve__register_gate_package_postimport
    from functools import partial
    from spendguard.manage.admission.admission_accessors import resolve_install_scoped_transport
    from .spend_capture_accessors import set_refuse_scoped_captured_transport_resolver
    set_refuse_scoped_captured_transport_resolver(refuse_scoped_captured_transport)
    resolve_install_scoped_transport(urllib.request.OpenerDirector, "open",
                             partial(scoped_urllib_containment_host, _urllib_target), _refuse_scoped_raw_provider)
    resolve__register_gate_package_postimport("httpx", _arm_billed_ceiling_httpx)
    resolve__register_gate_package_postimport("requests", _arm_billed_ceiling_requests)
    resolve__register_gate_package_postimport("botocore.client", _arm_billed_ceiling_bedrock)



def scoped_httpx_containment_host(request, **_kwargs):
    return request.url.host


def scoped_requests_containment_host(request, **_kwargs):
    from urllib.parse import urlparse
    return urlparse(request.url or "").hostname


def scoped_urllib_containment_host(urllib_target, fullurl, data=None, *_args, **_kwargs):
    from urllib.parse import urlparse
    url, is_post = urllib_target(fullurl, data)
    return urlparse(url).hostname if is_post else None



def resolve_raw_urllib_target(fullurl, data):
    """(url, is_post) from OpenerDirector.open's (fullurl, data). `fullurl` is a str OR a urllib.request.Request.
    A token-billing call is ALWAYS a POST (a prompt is sent); GETs to a provider host are metadata/reconciliation
    reads (list models/batches, read usage) that never bill — so capturing only POSTs keeps them out with no false
    'unmetered' noise and needs no cooperation from those callers. Mechanical extraction — no meaning decided."""
    if hasattr(fullurl, "get_full_url"):                 # a urllib.request.Request
        url = fullurl.get_full_url()
        try:
            method = (fullurl.get_method() or "").upper()
        except Exception:
            method = "POST" if (getattr(fullurl, "data", None) is not None or data is not None) else "GET"
    else:
        url = fullurl or ""
        method = "POST" if data is not None else "GET"
    return url, (method == "POST")
