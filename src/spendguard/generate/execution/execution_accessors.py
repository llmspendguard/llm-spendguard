"""Provider-independent inbound seam for execution-domain symbols."""
import os
import contextvars
import threading
from enum import Enum
from http import HTTPStatus

import time

bulk_fan_admission_context = contextvars.ContextVar("bulk_fan_admission_context", default=None)
bulk_paid_send_wrapper_context = contextvars.ContextVar("bulk_paid_send_wrapper_context", default=None)
bulk_paid_plan_release_context = contextvars.ContextVar("bulk_paid_plan_release_context", default=None)
bulk_budget_task_index_context = contextvars.ContextVar("bulk_budget_task_index_context", default=None)
# True while spendguard itself sized the timeout it passes on, because its caller stated none.
measured_deadline_context = contextvars.ContextVar("measured_deadline_context", default=False)
# The whole-call deadline state of the current adapter call; it follows the call onto its worker threads.
applied_deadline_context = contextvars.ContextVar("applied_deadline_context", default=None)
REPLY_AFTER_CALLER_DEADLINE = "reply_after_caller_deadline"

_GEMINI_REASONING_TIERS = ("low", "medium", "high", "xhigh")
GEMINI_DEFAULT_REASONING_TIER = "medium"


def _split_gemini_reasoning(model_id):
    """Parse the Gemini plan tool's declared effort suffix from a model spelling."""
    for tier in _GEMINI_REASONING_TIERS:
        suffix = "-" + tier
        if model_id.endswith(suffix) and len(model_id) > len(suffix):
            return model_id[:-len(suffix)], tier
    return model_id, None


def listed_gemini_tier(model_id, requested_tier, listing):
    """Keep a Gemini family and choose its requested or nearest lower listed tier."""
    base, existing = _split_gemini_reasoning(model_id)
    wanted = requested_tier if requested_tier in _GEMINI_REASONING_TIERS else existing
    if wanted not in _GEMINI_REASONING_TIERS:
        wanted = GEMINI_DEFAULT_REASONING_TIER
    available = {tier: f"{base}-{tier}" for tier in _GEMINI_REASONING_TIERS
                 if f"{base}-{tier}" in listing}
    if wanted in available:
        return available[wanted], wanted
    for tier in reversed(_GEMINI_REASONING_TIERS[:_GEMINI_REASONING_TIERS.index(wanted)]):
        if tier in available:
            return available[tier], tier
    return None, None


def resolve_unlisted_gemini_tier(base, requested_tier, composed, served, successor_id):
    """Correct an effort spelling without changing families, or report the catalog hint."""
    selected, selected_tier = listed_gemini_tier(base, requested_tier, served)
    if selected:
        import warnings
        warnings.warn(f"[spendguard] Gemini lane tier {composed!r} is unserved; using {selected!r} "
                      f"at {selected_tier} instead.", UserWarning, stacklevel=2)
        return selected
    from spendguard.manage.admission import LaneUnavailableRefusal
    remedy = (f" Catalogued successor: {successor_id}; this request forbids model substitution."
              if successor_id else " No catalogued successor; select a served lane model.")
    raise LaneUnavailableRefusal(f"Gemini lane does not list composed model {composed!r}." + remedy)


def late_reply_disposition():
    """The ledger reason for a reply recorded after its call's deadline passed; empty while the call is in time."""
    state = applied_deadline_context.get()
    if state is None or state["deadline_at"] is None or time.monotonic() < state["deadline_at"]:
        return {}
    return {"disposition_reason": REPLY_AFTER_CALLER_DEADLINE}


# A copied context carries the same admission callback into daemon SDK workers.
# The default callback is inert for subscription calls and ungated provider probes.
metered_rate_attempt_context = contextvars.ContextVar("metered_rate_attempt_context", default=lambda: None)


class ProviderExecutionEvidence(Enum):
    """Evidence about whether a provider could have executed a request."""

    BATCH_UNPROCESSED = "batch_unprocessed"
    RATE_LIMIT_REJECTED = "rate_limit_rejected"
    UNKNOWN = "unknown"


provider_retry_evidence = contextvars.ContextVar("provider_retry_evidence", default=None)
provider_attempt_admitted = contextvars.ContextVar("provider_attempt_admitted", default=False)


def provider_definitely_not_executed(evidence: BaseException | ProviderExecutionEvidence | None) -> bool:
    """Only structured rejection or explicit unprocessed batch evidence permits a resend."""
    if evidence in (ProviderExecutionEvidence.BATCH_UNPROCESSED, ProviderExecutionEvidence.RATE_LIMIT_REJECTED):
        return True
    if not isinstance(evidence, BaseException):
        return False
    status = getattr(evidence, "status_code", None)
    if status is None:
        status = getattr(getattr(evidence, "response", None), "status_code", None)
    return (isinstance(status, int) and HTTPStatus.BAD_REQUEST <= status < HTTPStatus.INTERNAL_SERVER_ERROR
            and status != HTTPStatus.REQUEST_TIMEOUT)


