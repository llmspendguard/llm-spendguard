"""z.ai GLM Coding Plan lane — run GLM prompts on the flat-fee coding plan, not the metered z.ai API.

z.ai's GLM Coding Plan exposes an ANTHROPIC-COMPATIBLE endpoint that a coding-plan key draws against on the
flat monthly fee — the same shape as Claude Max (subscription_exec) and Codex (codex_exec). So the same lane
pattern applies: adapters.call routes a `zai/glm-*` prompt here at $0 BILLED (kind='subscription'), plan VALUE
tracked separately, and ANY failure cools the lane and falls back to the metered z.ai API — degrade, never break.

RAW HTTP ON PURPOSE — the same reason the other lanes shell out to a CLI. The spend gate patches the anthropic
and openai SDK clients, so calling the SDK in-process would make the gate record this plan call as a METERED
realtime charge (measured: glm-5.3 booked UNPRICED) ON TOP OF the $0 subscription row adapters writes — a phantom
double-record of a call that cost nothing. A stdlib urllib POST is invisible to the SDK patch, so the plan call
is recorded once, as $0 subscription, and never mistaken for metered spend. (This is exactly why the CLI lanes
are subprocesses: a subscription path must not travel the gated SDK.)

DISTINCT FROM THE METERED `zai` PROVIDER. PROVIDERS['zai'] is the per-token API (paas/v4 + ZAI_API_KEY). This
lane is the coding PLAN: a different endpoint (api/anthropic) drawing on the flat plan. Same account key works.

Setup (docs.z.ai/devpack/tool/claude): keys.env ZAI_CODING_API_KEY, else the account's ZAI_API_KEY is used.
"""
import errno
import contextvars
import functools
import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from .subscription_cli_results import processed_input_tokens, vendor_input_token_basis

from ...store.configuration.config import lane_default_timeout_s

# 429 BACKOFF (the plan's concurrency can change with vendor load).
# A burst 429 is transient: retry the SAME request with exponential backoff + jitter and it clears, instead of a
# hard lane miss spilling every over-cap call to the metered API. Operational tunables (like the timeouts), named
# here — never a magic literal at the call site.
ZAI_SUPPORTS_ADAPTER_MANAGED_RETRY = True
ZAI_DURABLE_RESPONSE_CHUNK_DEFAULT_BYTES = 65536
_ZAI_MAX_REFUSAL_RETRIES = 9
_ZAI_BACKOFF_BASE_S = 0.6
_ZAI_BACKOFF_JITTER_S = 0.4

# The coding-plan Anthropic-compatible endpoint (docs.z.ai/devpack/tool/claude). A named default with
# provenance, overridable via config for a future region/endpoint change — never a literal scattered through
# the call path. `_ANTHROPIC_VERSION` is the REST contract's required header (mirrors vendor_call._ANTHROPIC_VERSION).
DEFAULT_BASE_URL = "https://api.z.ai/api/anthropic"
_ANTHROPIC_VERSION = "2023-06-01"
KEY_ENV = "ZAI_CODING_API_KEY"          # the coding-PLAN token; falls back to the account's ZAI_API_KEY
TIMEOUT_S = lane_default_timeout_s("zai-coding")   # a default for callers that state no timeout, never a cap
_USAGE_TTL_S = 300
_usage_cache = {"at": 0.0, "val": None}


class _ZaiAttemptSocketOwner:
    """Arbitrate completion against expiry and own the socket throughout an attempt."""

    def __init__(self):
        self.lock = threading.Lock()
        self.expired = False
        self.completed = False
        self.sock = None
        self.result = None
        self.error = None

    def register_zai_socket(self, sock):
        with self.lock:
            if self.expired:
                sock.close()
                raise TimeoutError("zai caller deadline expired")
            self.sock = sock

    def connect_socket(self, address, timeout, source_address):
        last_error = None
        for family, kind, protocol, _, target in socket.getaddrinfo(*address, type=socket.SOCK_STREAM):
            sock = socket.socket(family, kind, protocol)
            try:
                self.register_zai_socket(sock)
                # The owner enforces the entire attempt, including handshake and body reads.
                # A per-operation timeout can win just before that deadline and misclassify it.
                sock.settimeout(None)
                if source_address:
                    sock.bind(source_address)
                sock.connect(target)
                return sock
            except OSError as error:
                sock.close()
                last_error = error
        if last_error is not None:
            raise last_error
        raise OSError("name lookup returned no addresses")

    def wrap_tls(self, connection):
        with self.lock:
            if self.expired:
                raise TimeoutError("zai caller deadline expired")
            host = connection._tunnel_host or connection.host
            connection.sock = connection._context.wrap_socket(
                connection.sock, server_hostname=host, do_handshake_on_connect=False)
            self.sock = connection.sock
        connection.sock.do_handshake()

    def expire(self):
        with self.lock:
            if self.completed:
                return False
            self.expired = True
            if self.sock is not None:
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.sock.close()
            return True


