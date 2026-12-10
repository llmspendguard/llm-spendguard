"""Billed ceilings are governed at admission, atomically with scope open and close.

Every open scope in the request context governs, innermost first. Without an
open context scope, a sole process scope governs; multiple scopes refuse and
no scope leaves the request ungoverned. All governing scopes reserve or none do.
A request admitted before opening is not covered; one admitted while open
remains covered after close. Open the scope before starting work it must cover.
Closed snapshots retain outstanding reservations and receive later settlements.
Refusals name the refusing scope; unrelated requests facing multiple open
scopes receive ``ambiguous_active_scopes``. Actual cost above the bound is
accounted and returned, blocks subsequent admissions, and records a violation
for every governing scope with a loud warning and a durable labelled event.
An open scope raises at exit, failing the eval verdict, unless another exception
propagates; then the violation is attached to that exception's context. A late
violation cannot retroactively change the verdict because the eval has ended;
gate_status reads its durable record and the closed snapshot reports it.

Lock order: registry lock, then per-scope lock, then ledger lock. Scope state
currently uses the registry lock itself; there is no separate per-scope lock.
A context manager is single-use: re-entry raises ``billed_scope_already_entered``
and a second close raises ``billed_scope_not_open``.
"""

import contextlib
import contextvars
import decimal
import os
import sys
import threading
import uuid

from .spend_refusal_error import SpendGateRefused


class BilledCeilingRefused(SpendGateRefused):
    """A request's worst-case billed cost exceeds its scoped remaining ceiling."""


class UnboundedBilledRequestRefused(SpendGateRefused):
    """A metered request has no provable billed-dollar bound."""

    def __init__(self, reason, detail):
        self.reason = reason
        super().__init__(f"{reason}: {detail}")


class BilledBoundViolation(SpendGateRefused):
    """Actual billed usage exceeded the reservation's purported upper bound."""


_billed_ceiling_context = contextvars.ContextVar("billed_ceiling_scopes", default=())
_billed_ceiling_lock = threading.RLock()
_active_billed_scopes = set()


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

    def __init__(self, ceiling_usd, label=None):
        self.label = label or uuid.uuid4().hex
        self._closed = False
        self._outstanding_at_close = None
        self._ceiling = _billed_decimal(ceiling_usd)
        self._settled = decimal.Decimal(0)
        self._outstanding = decimal.Decimal(0)
        self._admitted = 0
        self._refused = 0
        self._requests = []

    @property
    def containment(self):
        """Describe the request paths covered and outside this scope."""
        return {
            "reserved": ("SDK-door OpenAI and Anthropic requests with bounded costs",),
            "refused": ("other SDK-door provider families and unbounded requests",
                        "intercepted metered raw HTTP requests", "Bedrock boto3 requests"),
            "cannot_see": ("arbitrary raw sockets and foreign subprocesses",
                           "lane CLIs configured by the operator to bill a metered key"),
            "unmetered": ("subscription-lane CLI subprocesses billed to a plan",),
        }

    def billed_ceiling_snapshot(self):
        """Return a consistent snapshot of billed-dollar state and request records."""
        with _billed_ceiling_lock:
            return {
                "label": self.label,
                "ceiling": float(self._ceiling),
                "closed": self._closed,
                "late_bound_violation_count": sum(record.get("late_violation", False) for record in self._requests),
                "settled": float(self._settled),
                "outstanding": float(self._outstanding),
                "outstanding_at_close": self._outstanding_at_close,
                "admitted": self._admitted,
                "refused": self._refused,
                "bound_violation_count": sum(record["outcome"] == "usage_exceeded_reservation"
                                             for record in self._requests),
                "bound_violations": [dict(record) for record in self._requests
                                     if record["outcome"] == "usage_exceeded_reservation"],
                "requests": [dict(record) for record in self._requests],
            }


@contextlib.contextmanager
def _billed_ceiling_context_manager(ceiling_usd, *, label=None):
    """Limit visible metered requests; inspect ``containment`` for covered paths.

    Subscription-lane CLI subprocesses billed to a plan reserve nothing. A lane
    CLI configured to bill a metered key, arbitrary raw sockets, and foreign
    subprocesses are outside what spendguard can see. The gate must already be
    installed before entering the scope.
    Unrelated concurrent requests in this process without scope context are
    conservatively counted against the sole open scope; multiple open scopes
    cause such requests to be refused.
    """
    scope = BilledCeilingState(ceiling_usd, label=label)
    if "arm_billed_ceiling_transports" not in _billed_admission_accessors._admission_resolvers:
        raise UnboundedBilledRequestRefused("gate_unarmed", "the spendguard gate must be installed before entering")
    _billed_admission_accessors.resolve_arm_billed_ceiling_transports()
    token = _billed_ceiling_context.set((*_billed_ceiling_context.get(), scope))
    with _billed_ceiling_lock:
        _active_billed_scopes.add(scope)
    try:
        yield scope
    finally:
        with _billed_ceiling_lock:
            _active_billed_scopes.remove(scope)
            scope._closed = True
            scope._outstanding_at_close = float(scope._outstanding)
            scope._close_snapshot = scope.billed_ceiling_snapshot()
        try:
            _billed_ceiling_context.reset(token)
        except ValueError:
            # A context token can only be reset in its originating context.
            # Registry membership makes any remaining reference harmless.
            pass
        snapshot = scope._close_snapshot
        if snapshot["bound_violation_count"]:
            violation = BilledBoundViolation("reported billed cost exceeded its reservation; ceiling guarantee was violated")
            violation.snapshot = snapshot
            error = sys.exception()
            if error is None:
                raise violation
            violation.__context__ = error.__context__
            error.__context__ = violation



