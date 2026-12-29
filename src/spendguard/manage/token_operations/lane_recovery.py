"""Fail-closed evidence for the subscription-to-metered transition.

Scheduling, free substitute selection and the spend door remain owned by their existing modules.
This module carries per-call evidence and parses mechanical transport envelopes.

There are two distinct observations in a provider response. The structured status and
error code identify why the request was refused; the recorded usage tells whether the
provider began work. Only a refusal without reported work is safe to resend. The
provider's prose is retained for display but cannot determine either fact.

The refusal kinds have different recovery paths. A concurrency refusal can teach the
shared dispatch window about capacity. A rate refusal can request a delay without
teaching capacity. An overload can delay a call without changing the concurrency
window. An exhausted allowance parks the lane until its provider-declared reset;
unknown reset means no repeat submission. A permission refusal is not transient.

The proof counts actual submissions, including refusals. A refusal followed by a
successful retry is one successful logical call with several tries. A transient call
gets a larger retry allowance than an ordinary ambiguous failure; both remain inside
the caller's deadline. The retry delay comes from a structured provider field or
grows with successive attempts. A reset wait already spent is never added twice.

This distinction matters when the provider rejects quickly: counting each rejection
as a failed logical call makes the route abandon a working subscription. Resending a
used-up allowance before its reset repeats an answer that cannot change. Lowering a
concurrency window for a quota or overload refusal delays unrelated eligible work.

All of these observations are transport facts, not classifications of natural
language. A connector that loses the provider's code must report an unknown reason
instead of inferring one from the human-readable error string.
"""
import spendguard.manage.admission.spend_refusal_error as _admission_refusal_errors
import os
import time
import math
import random
import sys
from dataclasses import dataclass, field

from ... import config
import spendguard.manage.admission.admission_accessors as gate


QUEUE_HOLD_DEADLINE_DEFAULT_S = 15.0
LANE_PROMPT_NOT_CONSUMED_WHOLE = "prompt_not_consumed_whole"
LANE_PROMPT_OVER_CARRYING_LIMIT = "prompt_over_carrying_limit"
LANE_PROMPT_SIZE_REASONS = frozenset({LANE_PROMPT_NOT_CONSUMED_WHOLE, LANE_PROMPT_OVER_CARRYING_LIMIT})
# How far below spendguard's token estimate a real count can fall. Measured 2026-12-24 against the o200k estimate:
# five other tokenizers over 389 source and document files gave at least 0.93 of it, and a 250k-word multilingual
# tokenizer over 44 texts in about 40 languages gave at least 0.77. 0.25 is that largest shortfall (0.23) rounded up.
PROMPT_CONSUMPTION_TOLERANCE_DEFAULT = 0.25
LANE_PAYLOAD_TOO_LARGE_STATUS = 413
LANE_MODEL_UNSERVED_CODES = frozenset({"model_not_found", "model_not_served"})
from .dispatch import (LANE_RATE_LIMIT_STATUS, LANE_TRANSIENT_STATUS_MIN,
                       LANE_TRANSIENT_STATUS_MAX, provider_refusal_kind)
LANE_RETRY_ATTEMPTS_DEFAULT = 10


def _kimi_acp_provider_error(error):
    """Preserve the declared refusal fields in an ACP JSON-RPC error envelope."""
    if not isinstance(error, dict):
        return {"text": None, "error": str(error)}
    data = error.get("data")
    details = data if isinstance(data, dict) else {}
    result = {"text": None, "error": str(error.get("message") or error)}
    code = details.get("code", error.get("code"))
    if code is not None:
        result["error_code"] = code
    for field_name in ("status_code", "reset_at", "reset_ts", "resets_at", "retry_after_s"):
        value = details.get(field_name, error.get(field_name))
        if value is not None:
            result[field_name] = value
    return result


class LaneRecoveryViolation(_admission_refusal_errors.SpendGateRefused):
    """A paid transition lacked evidence that the free recovery ladder was exhausted."""


def recovery_setting(key, default):
    value = os.getenv("SPENDGUARD_LANE_" + key.upper(), config._cfg_get("lane_recovery", key, default))
    try:
        value = type(default)(value)
    except (ValueError, TypeError) as error:
        raise LaneRecoveryViolation(f"invalid lane_recovery.{key}: {value}") from error
    if value < 0 or (isinstance(value, float) and not math.isfinite(value)):
        raise LaneRecoveryViolation(f"invalid lane_recovery.{key}: {value}")
    return value


def prompt_consumption_tolerance():
    """How far below spendguard's own count a vendor's reported input may fall and still prove the whole prompt."""
    tolerance = recovery_setting("prompt_consumption_tolerance", PROMPT_CONSUMPTION_TOLERANCE_DEFAULT)
    if tolerance >= 1:
        raise LaneRecoveryViolation(f"invalid lane_recovery.prompt_consumption_tolerance: {tolerance}")
    return tolerance