class _ZaiHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, owner, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = owner.connect_socket


class _ZaiHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, owner, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = owner.connect_socket
        self._zai_owner = owner

    def connect_zai_tls(self):
        http.client.HTTPConnection.connect(self)
        self._zai_owner.wrap_tls(self)

    connect = connect_zai_tls


class _ZaiHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, owner):
        super().__init__()
        self._zai_owner = owner

    def open_zai_http(self, request):
        return self.do_open(functools.partial(_ZaiHTTPConnection, owner=self._zai_owner), request)

    http_open = open_zai_http


class _ZaiHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, owner, context):
        super().__init__(context=context)
        self._zai_owner = owner

    def open_zai_https(self, request):
        # Hostname checking travels in the SSL context. The handler's private check-hostname attribute and the
        # connection's check_hostname argument exist only on Python 3.11; reading or passing either ends every
        # call on 3.12 and later before a byte is sent.
        return self.do_open(functools.partial(_ZaiHTTPSConnection, owner=self._zai_owner), request,
                            context=self._context)

    https_open = open_zai_https


def _open_zai_url(request, owner, context, timeout):
    opener = urllib.request.build_opener(_ZaiHTTPHandler(owner), _ZaiHTTPSHandler(owner, context))
    return opener.open(request, timeout=timeout)