def admit_prepared_provider_call(provider_request, *args, paid_provider_request=False, **kwargs):
    """Commit fan admission immediately before invoking a prepared provider request."""
    # Plan CLI and subscription HTTP requests use this same seam. Only an API call
    # explicitly declared paid by its adapter inherits the bulk paid ceiling.
    paid_wrapper = bulk_paid_send_wrapper_context.get()
    if paid_provider_request and paid_wrapper is not None:
        return paid_wrapper(provider_request, *args, **kwargs)
    return _invoke_prepared_provider_request_after_admission(provider_request, args, kwargs)


def _invoke_prepared_provider_request_after_admission(provider_request, args, kwargs):
    """Apply the existing fan admission and mark the provider attempt."""
    admission = bulk_fan_admission_context.get()
    expired = (admission is not None and len(admission) > 2
               and admission[2].execution_deadline is not None
               and time.monotonic() >= admission[2].execution_deadline)
    retry = provider_definitely_not_executed(provider_retry_evidence.get())
    if admission is not None and (expired or (not retry and not admission[1]())):
        from spendguard.manage.admission import SpendGateRefused

        refusal = SpendGateRefused("fan admission deadline expired before provider dispatch")
        refusal.reason = "dispatch_saturated"
        raise refusal
    # Crossing this line makes the request's fate unknown even if the SDK raises.
    provider_attempt_admitted.set(True)
    metered_rate_attempt_context.get()()
    return provider_request(*args, **kwargs)






def _invoke_execution_resolver(resolver, error_message, args, kwargs):
    if resolver is None:
        raise RuntimeError(error_message)
    return resolver(*args, **kwargs)


SPENDGUARD_IMPORT_NAME = "spendguard"
LANE_MIN_TIMEOUT_S = 150.0
MAX_TOKEN_CEILING = 128_000
SCHEMA_STRICT = "strict"
TOKEN_FLOOR = 32_000
UNSERVABLE_MODEL_ERROR_CODES = frozenset(("model_not_found",))

PROVIDERS = {
    "openai": {"base_url": None, "key_env": "OPENAI_API_KEY", "prefixes": ("gpt-", "o1", "o3", "chatgpt"), "kind": "openai", "batch": True},
    "anthropic": {"base_url": None, "key_env": "ANTHROPIC_API_KEY", "prefixes": ("claude-",), "kind": "anthropic"},
    "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai/", "key_env": "GEMINI_API_KEY", "prefixes": ("gemini-",), "kind": "openai", "sdk_import": "google"},
    "deepseek": {"base_url": "https://api.deepseek.com", "key_env": "DEEPSEEK_API_KEY", "prefixes": ("deepseek",), "kind": "openai"},
    "qwen": {"base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "key_env": "DASHSCOPE_API_KEY", "prefixes": ("qwen", "qwq"), "kind": "openai"},
    "zai": {"base_url": "https://api.z.ai/api/paas/v4", "key_env": "ZAI_API_KEY", "prefixes": ("glm-",), "kind": "openai", "sdk_import": "zhipuai"},
    "voyage": {"base_url": "https://api.voyageai.com/v1", "key_env": "VOYAGE_API_KEY", "prefixes": ("voyage-",), "kind": "openai", "batch": False},
    "moonshot": {"base_url": "https://api.moonshot.ai/v1", "key_env": "MOONSHOT_API_KEY", "prefixes": ("kimi", "moonshot-"), "kind": "openai"},
    "xai": {"base_url": "https://api.x.ai/v1", "key_env": "XAI_API_KEY", "prefixes": ("grok-",), "kind": "openai"},
}

CODEX_APP_SERVER_RATE_LIMITS_METHOD = "account/rateLimits/read"
CODEX_POOL_WORKER_PREFIX = "worker-"

OK = "ok"
TRUNCATED = "truncated"
EMPTY = "empty"
REFUSED = "refused"
TRANSPORT_ERROR = "transport_error"
DEADLINE_EXCEEDED = "deadline_exceeded"
GOVERNOR_UNAVAILABLE = "governor_unavailable"
SCHEMA_VIOLATION = "schema_violation"
UNFUNDED = "unfunded"
GATE_REFUSED = "gate_refused"
OVERLOADED = "overloaded"
PAYLOAD_REJECTED = "payload_rejected"
PREFLIGHT_UNMET = "preflight_unmet"
KINDS = (OK, TRUNCATED, EMPTY, REFUSED, TRANSPORT_ERROR, DEADLINE_EXCEEDED, GOVERNOR_UNAVAILABLE, SCHEMA_VIOLATION, UNFUNDED, OVERLOADED, PAYLOAD_REJECTED, PREFLIGHT_UNMET, GATE_REFUSED)
FAILURES = tuple(kind for kind in KINDS if kind != OK)
RETRYABLE = (TRANSPORT_ERROR, OVERLOADED)

def _bind_execution_accessor(resolver):
    from spendguard.platform import bind_accessor_module_function

    return bind_accessor_module_function(resolver)


_execution_result_run_id = None
_execution_result_run_id_lock = threading.RLock()


class NotOk(RuntimeError):
    """Raised when a caller reads text from an unsuccessful execution result."""