def classify_lane_failure(result):
    """Classify only typed or structured provider evidence; prose remains unknown."""
    if result.get("reason") in LANE_PROMPT_SIZE_REASONS:   # set from byte counts and the vendor's reported usage
        return result["reason"]
    status = result.get("status_code")
    if result.get("deadline_expired") or result.get("timeout_expired") or result.get("timed_out"):
        return "deadline_expired"
    if result.get("auth_confirmed"):
        return "auth"
    if provider_refusal_kind(result) == "allowance":
        return "allowance_exhausted"
    if provider_refusal_kind(result) == "not_allowed":
        return "not_allowed"
    if provider_refusal_kind(result) in {"load_testable_rate_limit", "too_fast"}:
        return "rate_limited"
    if str(status) == str(LANE_PAYLOAD_TOO_LARGE_STATUS):
        return "payload_too_large"
    if result.get("error_code") in LANE_MODEL_UNSERVED_CODES:
        return "model_not_served"
    if result.get("transport_error") or (str(status).isdigit() and
            LANE_TRANSIENT_STATUS_MIN <= int(status) <= LANE_TRANSIENT_STATUS_MAX):
        return "transient"
    return "unknown"


def lane_rate_limit_rejection_is_retryable(result):
    """A structured 429 is retryable only without evidence of provider work."""
    if str(result.get("status_code")) != str(LANE_RATE_LIMIT_STATUS):
        return False
    if (result.get("usage") is not None or result.get("in_tok") is not None
            or result.get("out_tok") is not None or result.get("partial_body")
            or result.get("text") or result.get("completion_bytes")):
        return False
    # A structured rate refusal with no reported work is safe to retry.
    return True


def lane_retry_delay(result, attempt, congestion=1.0):
    """Provider delay or configured exponential backoff with full positive jitter."""
    retry_after = result.get("retry_after_s")
    if isinstance(retry_after, (int, float)) and math.isfinite(retry_after) and retry_after >= 0:
        return float(retry_after)
    try:
        base = (recovery_setting("backoff_s", 1.2) * congestion
                * recovery_setting("backoff_multiplier", 2.0) ** max(0, attempt - 1))
    except OverflowError:
        return math.inf
    if not math.isfinite(base) or base > sys.float_info.max / 2:
        return math.inf
    return base + random.uniform(0.0, base)


def lane_failure_shape(result):
    """Map detailed structured failures onto recovery's existing proof vocabulary."""
    if not result.get("error") and (result.get("text") or "").strip():
        return "ok"
    if classify_lane_failure(result) in {"rate_limited", "transient"}:
        return "transient"
    return "ambiguous"


@dataclass
class LaneRecoveryProof:
    lane: str
    classification: str = "ambiguous"
    attempts: int = 0
    retry_limit: int = 0
    shed_checked: bool = False
    queue_checked: bool = False
    gate_authorized: bool = False
    uncarriable_confirmed: bool = False
    events: list = field(default_factory=list)

    def recovery_event(self, rung, **facts):
        event = {"kind": "lane_recovery", "lane": self.lane, "rung": rung, **facts}
        self.events.append(event)
        gate.resolve__log(event)

    def assert_free_exhausted(self):
        if self.uncarriable_confirmed:
            return
        if self.retry_limit < 1 or self.attempts < self.retry_limit or not self.shed_checked or not self.queue_checked:
            self.recovery_event("bug", decision="refused", proof=repr(self))
            raise LaneRecoveryViolation("lane→metered without retry/shed/queue proof: " + repr(self))

    def confirm_uncarriable_lane_refusal(self, result):
        """An exact route limit makes retry, shedding and queueing incapable of carrying this prompt."""
        count = result.get("prompt_chars") if result.get("carrying_limit_unit") == "characters" else result.get("prompt_bytes")
        limit = (result.get("carrying_limit_chars") if result.get("carrying_limit_unit") == "characters"
                 else result.get("carrying_limit_bytes"))
        if (result.get("reason") != LANE_PROMPT_OVER_CARRYING_LIMIT or not isinstance(count, int)
                or not isinstance(limit, int) or limit <= 0 or count <= limit):
            raise LaneRecoveryViolation("uncarriable proof lacks a declared exceeded limit")
        self.uncarriable_confirmed = True
        self.classification = "uncarriable"
        self.recovery_event("uncarriable", prompt_size=count, carrying_limit=limit,
                            unit=result.get("carrying_limit_unit"))

    def authorize_metered_recovery(self, provider, model, prompt, system, max_tokens):
        self.assert_free_exhausted()
        gate.resolve_require()
        # Explicit normal door decision, outside SDK fail-open wrappers. SDK still gates the actual send.
        try:
            gate.resolve__rt_precheck(provider, model, max(1, len((system or "") + prompt)), max_tokens)
        except Exception as error:
            self.recovery_event("metered_refused", decision="refused", error=str(error))
            raise
        self.gate_authorized = True
        self.recovery_event("metered_authorized", decision="allowed")

    def assert_metered_recovery(self):
        self.assert_free_exhausted()
        if not self.gate_authorized:
            self.recovery_event("bug", decision="ungated metered")
            raise LaneRecoveryViolation("metered recovery lacks gate authorization")


