"""Fail-closed evidence for the subscription-to-metered transition.

Scheduling, free substitute selection and the spend door remain owned by their existing modules.
This module only carries per-call evidence and parses mechanical transport envelopes.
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
LANE_RATE_LIMIT_STATUS = 429
LANE_PAYLOAD_TOO_LARGE_STATUS = 413
LANE_TRANSIENT_STATUS_MIN = 500
LANE_TRANSIENT_STATUS_MAX = 599
LANE_MODEL_UNSERVED_CODES = frozenset({"model_not_found", "model_not_served"})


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
    if str(status) == str(LANE_RATE_LIMIT_STATUS) or result.get("retry_after_s") is not None:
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
    # Z.ai documents 1302 as a rate-limit rejection (docs.z.ai/api-reference/api-code);
    # all 175 observed 1302s on 2026-12-21 had no usage and returned in 0.24–0.94 s.
    # The metered adapter already re-admits 429s. Quota impact is undocumented.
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


def retry_free_lane(invoke, proof, deadline=None, retry_rejection=None, invoke_rejected_retry=None,
                    wait_for_retry=None):
    """Confirm a miss with a bounded configured retry; never kill an invocation in flight."""
    proof.retry_limit = max(1, recovery_setting("attempts", 2))
    result = {}
    for attempt in range(proof.retry_limit):
        retry_result = None
        if attempt:
            safe_rejection = lane_rate_limit_rejection_is_retryable(result)
            delay = (result["_rate_limit_delay_s"] if "_rate_limit_delay_s" in result else lane_retry_delay(result, attempt)) if safe_rejection else (
                recovery_setting("backoff_s", 1.2) * recovery_setting("backoff_multiplier", 2.0) ** (attempt - 1))
            retry_after = result.get("retry_after_s")
            if not safe_rejection and isinstance(retry_after, (int, float)):
                delay = max(delay, retry_after)
            if safe_rejection and retry_rejection is not None:
                proof.recovery_event("retry", backoff_s=delay)
                retry_rejection(result, delay, deadline)
                retry_result = result
            else:
                if deadline is not None and time.monotonic() + delay >= deadline:
                    proof.retry_limit = proof.attempts
                    break
                proof.recovery_event("retry", backoff_s=delay)
                if wait_for_retry is None:
                    time.sleep(delay)
                else:
                    wait_for_retry(delay, deadline)
        result = invoke_rejected_retry(retry_result) if retry_result is not None and invoke_rejected_retry else invoke()
        proof.attempts += 1
        proof.classification = lane_failure_shape(result)
        proof.recovery_event("classified", classification=proof.classification, attempt=proof.attempts)
        if (proof.classification == "ok" or result.get("_admitted_no_retry")
                or result.get("reason") in ("dispatch_saturated", LANE_RECOVERY_AMBIGUOUS_ADMISSION,
                                            LANE_PROMPT_OVER_CARRYING_LIMIT)):
            break
    return result


LANE_RECOVERY_AMBIGUOUS_ADMISSION = "broker_connection_lost_after_admission"