class Result:
    """Typed vendor-call outcome; text is available only for successful results."""

    __slots__ = ("kind", "_text", "vendor", "model", "stop_reason", "in_tok", "out_tok", "cost",
                 "latency", "error", "prompt_sha", "run_id", "ts", "purpose", "payload",
                 "http_status", "provider_error", "attempts", "text_head",
                 "in_tok_basis", "prompt_consumption", "substitution_notice", "setting_warnings",
                 "requested_deadline_s", "applied_deadline_s", "deadline_basis", "deadline_ceiling_s")

    def __init__(self, kind, vendor, model, text=None, stop_reason=None, in_tok=None, out_tok=None, cost=None,
                 latency=0.0, error=None, prompt_sha="", purpose="", payload=None,
                 http_status=None, provider_error=None, attempts=1, text_head=None,
                 in_tok_basis=None, prompt_consumption=None, substitution_notice=None, setting_warnings=None,
                 requested_deadline_s=None, applied_deadline_s=None, deadline_basis=None, deadline_ceiling_s=None):
        if kind not in KINDS:
            raise ValueError(f"unknown result kind {kind!r} — one of {KINDS}")
        self.kind, self._text = kind, (text if kind == OK else None)
        self.vendor, self.model, self.stop_reason = vendor, model, stop_reason
        self.in_tok, self.out_tok, self.cost, self.latency = in_tok, out_tok, cost, latency
        self.error, self.prompt_sha, self.purpose, self.payload = error, prompt_sha, purpose, payload
        self.http_status, self.provider_error, self.attempts = http_status, provider_error, int(attempts or 1)
        # Set on plan-lane calls: whether in_tok is reported or estimated, and whether the vendor consumed the
        # whole prompt (verified_whole | not_consumed_whole | not_verifiable).
        self.in_tok_basis, self.prompt_consumption = in_tok_basis, prompt_consumption
        self.substitution_notice, self.setting_warnings = substitution_notice, setting_warnings
        self.text_head = (text_head if text_head is not None else (text or ""))[:200]
        # Deadline truth the adapter reported: what the caller asked, what was applied, why, and the declared
        # ceiling when it reduced the ask — so a fan/ask caller is told the same way adapters.call tells its own.
        self.requested_deadline_s, self.applied_deadline_s = requested_deadline_s, applied_deadline_s
        self.deadline_basis, self.deadline_ceiling_s = deadline_basis, deadline_ceiling_s
        # This result timestamp is recorded for later readers.
        self.run_id, self.ts = run_id(), time.time()

    @property
    def ok(self):
        return self.kind == OK

    @property
    def elapsed_s(self):
        return round(self.latency, 3)

    @property
    def finish_reason(self):
        return self.stop_reason

    @property
    def text(self):
        if self.kind != OK:
            raise NotOk(f"{self.vendor}/{self.model}: result is {self.kind!r} "
                        f"(stop_reason={self.stop_reason!r}, error={self.error!r}) — there is no usable text. "
                        f"A {self.kind} response is a FAILURE; treating it as content is the bug this prevents.")
        return self._text

    @property
    def deadline_fields(self):
        """What the caller asked to wait, what was applied and why; the same names on every surface."""
        return {"requested_deadline_s": self.requested_deadline_s, "applied_deadline_s": self.applied_deadline_s,
                "deadline_basis": self.deadline_basis, "deadline_ceiling_s": self.deadline_ceiling_s}

    def as_row(self):
        return {"run_id": self.run_id, "ts": self.ts, "vendor": self.vendor, "model": self.model,
                "purpose": self.purpose, "kind": self.kind, "stop_reason": self.stop_reason,
                "finish_reason": self.stop_reason, "prompt_sha": self.prompt_sha,
                "in_tok": self.in_tok, "out_tok": self.out_tok, "cost": self.cost,
                "latency": round(self.latency, 3), "elapsed_s": round(self.latency, 3), "error": self.error,
                "http_status": self.http_status, "provider_error": self.provider_error,
                "attempts": self.attempts, "text_head": self.text_head,
                "in_tok_basis": self.in_tok_basis, "prompt_consumption": self.prompt_consumption,
                **{key: getattr(self, key) for key in ("substitution_notice", "setting_warnings")
                   if getattr(self, key) is not None},
                **self.deadline_fields}

    def __repr__(self):
        return f"<Result {self.kind} {self.vendor}/{self.model} out={self.out_tok} {self.latency:.1f}s>"


def run_id():
    global _execution_result_run_id
    if _execution_result_run_id is None:
        with _execution_result_run_id_lock:
            if _execution_result_run_id is None:
                # This is the wall-clock label in the run ID.
                _execution_result_run_id = "run-%d-%s" % (int(time.time()), os.urandom(3).hex())
    return _execution_result_run_id


_execution_accessor_lock = threading.Lock()

__LANES_resolver = None

def set__LANES_resolver(resolver):
    global __LANES_resolver
    with _execution_accessor_lock:
        __LANES_resolver = _bind_execution_accessor(resolver)

def resolve__LANES():
    resolver = __LANES_resolver
    if resolver is None:
        raise RuntimeError("execution_accessors._LANES resolver not wired")
    return resolver()

__compose_gemini_reasoning_resolver = None