def _await_provider_allowance_reset(result, proof, deadline, wait_for_retry):
    """Wait only for a declared reset that still fits the caller's deadline."""
    from .dispatch import provider_allowance_reset_at
    reset_at = provider_allowance_reset_at(result)
    if reset_at is None:
        proof.retry_limit = proof.attempts
        return None
    delay = max(0.0, reset_at - time.time())
    if deadline is not None and time.monotonic() + delay >= deadline:
        proof.retry_limit = proof.attempts
        return None
    proof.recovery_event("allowance_reset_wait", backoff_s=delay)
    if wait_for_retry is None:
        time.sleep(delay)
    elif wait_for_retry(delay, deadline) is False:
        proof.retry_limit = proof.attempts
        return None
    return {**result, "retry_after_s": 0.0}


def _lane_retry_delay_for_result(result, attempt, waited_for_reset, safe_rejection):
    """Honor the provider's pace without adding a second pause after a reset wait."""
    if waited_for_reset:
        return 0.0
    if safe_rejection:
        return result.get("_rate_limit_delay_s", lane_retry_delay(result, attempt))
    delay = (recovery_setting("backoff_s", 1.2) *
             recovery_setting("backoff_multiplier", 2.0) ** (attempt - 1))
    retry_after = result.get("retry_after_s")
    return max(delay, retry_after) if isinstance(retry_after, (int, float)) else delay


def _wait_or_decline_lane_retry(result, delay, deadline, safe_rejection, retry_rejection, wait_for_retry):
    """Complete a retry wait, or return false when its caller can use a successor."""
    if (not (safe_rejection and retry_rejection is not None)
            and deadline is not None and time.monotonic() + delay >= deadline):
        return False
    if safe_rejection and retry_rejection is not None:
        return retry_rejection(result, delay, deadline) is not False
    if wait_for_retry is None:
        time.sleep(delay)
        return True
    return wait_for_retry(delay, deadline) is not False


def retry_free_lane(invoke, proof, deadline=None, retry_rejection=None, invoke_rejected_retry=None,
                    wait_for_retry=None):
    """Confirm a miss with bounded retries; never kill an invocation in flight.

    A structured transient refusal may use the full transient retry allowance.
    The ordinary allowance remains configured for ambiguous completed attempts.
    Every attempt is recorded before a successful response exits the loop.
    """
    ordinary_attempts = max(1, recovery_setting("attempts", 2))
    proof.retry_limit = ordinary_attempts
    result = {}
    for attempt in range(max(ordinary_attempts, LANE_RETRY_ATTEMPTS_DEFAULT)):
        if attempt >= proof.retry_limit:
            break
        retry_result = None
        waited_for_reset = False
        if attempt:
            if provider_refusal_kind(result) == "allowance":
                reset_result = _await_provider_allowance_reset(result, proof, deadline, wait_for_retry)
                if reset_result is None:
                    break
                result = reset_result
                waited_for_reset = True
            safe_rejection = lane_rate_limit_rejection_is_retryable(result)
            delay = _lane_retry_delay_for_result(result, attempt, waited_for_reset, safe_rejection)
            wait_started = time.monotonic()
            if not _wait_or_decline_lane_retry(result, delay, deadline, safe_rejection,
                                               retry_rejection, wait_for_retry):
                proof.retry_limit = proof.attempts
                break
            proof.recovery_event("retry", backoff_s=delay)
            if safe_rejection and retry_rejection is not None:
                proof.recovery_event("rate_limit_wait", reason=classify_lane_failure(result),
                                     requested_s=delay, waited_s=time.monotonic() - wait_started,
                                     admission="suspended_then_reacquired")
                retry_result = result
        result = invoke_rejected_retry(retry_result) if retry_result is not None and invoke_rejected_retry else invoke()
        proof.attempts += 1
        proof.classification = lane_failure_shape(result)
        if proof.classification == "transient":
            proof.retry_limit = max(ordinary_attempts, LANE_RETRY_ATTEMPTS_DEFAULT)
        proof.recovery_event("classified", classification=proof.classification, attempt=proof.attempts)
        result["tries"] = proof.attempts
        if (proof.classification == "ok" or result.get("_admitted_no_retry")
                or result.get("reason") in ("dispatch_saturated", LANE_RECOVERY_AMBIGUOUS_ADMISSION,
                                            LANE_PROMPT_OVER_CARRYING_LIMIT)):
            break
    return result


LANE_RECOVERY_AMBIGUOUS_ADMISSION = "broker_connection_lost_after_admission"