def _bounded_zai_http_attempt(operation, deadline):
    """Bound an HTTP attempt; uninterruptible DNS may outlive it as a daemon, but cannot send afterward."""
    from spendguard.manage.admission import LaneRetryableRefusal

    owner = _ZaiAttemptSocketOwner()

    def execute_zai_http_attempt():
        try:
            result = operation(owner)
            error = None
        except BaseException as caught:
            result, error = None, caught
        with owner.lock:
            if not owner.expired:
                owner.result, owner.error, owner.completed = result, error, True

    context = contextvars.copy_context()
    worker = threading.Thread(target=context.run, args=(execute_zai_http_attempt,), daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if owner.expire():
        refusal = LaneRetryableRefusal("zai caller deadline expired")
        refusal.reason, refusal.lane, refusal.retry_after = "miss:deadline_expired", "zai-coding", 0.0
        raise refusal
    if owner.error is not None:
        raise owner.error
    return owner.result


def usage():
    """Provider quota buckets from the vendor's plan monitor, or unknown."""
    return usage_report()["buckets"]


def usage_report():
    """Read-only quota monitor using the existing coding-plan credential."""
    from ... import config
    from ... import subscription_headroom_surfaces as surfaces
    settings = surfaces.subscription_surface_settings(
        "zai_coding", "SPENDGUARD_ZAI_USAGE_URL", config._cfg_get)
    return surfaces.cached_subscription_surface_report(_usage_cache, _USAGE_TTL_S, lambda:
        surfaces.read_subscription_surface_report(
            settings, _key(), TIMEOUT_S, surfaces.parse_zai_subscription_surface,
            config.ssl_context()))
# Only used when neither the caller nor the price table knows the model's output ceiling. The plan is flat-fee,
# so a generous cap costs nothing and only avoids truncation; a real measured/published max always wins over it.
_FALLBACK_MAX_TOKENS = 16384


def _base_url():
    from ... import config
    try:
        return str(config._cfg_get("zai_coding", "base_url", DEFAULT_BASE_URL) or DEFAULT_BASE_URL)
    except Exception:
        return DEFAULT_BASE_URL


def _key():
    from ... import config
    # Prefer the explicit coding-plan token. Fall back to the account's z.ai key: on an ACTIVE GLM Coding Plan
    # the same account key draws on the plan when it hits the coding endpoint. This is safe for accounting — a
    # key with NO plan gets an auth/quota error from api/anthropic (metered billing lives on the separate
    # paas/v4 endpoint), so adapters cools the lane and falls back to the metered API; a metered charge can
    # never be silently booked as $0. Set ZAI_CODING_API_KEY explicitly to override.
    return config.api_key(KEY_ENV) or config.api_key("ZAI_API_KEY")


def available() -> bool:
    """The lane can run iff a plan-capable key is resolvable. Mirrors the CLI lanes' probe, but the resource
    here is a key + endpoint, not a host binary."""
    return bool(_key())


def _output_budget(mdl):
    """max_tokens for a glm call — the ONE home (adapters.output_budget; docs/CANONICAL_CONCERNS.json): the model
    CEILING (real published max, or the 32K floor), so this lane cannot DRIFT from _call_guarded on the send budget. A
    lane cannot retry-heal, so starting at the ceiling is exactly right — max_output is billed on ACTUAL tokens, so the
    max is free and only too-little truncates. (This also raised the lane above its old sub-floor _FALLBACK of 16384,
    which could itself truncate below the 32K floor.)"""
    from . import adapters
    return int(adapters.output_budget(mdl, vendor="zai"))


def run_prompt(prompt, system=None, model=None, timeout=TIMEOUT_S, reasoning=None, max_tokens=None,
               adapter_managed_retry=False):
    """Run a coding-plan request under its lane's shared admission window."""
    from spendguard.manage import token_operations as dispatch
    from spendguard.manage.admission import LaneRetryableRefusal

    started = time.monotonic()
    # An operator who explicitly disables dispatch also disables lane window admission.
    owned = not (dispatch.holding_explicit_lane("zai-coding") or
                 dispatch.dispatch_disabled() and dispatch.dispatch_holding())
    if owned:
        if dispatch.dispatch_holding() and not dispatch.dispatch_disabled():
            refusal = LaneRetryableRefusal("zai lane cannot nest inside another dispatch admission")
            refusal.reason, refusal.lane, refusal.retry_after = "miss:lane_admission", "zai-coding", 0.0
            raise refusal
        try:
            dispatch.acquire_explicit_lane("zai-coding", timeout)
        except dispatch.DispatchTimeout as error:
            refusal = LaneRetryableRefusal("zai lane admission exceeded the caller deadline")
            refusal.reason, refusal.lane, refusal.retry_after = "miss:deadline_expired", "zai-coding", 0.0
            raise refusal from error
    try:
        return _run_admitted_zai_prompt(
            prompt, system=system, model=model, timeout=max(0.0, timeout - (time.monotonic() - started)),
            reasoning=reasoning, max_tokens=max_tokens, adapter_managed_retry=adapter_managed_retry)
    finally:
        if owned:
            dispatch.release_explicit_lane("zai-coding")


def _run_admitted_zai_prompt(prompt, system=None, model=None, timeout=TIMEOUT_S, reasoning=None, max_tokens=None,
                             adapter_managed_retry=False):
    """→ {text, in_tok, out_tok, latency, error} from ONE plan-billed GLM completion over the Anthropic-
    compatible coding endpoint, via RAW HTTP so the spend gate never meters it. `model` = the glm id the caller
    asked for (glm-5.3 etc.), passed through. Same typed contract as the CLI lanes.

    `max_tokens` (when the guarded caller supplies it) is used AS the output cap, so _call_guarded's escalation
    ladder can RAISE this lane's cap on a truncation instead of the lane being pinned to its own budget forever —
    the lane twin of the metered retry. Omitted → the lane's OWN measured budget (_output_budget), floored so a
    poisoned-low fact can never truncate it.

    `reasoning` engages GLM's extended THINKING via the endpoint's Anthropic-shape `thinking` block, sized by a
    MEASURED budget (models.thinking_budget — never a guessed fraction; no measured fact → no thinking). Fail-safe:
    if the enriched call fails, it retries ONCE WITHOUT thinking (thinking is the one optional enrichment here) —
    so a lane whose endpoint/model does not accept the param never breaks, it degrades to a plain completion. The
    text extraction keeps only text blocks, so any returned `thinking` blocks are naturally ignored."""
    from ... import execution_journal
    from spendguard.manage import token_operations as dispatch
    from . import execution_accessors
    from spendguard.manage.admission import LaneRetryableRefusal, SpendGateRefused
    from spendguard.manage.routing import FanAdmissionClock
    deadline_clock = FanAdmissionClock([0], admission_bound=timeout, execution_bound=timeout,
                                       monotonic=time.monotonic)
    t0 = deadline_clock.started
    deadline = deadline_clock.task_deadlines(0).admission_deadline
    zai_durable_dispatch_id = execution_journal.current_durable_execution_id()
    key = _key()
    if not key:
        return {"error": f"no z.ai key ({KEY_ENV} or ZAI_API_KEY) — add it to keys.env"}
    mdl = (model or "").split(":", 1)[-1] or "glm-5.3"    # newest flagship on the plan; caller may override
    if max_tokens:
        mt = int(max_tokens)                              # the caller's (escalating) guarded budget wins — lets the ladder grow this lane's cap
    else:
        try:
            mt = _output_budget(mdl)
        except Exception as e:
            from ... import gate as _g
            if _g.is_deliberate_stop(e):
                raise                                     # a deliberate stop (refusal/deadline) must PROPAGATE, not be masked
            mt = _FALLBACK_MAX_TOKENS
    body = {"model": mdl, "max_tokens": mt, "messages": [{"role": "user", "content": prompt}]}
    attempts_sent = [0]
    if system:
        body["system"] = system
    from ... import config, models as _mdl
    _tb = _mdl.thinking_budget(mdl, reasoning, mt) if reasoning else None
    if _tb:
        body["thinking"] = {"type": "enabled", "budget_tokens": _tb}

    def read_zai_delegated_http_payload(response, evidence_stream):
        if not zai_durable_dispatch_id:
            return response.read()
        zai_chunk_size = int(config._cfg_get(
            "delegate", "http_evidence_chunk_bytes", ZAI_DURABLE_RESPONSE_CHUNK_DEFAULT_BYTES))
        if zai_chunk_size <= 0:
            raise execution_journal.DurableExecutionPersistenceError("HTTP evidence chunk bytes must be positive")
        zai_response_chunks = []
        while True:
            try:
                zai_response_chunk = response.read(zai_chunk_size)
            except Exception as zai_read_error:
                # Preserve both earlier chunks and bytes consumed by an incomplete read.
                partial = zai_read_error.partial if isinstance(zai_read_error, http.client.IncompleteRead) else b""
                if partial:
                    execution_journal.append_durable_execution_evidence(
                        zai_durable_dispatch_id, **{evidence_stream: partial})
                zai_read_error.completion_bytes = b"".join(zai_response_chunks) + partial
                raise
            if not zai_response_chunk:
                return b"".join(zai_response_chunks)
            execution_journal.append_durable_execution_evidence(
                zai_durable_dispatch_id, **{evidence_stream: zai_response_chunk})
            zai_response_chunks.append(zai_response_chunk)

    def _post(b):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("zai caller deadline expired")
        req = urllib.request.Request(
            _base_url().rstrip("/") + "/v1/messages", data=json.dumps(b).encode("utf-8"),
            headers={"x-api-key": key, "anthropic-version": _ANTHROPIC_VERSION, "content-type": "application/json"})
        ssl_context = config.ssl_context()
        def send_zai_http_attempt(owner):
            try:
                with execution_accessors.admit_prepared_provider_call(
                        _open_zai_url, req, owner=owner, context=ssl_context, timeout=remaining) as resp:
                    zai_raw_response = read_zai_delegated_http_payload(resp, "stdout")
            except urllib.error.HTTPError as error:
                try:
                    error.spendguard_durable_error_body = read_zai_delegated_http_payload(error, "stderr")
                except http.client.IncompleteRead as incomplete:
                    if not hasattr(incomplete, "completion_bytes"):
                        incomplete.completion_bytes = incomplete.partial
                    raise
                finally:
                    error.close()
                raise
            except http.client.IncompleteRead as incomplete:
                if not hasattr(incomplete, "completion_bytes"):
                    incomplete.completion_bytes = incomplete.partial
                raise
            try:
                return json.loads(zai_raw_response)
            except (ValueError, UnicodeError) as invalid_response:
                invalid_response.completion_bytes = zai_raw_response
                raise
        attempts_sent[0] += 1
        return _bounded_zai_http_attempt(send_zai_http_attempt, deadline)

    def _post_ratelimited(b):
        """POST with exponential backoff + jitter on HTTP 429 (the plan's dynamic burst/concurrency cap). Retries
        the SAME request so an over-cap burst clears instead of spilling to the metered API. 429 is read from the
        STRUCTURED HTTPError.code (a status field), NEVER from error prose. Any non-429 error propagates at once
        for the caller's fail-safe (thinking-strip) to handle."""
        for attempt in range((0 if adapter_managed_retry else _ZAI_MAX_REFUSAL_RETRIES) + 1):
            try:
                retry_token = (execution_accessors.provider_retry_evidence.set(
                    execution_accessors.ProviderExecutionEvidence.RATE_LIMIT_REJECTED) if attempt else None)
                try:
                    return _post(b)
                finally:
                    if retry_token is not None:
                        execution_accessors.provider_retry_evidence.reset(retry_token)
            except urllib.error.HTTPError as he:
                try:
                    if not hasattr(he, "spendguard_durable_error_body"):
                        he.spendguard_durable_error_body = read_zai_delegated_http_payload(he, "stderr")
                except http.client.IncompleteRead as incomplete:
                    if not hasattr(incomplete, "completion_bytes"):
                        incomplete.completion_bytes = incomplete.partial
                    raise
                if he.code == 429 and not adapter_managed_retry and attempt < _ZAI_MAX_REFUSAL_RETRIES:
                    failure = _errdict(he)
                    refusal_kind = dispatch.shrink_connection_window("lane:zai-coding", failure)
                    # The terminal recorder sees this same exception; keep its capacity evidence single-counted.
                    he.spendguard_window_recorded = True
                    if refusal_kind == "allowance":
                        raise
                    if refusal_kind not in {"load_testable_rate_limit", "too_fast", "overloaded"}:
                        raise
                    if not dispatch.lane_rate_limit_rejection_is_retryable(failure):
                        raise
                    _record_direct_zai_failure(failure, record_window=False, logical_failure=False)
                    lane_key = "lane:zai-coding"
                    delay = dispatch.lane_retry_delay(failure, attempt + 1)
                    if delay >= deadline - time.monotonic():
                        refusal = LaneRetryableRefusal("zai retry exceeds caller deadline")
                        refusal.reason, refusal.lane, refusal.retry_after = "miss:rate_limited", "zai-coding", delay
                        raise refusal from he
                    suspended = dispatch.suspend_current_admission()
                    time.sleep(delay)
                    if not dispatch.reacquire_suspended_admission(suspended, deadline - time.monotonic()):
                        refusal = LaneRetryableRefusal("zai retry could not reacquire admission")
                        refusal.reason, refusal.lane, refusal.retry_after = "miss:rate_limited", "zai-coding", delay
                        raise refusal from he
                    continue
                raise

    def _errdict(exc):
        if isinstance(exc, execution_journal.DurableExecutionPersistenceError):
            raise exc
        detail = ""
        try:
            zai_saved_error = getattr(exc, "spendguard_durable_error_body", None)
            zai_raw_error = (zai_saved_error if zai_saved_error is not None else exc.read())
            detail = zai_raw_error.decode("utf-8", "surrogateescape")    # HTTPError carries the provider's 4xx body
        except execution_journal.DurableExecutionPersistenceError:
            raise
        except Exception:
            pass
        result = {"error": (f"{type(exc).__name__}: {str(exc)}" + (f" — {detail}" if detail else "")),
                  "latency": time.monotonic() - t0, "timed_out": isinstance(exc, TimeoutError),
                  "tries": attempts_sent[0]}
        if getattr(exc, "completion_bytes", None):
            result["completion_bytes"] = exc.completion_bytes
        if isinstance(exc, urllib.error.URLError) and not isinstance(exc, urllib.error.HTTPError):
            reason = exc.reason
            result["transport_error"] = isinstance(reason, TimeoutError) or (
                isinstance(reason, OSError) and reason.errno == errno.ETIMEDOUT)
        if isinstance(exc, urllib.error.HTTPError):
            result["status_code"] = exc.code
            try:
                envelope = json.loads(detail)
            except (TypeError, ValueError):
                envelope = None
            if isinstance(envelope, dict):
                error_envelope = envelope.get("error")
                if isinstance(error_envelope, dict) and error_envelope.get("code") is not None:
                    result["error_code"] = str(error_envelope["code"])
                for reset_field in ("reset_at", "reset_ts", "resets_at", "next_flush_time"):
                    if reset_field in envelope:
                        result[reset_field] = envelope[reset_field]
                    elif isinstance(error_envelope, dict) and reset_field in error_envelope:
                        result[reset_field] = error_envelope[reset_field]
                if "usage" in envelope:
                    result["usage"] = envelope["usage"]
                if any(envelope.get(key) for key in ("content", "choices", "delta", "completion", "text")):
                    result["partial_body"] = True
            elif detail:
                # An unparseable body could contain a partial completion; never assume it was a rejection.
                result["partial_body"] = True
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            if retry_after is not None:
                try:
                    result["retry_after_s"] = max(0, int(retry_after))
                except ValueError:
                    from email.utils import parsedate_to_datetime
                    try:
                        result["retry_after_s"] = max(0.0, parsedate_to_datetime(retry_after).timestamp() - time.time())
                    except (TypeError, ValueError, OverflowError):
                        pass
        return result

    def _record_direct_zai_failure(result, *, record_window=True, logical_failure=True):
        from spendguard.manage.token_operations import classify_lane_failure
        from spendguard.store.call_corpus import resolve_calls_record_call

        # Keep each physical refusal as evidence even if the logical call later succeeds.
        # Only the terminal outcome is a failed logical call.
        if record_window:
            dispatch.shrink_connection_window("lane:zai-coding", result)
        elapsed = time.monotonic() - t0
        result = {**result, "elapsed_s": elapsed, "budget_s": timeout}
        evidence = {"result": result, "elapsed_s": elapsed, "budget_s": timeout,
                    "prompt_chars": len(prompt or "") + len(system or "")}
        try:
            resolve_calls_record_call(
                "zai", mdl, "subscription", 0.0, latency=elapsed, executor="zai-coding",
                outcome="lane_failure" if logical_failure else "refused",
                disposition="failed" if logical_failure else None,
                disposition_reason=classify_lane_failure(result),
                attempts=result.get("tries"), http_status=result.get("status_code"),
                retry_after=result.get("retry_after_s"),
                provider_error=json.dumps(evidence, ensure_ascii=True, default=str))
        except Exception as error:
            raise execution_journal.DurableExecutionPersistenceError(
                "could not record direct zai failure") from error

    try:
        d = _post_ratelimited(body)
    except SpendGateRefused:
        raise
    except Exception as e:
        if isinstance(e, execution_journal.DurableExecutionPersistenceError):
            raise
        # FAIL-SAFE: the enriched request failed. thinking is the one OPTIONAL enrichment, so retry ONCE without it
        # (no error-prose classification — an anthropic-shape 4xx names the reason only in free text, and reading
        # prose to DECIDE is a meaning-judgement we don't make on a hot lane path). If the plain retry also fails,
        # the failure was not the thinking param → return it. Nothing to relax (no thinking) → return the error.
        result = _errdict(e)
        work_returned = (result.get("usage") is not None or result.get("partial_body")
                         or result.get("completion_bytes") or result.get("text"))
        if (adapter_managed_retry or "thinking" not in body or isinstance(e, TimeoutError)
                or work_returned or isinstance(e, urllib.error.HTTPError) and e.code == 429):
            if not adapter_managed_retry:
                _record_direct_zai_failure(result, record_window=not getattr(e, "spendguard_window_recorded", False))
            return result
        _record_direct_zai_failure(result)
        try:
            d = _post_ratelimited({k: v for k, v in body.items() if k != "thinking"})
        except SpendGateRefused:
            raise
        except Exception as e2:
            result = _errdict(e2)
            _record_direct_zai_failure(result)
            return result
    if not adapter_managed_retry:
        dispatch.grow_connection_window("lane:zai-coding")
    text = "".join(b.get("text", "") for b in (d.get("content") or []) if b.get("type") == "text")
    u = d.get("usage") or {}
    observed_input_tokens = processed_input_tokens(u)
    observed_output_tokens = u.get("output_tokens")
    return {"text": text, "in_tok": observed_input_tokens,
            "out_tok": int(observed_output_tokens) if observed_output_tokens is not None else None,
            "in_tok_basis": vendor_input_token_basis(observed_input_tokens),
            "finish_reason": d.get("stop_reason"), "output_limit_sent": body["max_tokens"],
            "latency": time.monotonic() - t0, "error": None, "tries": attempts_sent[0]}