def set__compose_gemini_reasoning_resolver(resolver):
    global __compose_gemini_reasoning_resolver
    with _execution_accessor_lock:
        __compose_gemini_reasoning_resolver = _bind_execution_accessor(resolver)

def resolve__compose_gemini_reasoning(*args, **kwargs):
    return _invoke_execution_resolver(__compose_gemini_reasoning_resolver, "execution_accessors._compose_gemini_reasoning resolver not wired", args, kwargs)

__est_call_tokens_resolver = None

def set__est_call_tokens_resolver(resolver):
    global __est_call_tokens_resolver
    with _execution_accessor_lock:
        __est_call_tokens_resolver = _bind_execution_accessor(resolver)

def resolve__est_call_tokens(*args, **kwargs):
    return _invoke_execution_resolver(__est_call_tokens_resolver, "execution_accessors._est_call_tokens resolver not wired", args, kwargs)

__exception_failure_kind_resolver = None

def set__exception_failure_kind_resolver(resolver):
    global __exception_failure_kind_resolver
    with _execution_accessor_lock:
        __exception_failure_kind_resolver = _bind_execution_accessor(resolver)

def resolve__exception_failure_kind(*args, **kwargs):
    return _invoke_execution_resolver(__exception_failure_kind_resolver, "execution_accessors._exception_failure_kind resolver not wired", args, kwargs)

__executor_resolver = None

def set__executor_resolver(resolver):
    global __executor_resolver
    with _execution_accessor_lock:
        __executor_resolver = _bind_execution_accessor(resolver)

def resolve__executor(*args, **kwargs):
    return _invoke_execution_resolver(__executor_resolver, "execution_accessors._executor resolver not wired", args, kwargs)

__image_input_tokens_resolver = None

def set__image_input_tokens_resolver(resolver):
    global __image_input_tokens_resolver
    with _execution_accessor_lock:
        __image_input_tokens_resolver = _bind_execution_accessor(resolver)

def resolve__image_input_tokens(*args, **kwargs):
    return _invoke_execution_resolver(__image_input_tokens_resolver, "execution_accessors._image_input_tokens resolver not wired", args, kwargs)

__lane_cooling_resolver = None

def set__lane_cooling_resolver(resolver):
    global __lane_cooling_resolver
    with _execution_accessor_lock:
        __lane_cooling_resolver = _bind_execution_accessor(resolver)

def resolve__lane_cooling(*args, **kwargs):
    return _invoke_execution_resolver(__lane_cooling_resolver, "execution_accessors._lane_cooling resolver not wired", args, kwargs)

__lane_for_resolver = None

def set__lane_for_resolver(resolver):
    global __lane_for_resolver
    with _execution_accessor_lock:
        __lane_for_resolver = _bind_execution_accessor(resolver)

def resolve__lane_for(*args, **kwargs):
    return _invoke_execution_resolver(__lane_for_resolver, "execution_accessors._lane_for resolver not wired", args, kwargs)

__output_budget_resolver = None

def set_output_budget_resolver(resolver):
    global __output_budget_resolver
    with _execution_accessor_lock:
        __output_budget_resolver = _bind_execution_accessor(resolver)

def resolve_output_budget(*args, **kwargs):
    return _invoke_execution_resolver(__output_budget_resolver, "execution_accessors.output_budget resolver not wired", args, kwargs)

_json_schema_request_resolver = None

def set_json_schema_request_resolver(resolver):
    global _json_schema_request_resolver
    with _execution_accessor_lock:
        _json_schema_request_resolver = _bind_execution_accessor(resolver)

def resolve_json_schema_request(*args, **kwargs):
    return _invoke_execution_resolver(_json_schema_request_resolver, "execution_accessors.json_schema_request resolver not wired", args, kwargs)

__warn_once_caller_maxtokens_resolver = None

def set__warn_once_caller_maxtokens_resolver(resolver):
    global __warn_once_caller_maxtokens_resolver
    with _execution_accessor_lock:
        __warn_once_caller_maxtokens_resolver = _bind_execution_accessor(resolver)

def resolve__warn_once_caller_maxtokens(*args, **kwargs):
    return _invoke_execution_resolver(__warn_once_caller_maxtokens_resolver, "execution_accessors._warn_once_caller_maxtokens resolver not wired", args, kwargs)

__heal_guard_resolver = None

def set__heal_guard_resolver(resolver):
    global __heal_guard_resolver
    with _execution_accessor_lock:
        __heal_guard_resolver = _bind_execution_accessor(resolver)

def resolve__heal_guard():
    resolver = __heal_guard_resolver
    if resolver is None:
        raise RuntimeError("execution_accessors._heal_guard resolver not wired")
    return resolver()

__resolve_guard_resolver = None

def set__resolve_guard_resolver(resolver):
    global __resolve_guard_resolver
    with _execution_accessor_lock:
        __resolve_guard_resolver = _bind_execution_accessor(resolver)

def resolve__resolve_guard():
    resolver = __resolve_guard_resolver
    if resolver is None:
        raise RuntimeError("execution_accessors._resolve_guard resolver not wired")
    return resolver()