class _SingleUseBilledCeiling:
    """Reject repeated entry or close with a stable lifecycle reason."""

    def __init__(self, manager):
        self._manager = manager
        self._lifecycle = "new"

    def __enter__(self):
        with _billed_ceiling_lock:
            if self._lifecycle != "new":
                raise RuntimeError("billed_scope_already_entered")
            self._lifecycle = "open"
        try:
            return self._manager.__enter__()
        except BaseException:
            self._lifecycle = "closed"
            raise

    def __exit__(self, *args):
        with _billed_ceiling_lock:
            if self._lifecycle != "open":
                raise RuntimeError("billed_scope_not_open")
            self._lifecycle = "closed"
        return self._manager.__exit__(*args)


def billed_request_ceiling(ceiling_usd, *, label=None):
    """Create a single-use billed ceiling context manager."""
    return _SingleUseBilledCeiling(_billed_ceiling_context_manager(ceiling_usd, label=label))


def current_billed_ceiling_active():
    """Whether this context or the process has an active billed ceiling."""
    with _billed_ceiling_lock:
        return bool(_active_billed_scopes)


def _effective_billed_scopes():
    scopes = _billed_ceiling_context.get()
    active_context = tuple(scope for scope in reversed(scopes) if scope in _active_billed_scopes)
    if active_context:
        return active_context
    if len(_active_billed_scopes) > 1:
        raise UnboundedBilledRequestRefused("ambiguous_active_scopes", "request has no scope context")
    return tuple(_active_billed_scopes)


def refuse_unreserved_scoped_transport(reason, detail):
    """Reject an intercepted transport that cannot reserve its request."""
    with _billed_ceiling_lock:
        if current_billed_ceiling_active():
            refuse_unbounded_billed_request(reason, detail)


from . import admission_accessors as _billed_admission_accessors

_billed_admission_accessors.set_refuse_unreserved_scoped_transport_resolver(refuse_unreserved_scoped_transport)


def copy_billed_ceiling_context():
    """Capture the current context for one worker invocation via ``context.run``."""
    return contextvars.copy_context()


def _refuse_billed_scope_reservation(scopes, error):
    for scope in scopes:
        scope._refused += 1
    raise error


def _check_billed_scope_reservation(scopes, amount):
    for scope in scopes:
        if any(record["outcome"] == "usage_exceeded_reservation" for record in scope._requests):
            _refuse_billed_scope_reservation(
                scopes, UnboundedBilledRequestRefused("bound_violation", f"scope {scope.label} exceeded its bound"))
        if scope._settled + scope._outstanding + amount > scope._ceiling:
            _refuse_billed_scope_reservation(
                scopes, BilledCeilingRefused(f"scope {scope.label} exceeds its billed-dollar ceiling"))


def reserve_billed_request(intent, model, reserved_usd):
    """Atomically reserve a request in the governing scope, or refuse before send."""
    amount = _billed_decimal(reserved_usd)
    with _billed_ceiling_lock:
        scopes = _effective_billed_scopes()
        if not scopes:
            return None
        _check_billed_scope_reservation(scopes, amount)
        entries = []
        for scope in scopes:
            record = {"intent": intent, "model": model, "reserved": float(amount),
                      "settled": None, "outcome": "outstanding"}
            scope._outstanding += amount
            scope._admitted += 1
            scope._requests.append(record)
            entries.append((scope, record))
        return [amount, entries, False]


def _settle_billed_scope_entry(scope, record, amount, actual, outcome):
    scope._outstanding -= amount
    scope._settled += actual
    record["settled"] = float(actual)
    record["outcome"] = "usage_exceeded_reservation" if actual > amount else outcome
    if actual > amount:
        record["late_violation"] = scope._closed


def settle_billed_request(token, actual_usd=None, *, outcome):
    """Settle actual usage, or retain the whole reservation when charge is unknown."""
    if token is None:
        return
    with _billed_ceiling_lock:
        if token[2]:
            raise RuntimeError("billed request reservation was already settled")
        amount, entries, _ = token
        if actual_usd is None:
            for _, record in entries:
                record["outcome"] = outcome
            token[2] = True
            return
        actual = _billed_decimal(actual_usd)
        for scope, record in entries:
            _settle_billed_scope_entry(scope, record, amount, actual, outcome)
        token[2] = True
        if actual > amount:
            _record_all_billed_violations(entries)


