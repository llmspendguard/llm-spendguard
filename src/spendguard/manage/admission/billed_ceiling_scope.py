"""Atomic, context-local reservations for an explicit billed-dollar ceiling."""

import contextlib
import contextvars
import decimal
import os
import threading

from .spend_refusal_error import SpendGateRefused


class BilledCeilingRefused(SpendGateRefused):
    """A request's worst-case billed cost exceeds its scoped remaining ceiling."""


class UnboundedBilledRequestRefused(SpendGateRefused):
    """A metered request has no provable billed-dollar bound."""

    def __init__(self, reason, detail):
        self.reason = reason
        super().__init__(f"{reason}: {detail}")


_billed_ceiling_context = contextvars.ContextVar("billed_ceiling_scopes", default=())
_billed_ceiling_lock = threading.RLock()


def scoped_sdk_retry_count(timeout_s):
    """Keep SDK retries disabled within a ceiling and honor the existing knob outside it."""
    if current_billed_ceiling_active():
        return 0
    retry_override = os.getenv("SPENDGUARD_SDK_MAX_RETRIES")
    if retry_override is not None:
        try:
            retry_count = int(retry_override)
        except ValueError:
            raise ValueError("SPENDGUARD_SDK_MAX_RETRIES must be a non-negative integer") from None
        if retry_count < 0:
            raise ValueError("SPENDGUARD_SDK_MAX_RETRIES must be a non-negative integer")
        return retry_count
    return 0 if timeout_s else None


def _billed_decimal(value):
    amount = decimal.Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError("billed dollars must be finite and nonnegative")
    return amount


class BilledCeilingState:
    """One ceiling and its in-memory reservations, safe to share across workers."""

    def __init__(self, ceiling_usd):
        self._ceiling = _billed_decimal(ceiling_usd)
        self._settled = decimal.Decimal(0)
        self._outstanding = decimal.Decimal(0)
        self._admitted = 0
        self._refused = 0
        self._requests = []

    def billed_ceiling_snapshot(self):
        """Return a consistent snapshot of billed-dollar state and request records."""
        with _billed_ceiling_lock:
            return {
                "ceiling": float(self._ceiling),
                "settled": float(self._settled),
                "outstanding": float(self._outstanding),
                "admitted": self._admitted,
                "refused": self._refused,
                "requests": [dict(record) for record in self._requests],
            }


@contextlib.contextmanager
def billed_request_ceiling(ceiling_usd):
    """Refuse until all metered transports can be contained by the scope."""
    _billed_decimal(ceiling_usd)
    refuse_unbounded_billed_request("transport_containment_unavailable",
                                   "raw transports and subprocesses can escape SDK admission")
    yield


@contextlib.contextmanager
def _unverified_billed_request_ceiling(ceiling_usd):
    """Exercise reservation internals without claiming process-wide containment."""
    scope = BilledCeilingState(ceiling_usd)
    token = _billed_ceiling_context.set((*_billed_ceiling_context.get(), scope))
    try:
        yield scope
    finally:
        _billed_ceiling_context.reset(token)


def current_billed_ceiling_active():
    """Whether the current execution context has at least one billed ceiling."""
    return bool(_billed_ceiling_context.get())


def copy_billed_ceiling_context():
    """Capture the current context for one worker invocation via ``context.run``."""
    return contextvars.copy_context()


def reserve_billed_request(intent, model, reserved_usd):
    """Atomically reserve a request in every active scope, or refuse before send."""
    scopes = _billed_ceiling_context.get()
    if not scopes:
        return None
    amount = _billed_decimal(reserved_usd)
    with _billed_ceiling_lock:
        denied = [scope for scope in scopes
                  if scope._settled + scope._outstanding + amount > scope._ceiling]
        if denied:
            for scope in scopes:
                scope._refused += 1
            raise BilledCeilingRefused("request exceeds the scoped billed-dollar ceiling")
        entries = []
        for scope in scopes:
            record = {"intent": intent, "model": model, "reserved": float(amount),
                      "settled": None, "outcome": "outstanding"}
            scope._outstanding += amount
            scope._admitted += 1
            scope._requests.append(record)
            entries.append((scope, record))
        return [amount, entries, False]


def settle_billed_request(token, actual_usd=None, *, outcome):
    """Settle actual usage, or retain the whole reservation when charge is unknown."""
    if token is None:
        return
    with _billed_ceiling_lock:
        if token[2]:
            raise RuntimeError("billed request reservation was already settled")
        amount, entries, _ = token
        actual = amount if actual_usd is None else _billed_decimal(actual_usd)
        if actual > amount:
            for _, record in entries:
                record["outcome"] = "usage_exceeded_reservation"
            raise RuntimeError("reported billed cost exceeded its reservation; ceiling guarantee was violated")
        for scope, record in entries:
            scope._outstanding -= amount
            scope._settled += actual
            record["settled"] = float(actual)
            record["outcome"] = outcome
        token[2] = True


def refuse_unbounded_billed_request(reason, detail):
    """Count a request that cannot safely be bounded and refuse it before send."""
    with _billed_ceiling_lock:
        for scope in _billed_ceiling_context.get():
            scope._refused += 1
    raise UnboundedBilledRequestRefused(reason, detail)