__lane_model_cooling_resolver = None

def set__lane_model_cooling_resolver(resolver):
    global __lane_model_cooling_resolver
    with _execution_accessor_lock:
        __lane_model_cooling_resolver = _bind_execution_accessor(resolver)

def resolve__lane_model_cooling(*args, **kwargs):
    return _invoke_execution_resolver(__lane_model_cooling_resolver, "execution_accessors._lane_model_cooling resolver not wired", args, kwargs)

__load_image_resolver = None

def set__load_image_resolver(resolver):
    global __load_image_resolver
    with _execution_accessor_lock:
        __load_image_resolver = _bind_execution_accessor(resolver)

def resolve__load_image(*args, **kwargs):
    return _invoke_execution_resolver(__load_image_resolver, "execution_accessors._load_image resolver not wired", args, kwargs)

_call_resolver = None

def set_call_resolver(resolver):
    global _call_resolver
    with _execution_accessor_lock:
        _call_resolver = _bind_execution_accessor(resolver)

def resolve_call(*args, **kwargs):
    return _invoke_execution_resolver(_call_resolver, "execution_accessors.call resolver not wired", args, kwargs)

_deadline_for_resolver = None

def set_deadline_for_resolver(resolver):
    global _deadline_for_resolver
    with _execution_accessor_lock:
        _deadline_for_resolver = _bind_execution_accessor(resolver)

def resolve_deadline_for(*args, **kwargs):
    return _invoke_execution_resolver(_deadline_for_resolver, "execution_accessors.deadline_for resolver not wired", args, kwargs)

_llm_capability_import_names_resolver = None

def set_llm_capability_import_names_resolver(resolver):
    global _llm_capability_import_names_resolver
    with _execution_accessor_lock:
        _llm_capability_import_names_resolver = _bind_execution_accessor(resolver)

def resolve_llm_capability_import_names(*args, **kwargs):
    return _invoke_execution_resolver(_llm_capability_import_names_resolver, "execution_accessors.llm_capability_import_names resolver not wired", args, kwargs)

_metered_fallback_id_resolver = None

def set_metered_fallback_id_resolver(resolver):
    global _metered_fallback_id_resolver
    with _execution_accessor_lock:
        _metered_fallback_id_resolver = _bind_execution_accessor(resolver)

def resolve_metered_fallback_id(*args, **kwargs):
    return _invoke_execution_resolver(_metered_fallback_id_resolver, "execution_accessors.metered_fallback_id resolver not wired", args, kwargs)

_provider_for_resolver = None

def set_provider_for_resolver(resolver):
    global _provider_for_resolver
    with _execution_accessor_lock:
        _provider_for_resolver = _bind_execution_accessor(resolver)

def resolve_provider_for(*args, **kwargs):
    return _invoke_execution_resolver(_provider_for_resolver, "execution_accessors.provider_for resolver not wired", args, kwargs)

_oai_compat_client_resolver = None

def set__oai_compat_client_resolver(resolver):
    global _oai_compat_client_resolver
    with _execution_accessor_lock:
        _oai_compat_client_resolver = _bind_execution_accessor(resolver)

def resolve__oai_compat_client():
    resolver = _oai_compat_client_resolver
    if resolver is None:
        raise RuntimeError("execution_accessors._oai_compat_client resolver not wired")
    return resolver()

_schema_capability_resolver = None

def set_schema_capability_resolver(resolver):
    global _schema_capability_resolver
    with _execution_accessor_lock:
        _schema_capability_resolver = _bind_execution_accessor(resolver)

def resolve_schema_capability(*args, **kwargs):
    return _invoke_execution_resolver(_schema_capability_resolver, "execution_accessors.schema_capability resolver not wired", args, kwargs)

_strict_map_violation_resolver = None

def set_strict_map_violation_resolver(resolver):
    global _strict_map_violation_resolver
    with _execution_accessor_lock:
        _strict_map_violation_resolver = _bind_execution_accessor(resolver)

def resolve_strict_map_violation(*args, **kwargs):
    return _invoke_execution_resolver(_strict_map_violation_resolver, "execution_accessors.strict_map_violation resolver not wired", args, kwargs)

_structured_reply_resolver = None

def set_structured_reply_resolver(resolver):
    global _structured_reply_resolver
    with _execution_accessor_lock:
        _structured_reply_resolver = _bind_execution_accessor(resolver)

def resolve_structured_reply(*args, **kwargs):
    return _invoke_execution_resolver(_structured_reply_resolver, "execution_accessors.structured_reply resolver not wired", args, kwargs)

_vision_resolver = None

def set_vision_resolver(resolver):
    global _vision_resolver
    with _execution_accessor_lock:
        _vision_resolver = _bind_execution_accessor(resolver)

def resolve_vision(*args, **kwargs):
    return _invoke_execution_resolver(_vision_resolver, "execution_accessors.vision resolver not wired", args, kwargs)

_model_ids_resolver = None

def set_model_ids_resolver(resolver):
    global _model_ids_resolver
    with _execution_accessor_lock:
        _model_ids_resolver = _bind_execution_accessor(resolver)