def _record_all_billed_violations(entries):
    from spendguard.store.configuration import record_billed_scope_violation
    # Each reservation has already been settled in memory before any ledger
    # write starts. Attempt every write even if an earlier one fails, so one
    # broken ledger operation cannot hide evidence for the remaining scopes.
    failures = []
    for scope, record in entries:
        try:
            record_billed_scope_violation(scope.label, record, late=scope._closed)
        except Exception as error:
            failures.append(error)
    if failures:
        raise RuntimeError(f"billed violation ledger recording failed: {failures!r}") from failures[0]


def refuse_unbounded_billed_request(reason, detail):
    """Count a request that cannot safely be bounded and refuse it before send."""
    with _billed_ceiling_lock:
        scopes = _effective_billed_scopes()
        for scope in scopes:
            scope._refused += 1
        if scopes:
            detail = f"scope {scopes[0].label}: {detail}"
        raise UnboundedBilledRequestRefused(reason, detail)


from .admission_accessors import (  # noqa: E402
    _scoped_transport_wrapper as _scoped_transport_wrapper,
    install_scoped_transport,
)

def wrap_scoped_bedrock_dispatch(original, is_invocation, refuse):
    """Refuse intercepted Bedrock model invocations before dispatch."""
    import functools

    @functools.wraps(original)
    def scoped_bedrock_dispatch(self, operation_name, api_params):
        if is_invocation(self, operation_name):
            refuse("bedrock_unreserved", "captured Bedrock invocation cannot be reserved")
        return original(self, operation_name, api_params)

    scoped_bedrock_dispatch._billed_ceiling_contained = True
    return scoped_bedrock_dispatch


def install_scoped_bedrock_containment(operations, is_invocation, refuse):
    """Intercept Bedrock dispatch without enabling capture."""
    import botocore.client as bc
    original = bc.BaseClient._make_api_call
    if not (getattr(original, "_spend_gated", False)
            or getattr(original, "_billed_ceiling_contained", False)):
        predicate = lambda client, operation: is_invocation(client, operation, operations)
        bc.BaseClient._make_api_call = wrap_scoped_bedrock_dispatch(original, predicate, refuse)
    return True


_billed_admission_accessors.set_install_scoped_transport_resolver(install_scoped_transport)
_billed_admission_accessors.set_install_scoped_bedrock_containment_resolver(install_scoped_bedrock_containment)


_EVAL_SYS = ("You are a strict, honest evaluator. You are given a STATED BAR (the quality criterion a task's output "
             "must meet) and a SAMPLE of that task's actual outputs from a small test run. Decide whether the SAMPLE "
             "AS A WHOLE meets the bar. Be specific and unforgiving: a sample that only partly meets the bar, or that "
             "matches the shape but not the intent, FAILS. Do not invent leniency the bar does not state.")


_EVAL_SCHEMA = {"type": "object", "additionalProperties": False,
                "properties": {"pass": {"type": "boolean"},
                               "score": {"type": "number"},            # 0..1 — how well the sample meets the bar
                               "rationale": {"type": "string"}},
                "required": ["pass", "score", "rationale"], "nonempty": ["rationale"]}


def _gate_setting(name, default, cast, *, raise_on_error=False):
    import os
    from spendguard.store.configuration import reclaim_config_value
    v = os.getenv("SPENDGUARD_" + name.upper())
    if v is None:
        try:
            v = reclaim_config_value("gate", name, None)
        except Exception:
            if raise_on_error:
                raise
            v = None
    try:
        return cast(v) if v is not None else default
    except (TypeError, ValueError):
        if raise_on_error:
            raise
        return default


def gate_eval_model(model=None):
    """Resolve the judge once using the gate's configured precedence."""
    from spendguard.store.configuration import advisor_judge_model
    return model or _gate_setting("eval_model", None, str) or advisor_judge_model()


def _eval_prompt_fits(judge, prompt, schema):
    import json
    from spendguard.generate.execution import resolve_output_budget, resolve_safe_input_chars
    reply = resolve_output_budget(judge)
    limit = resolve_safe_input_chars(judge, reply_tokens=reply, prompt_tokens=0)
    if limit is None:
        raise ValueError("unknown_judge_input_limit")
    # Include system and schema in the same character budget as the prompt.
    return len(_EVAL_SYS + json.dumps(schema) + prompt) <= limit

def _canonical_eval_request_model(judge):
    """Mirror adapter model normalization while preserving lane spellings."""
    from spendguard.store.reference_data import canonical_model_id, model_record

    canonical = canonical_model_id(judge)
    bare = judge.split(":", 1)[-1]
    spellings = (model_record(judge) or {}).get("lane_spellings") or {}
    if canonical != judge and not any(bare in values for values in spellings.values()):
        return (judge.split(":", 1)[0] + ":" + canonical) if ":" in judge else canonical
    return judge