def resolve_model_ids(*args, **kwargs):
    return _invoke_execution_resolver(_model_ids_resolver, "execution_accessors.model_ids resolver not wired", args, kwargs)

_poll_resolver = None

def set_poll_resolver(resolver):
    global _poll_resolver
    with _execution_accessor_lock:
        _poll_resolver = _bind_execution_accessor(resolver)

def resolve_poll(*args, **kwargs):
    return _invoke_execution_resolver(_poll_resolver, "execution_accessors.poll resolver not wired", args, kwargs)

_status_resolver = None

def set_status_resolver(resolver):
    global _status_resolver
    with _execution_accessor_lock:
        _status_resolver = _bind_execution_accessor(resolver)

def resolve_status(*args, **kwargs):
    return _invoke_execution_resolver(_status_resolver, "execution_accessors.status resolver not wired", args, kwargs)

_submit_offload_resolver = None

def set_submit_offload_resolver(resolver):
    global _submit_offload_resolver
    with _execution_accessor_lock:
        _submit_offload_resolver = _bind_execution_accessor(resolver)

def resolve_submit_offload(*args, **kwargs):
    return _invoke_execution_resolver(_submit_offload_resolver, "execution_accessors.submit_offload resolver not wired", args, kwargs)

__bin_resolver = None

def set__bin_resolver(resolver):
    global __bin_resolver
    with _execution_accessor_lock:
        __bin_resolver = _bind_execution_accessor(resolver)

def resolve__bin(*args, **kwargs):
    return _invoke_execution_resolver(__bin_resolver, "execution_accessors._bin resolver not wired", args, kwargs)

__codex_effort_resolver = None

def set__codex_effort_resolver(resolver):
    global __codex_effort_resolver
    with _execution_accessor_lock:
        __codex_effort_resolver = _bind_execution_accessor(resolver)

def resolve__codex_effort(*args, **kwargs):
    return _invoke_execution_resolver(__codex_effort_resolver, "execution_accessors._codex_effort resolver not wired", args, kwargs)

__daemon_enabled_resolver = None

def set__daemon_enabled_resolver(resolver):
    global __daemon_enabled_resolver
    with _execution_accessor_lock:
        __daemon_enabled_resolver = _bind_execution_accessor(resolver)

def resolve__daemon_enabled(*args, **kwargs):
    return _invoke_execution_resolver(__daemon_enabled_resolver, "execution_accessors._daemon_enabled resolver not wired", args, kwargs)

__mcp_disable_flags_resolver = None

def set__mcp_disable_flags_resolver(resolver):
    global __mcp_disable_flags_resolver
    with _execution_accessor_lock:
        __mcp_disable_flags_resolver = _bind_execution_accessor(resolver)

def resolve__mcp_disable_flags(*args, **kwargs):
    return _invoke_execution_resolver(__mcp_disable_flags_resolver, "execution_accessors._mcp_disable_flags resolver not wired", args, kwargs)

__plugin_disable_flags_resolver = None

def set__plugin_disable_flags_resolver(resolver):
    global __plugin_disable_flags_resolver
    with _execution_accessor_lock:
        __plugin_disable_flags_resolver = _bind_execution_accessor(resolver)

def resolve__plugin_disable_flags(*args, **kwargs):
    return _invoke_execution_resolver(__plugin_disable_flags_resolver, "execution_accessors._plugin_disable_flags resolver not wired", args, kwargs)

_capture_execution_codex_thread_resolver = None

def set_capture_execution_codex_thread_resolver(resolver):
    global _capture_execution_codex_thread_resolver
    with _execution_accessor_lock:
        _capture_execution_codex_thread_resolver = _bind_execution_accessor(resolver)

def resolve_capture_execution_codex_thread(*args, **kwargs):
    return _invoke_execution_resolver(_capture_execution_codex_thread_resolver, "execution_accessors.capture_execution_codex_thread resolver not wired", args, kwargs)

_codex_daemon_worker_home_resolver = None

def set_codex_daemon_worker_home_resolver(resolver):
    global _codex_daemon_worker_home_resolver
    with _execution_accessor_lock:
        _codex_daemon_worker_home_resolver = _bind_execution_accessor(resolver)

def resolve_codex_daemon_worker_home(*args, **kwargs):
    return _invoke_execution_resolver(_codex_daemon_worker_home_resolver, "execution_accessors.codex_daemon_worker_home resolver not wired", args, kwargs)

_hold_execution_codex_session_resolver = None

def set_hold_execution_codex_session_resolver(resolver):
    global _hold_execution_codex_session_resolver
    with _execution_accessor_lock:
        _hold_execution_codex_session_resolver = _bind_execution_accessor(resolver)

def resolve_hold_execution_codex_session(*args, **kwargs):
    return _invoke_execution_resolver(_hold_execution_codex_session_resolver, "execution_accessors.hold_execution_codex_session resolver not wired", args, kwargs)

_reap_execution_codex_sessions_resolver = None

def set_reap_execution_codex_sessions_resolver(resolver):
    global _reap_execution_codex_sessions_resolver
    with _execution_accessor_lock:
        _reap_execution_codex_sessions_resolver = _bind_execution_accessor(resolver)

def resolve_reap_execution_codex_sessions(*args, **kwargs):
    return _invoke_execution_resolver(_reap_execution_codex_sessions_resolver, "execution_accessors.reap_execution_codex_sessions resolver not wired", args, kwargs)

_run_cold_prompt_resolver = None

def set_run_cold_prompt_resolver(resolver):
    global _run_cold_prompt_resolver
    with _execution_accessor_lock:
        _run_cold_prompt_resolver = _bind_execution_accessor(resolver)

def resolve_run_cold_prompt(*args, **kwargs):
    return _invoke_execution_resolver(_run_cold_prompt_resolver, "execution_accessors.run_cold_prompt resolver not wired", args, kwargs)

_settle_execution_codex_session_resolver = None

def set_settle_execution_codex_session_resolver(resolver):
    global _settle_execution_codex_session_resolver
    with _execution_accessor_lock:
        _settle_execution_codex_session_resolver = _bind_execution_accessor(resolver)

def resolve_settle_execution_codex_session(*args, **kwargs):
    return _invoke_execution_resolver(_settle_execution_codex_session_resolver, "execution_accessors.settle_execution_codex_session resolver not wired", args, kwargs)

_cross_check_openrouter_resolver = None

def set_cross_check_openrouter_resolver(resolver):
    global _cross_check_openrouter_resolver
    with _execution_accessor_lock:
        _cross_check_openrouter_resolver = _bind_execution_accessor(resolver)

def resolve_cross_check_openrouter(*args, **kwargs):
    return _invoke_execution_resolver(_cross_check_openrouter_resolver, "execution_accessors.cross_check_openrouter resolver not wired", args, kwargs)

__count_tokens_resolver = None

def set__count_tokens_resolver(resolver):
    global __count_tokens_resolver
    with _execution_accessor_lock:
        __count_tokens_resolver = _bind_execution_accessor(resolver)

def resolve__count_tokens(*args, **kwargs):
    return _invoke_execution_resolver(__count_tokens_resolver, "execution_accessors._count_tokens resolver not wired", args, kwargs)

_submit_chat_tasks_resolver = None

def set_submit_chat_tasks_resolver(resolver):
    global _submit_chat_tasks_resolver
    with _execution_accessor_lock:
        _submit_chat_tasks_resolver = _bind_execution_accessor(resolver)

def resolve_submit_chat_tasks(*args, **kwargs):
    return _invoke_execution_resolver(_submit_chat_tasks_resolver, "execution_accessors.submit_chat_tasks resolver not wired", args, kwargs)

_submit_message_batch_resolver = None

def set_submit_message_batch_resolver(resolver):
    global _submit_message_batch_resolver
    with _execution_accessor_lock:
        _submit_message_batch_resolver = _bind_execution_accessor(resolver)

def resolve_submit_message_batch(*args, **kwargs):
    return _invoke_execution_resolver(_submit_message_batch_resolver, "execution_accessors.submit_message_batch resolver not wired", args, kwargs)

__classify_resolver = None

def set__classify_resolver(resolver):
    global __classify_resolver
    with _execution_accessor_lock:
        __classify_resolver = _bind_execution_accessor(resolver)

def resolve__classify(*args, **kwargs):
    return _invoke_execution_resolver(__classify_resolver, "execution_accessors._classify resolver not wired", args, kwargs)

_caps_resolver = None

def set_caps_resolver(resolver):
    global _caps_resolver
    with _execution_accessor_lock:
        _caps_resolver = _bind_execution_accessor(resolver)

def resolve_caps(*args, **kwargs):
    return _invoke_execution_resolver(_caps_resolver, "execution_accessors.caps resolver not wired", args, kwargs)

_closest_served_resolver = None

def set_closest_served_resolver(resolver):
    global _closest_served_resolver
    with _execution_accessor_lock:
        _closest_served_resolver = _bind_execution_accessor(resolver)

def resolve_closest_served(*args, **kwargs):
    return _invoke_execution_resolver(_closest_served_resolver, "execution_accessors.closest_served resolver not wired", args, kwargs)

_consensus_resolver = None

def set_consensus_resolver(resolver):
    global _consensus_resolver
    with _execution_accessor_lock:
        _consensus_resolver = _bind_execution_accessor(resolver)

def resolve_consensus(*args, **kwargs):
    return _invoke_execution_resolver(_consensus_resolver, "execution_accessors.consensus resolver not wired", args, kwargs)

_fan_out_resolver = None

def set_fan_out_resolver(resolver):
    global _fan_out_resolver
    with _execution_accessor_lock:
        _fan_out_resolver = _bind_execution_accessor(resolver)

def resolve_fan_out(*args, **kwargs):
    return _invoke_execution_resolver(_fan_out_resolver, "execution_accessors.fan_out resolver not wired", args, kwargs)

_first_ok_resolver = None

def set_first_ok_resolver(resolver):
    global _first_ok_resolver
    with _execution_accessor_lock:
        _first_ok_resolver = _bind_execution_accessor(resolver)

def resolve_first_ok(*args, **kwargs):
    return _invoke_execution_resolver(_first_ok_resolver, "execution_accessors.first_ok resolver not wired", args, kwargs)

_list_models_resolver = None

def set_list_models_resolver(resolver):
    global _list_models_resolver
    with _execution_accessor_lock:
        _list_models_resolver = _bind_execution_accessor(resolver)

def resolve_list_models(*args, **kwargs):
    return _invoke_execution_resolver(_list_models_resolver, "execution_accessors.list_models resolver not wired", args, kwargs)

_served_check_resolver = None

def set_served_check_resolver(resolver):
    global _served_check_resolver
    with _execution_accessor_lock:
        _served_check_resolver = _bind_execution_accessor(resolver)

def resolve_served_check(*args, **kwargs):
    return _invoke_execution_resolver(_served_check_resolver, "execution_accessors.served_check resolver not wired", args, kwargs)

_request_successor_resolver = None


def set_request_successor_resolver(resolver):
    global _request_successor_resolver
    with _execution_accessor_lock:
        _request_successor_resolver = _bind_execution_accessor(resolver)


def resolve_request_model_successor(*args, **kwargs):
    return _invoke_execution_resolver(_request_successor_resolver, "execution_accessors.request_successor resolver not wired", args, kwargs)

_lane_metering_refusal_resolver = None


def set_lane_metering_refusal_resolver(resolver):
    global _lane_metering_refusal_resolver
    with _execution_accessor_lock:
        _lane_metering_refusal_resolver = _bind_execution_accessor(resolver)


def resolve_lane_metering_refusal(*args, **kwargs):
    return _invoke_execution_resolver(_lane_metering_refusal_resolver, "execution_accessors.lane_metering_refusal resolver not wired", args, kwargs)

_expire_judge_lane_marks_resolver = None

def set_expire_judge_lane_marks_resolver(resolver):
    global _expire_judge_lane_marks_resolver
    with _execution_accessor_lock:
        _expire_judge_lane_marks_resolver = _bind_execution_accessor(resolver)

def resolve_expire_judge_lane_marks(*args, **kwargs):
    return _invoke_execution_resolver(_expire_judge_lane_marks_resolver,
                                      "execution_accessors.expire_judge_lane_marks resolver not wired", args, kwargs)


_safe_input_chars_resolver = None


def set_safe_input_chars_resolver(resolver):
    global _safe_input_chars_resolver
    with _execution_accessor_lock:
        _safe_input_chars_resolver = _bind_execution_accessor(resolver)


def resolve_safe_input_chars(*args, **kwargs):
    return _invoke_execution_resolver(_safe_input_chars_resolver, "execution_accessors.safe_input_chars resolver not wired", args, kwargs)


def _preflight_gate_options(create, config):
    """Keep the probe cap unchanged while retaining ordinary gate admission."""
    mode = os.environ.get("SPENDGUARD_AUTOTUNE")
    if mode is None:
        try:
            mode = str(config._cfg_get("gate", "autotune", "suggest"))
        except Exception:
            mode = "suggest"
    if getattr(create, "_spend_gated", False) and not config.disabled() and mode.strip().lower() in ("suggest", "apply"):
        return {"autotune": False}
    return {}


def _preflight_capped_body(body, keys, preflight_output_token_cap, default_key):
    """Copy the request and bound its output for liveness."""
    probe = dict(body)
    for key in keys:
        if key in probe:
            probe[key] = min(int(probe[key] or preflight_output_token_cap), preflight_output_token_cap)
    if not any(key in probe for key in keys):
        probe[default_key] = preflight_output_token_cap
    return probe


def _provider_reported_unknown_model(error, requested_model):
    """Recognize the providers' structured unknown-model response."""
    payload = getattr(error, "body", None)
    detail = payload.get("error", payload) if isinstance(payload, dict) else {}
    if not isinstance(detail, dict):
        return False
    return (detail.get("code") == "model_not_found" or
            (detail.get("type") == "not_found_error" and detail.get("message") == f"model: {requested_model}"))


def _preflight_unknown_model_hint(error, provider, requested_model):
    """Suggest an alternate only when the provider identifies an unknown model."""
    if (getattr(error, "response", None) is None or getattr(error, "status_code", None) != 404
            or not _provider_reported_unknown_model(error, requested_model)):
        return ""
    same, _ = resolve_closest_served(provider, requested_model)
    return f"  (did you mean {same!r} — the currently-served same model?)" if same and same != requested_model else ""


_parse_model_request_specs_resolver = None


def set_parse_model_request_specs_resolver(resolver):
    """Wire the execution owner's fixed-format vendor/model panel parser."""
    global _parse_model_request_specs_resolver
    with _execution_accessor_lock:
        _parse_model_request_specs_resolver = _bind_execution_accessor(resolver)


def resolve_parse_model_request_specs(*args, **kwargs):
    """Parse request identities through the same execution seam used for dispatch.

    Interface callers need no catalogue or transport-owner import to decode a
    panel. This only parses the declared spelling; successor decisions remain
    with the existing request resolver and run before request construction.
    """
    return _invoke_execution_resolver(_parse_model_request_specs_resolver,
        "execution_accessors.parse_model_request_specs resolver not wired", args, kwargs)
