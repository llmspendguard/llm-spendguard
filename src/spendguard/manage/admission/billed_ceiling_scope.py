"""Billed ceilings are governed at admission, atomically with scope open and close.

S1. Every open scope in the request context governs, innermost first. Without an
open context scope, a sole process scope governs; multiple scopes refuse and
no scope leaves the request ungoverned.
S2. All governing scopes reserve or none do.
S3. A request admitted before opening is not covered; one admitted while open
remains covered after close. Open the scope before starting work it must cover.
S4. Closed snapshots retain outstanding reservations and receive later settlements.
S5. Refusals name the refusing scope; unrelated requests facing multiple open
scopes receive ``ambiguous_active_scopes``.
S6. Actual cost above the bound is
accounted and returned, blocks subsequent admissions, and records a violation
for every governing scope with a loud warning and a durable labelled event.
Delivery failures are retained in the scope and existing dead-letter spool, and
reported on stderr. Replay moves spooled violations into the event table, using
the canonical record digest for idempotence without deleting older records.
S7. An open scope raises at exit, failing the eval verdict, unless another exception
propagates; then the violation is attached to that exception's context. A late
violation cannot retroactively change the verdict because the eval has ended;
gate_status reads its durable record once written or replayed, and the closed snapshot reports it. If both
the event and spool writes fail, late evidence survives only in memory and stderr.

S8. Lock order: registry lock, then per-scope lock. Scope state
currently uses the registry lock itself; there is no separate per-scope lock.
A context manager is single-use: re-entry raises ``billed_scope_already_entered``
and a second close raises ``billed_scope_not_open``.
S9. Only in-memory changes occur under registry and scope locks. Violation records
carry a per-scope sequence assigned under the lock; delivery occurs after release
and may arrive out of order across threads. Readers present them by sequence;
process identity distinguishes records produced by a forked child.
A0. An audit record contains only audit primitives.
Caller-supplied labels, intents, models and outcomes are rendered before taking
the registry lock. This prevents arbitrary rendering code from blocking scope
coordination, while preserving a stable snapshot for later delivery and replay.
A1. Violation delivery returns normally for any record content.
A2. Evidence survives in the event table or spool, or in the in-memory snapshot
and stderr if both stores fail.
A3. Violation readers and replay tolerate arbitrary stored content, counting
unreadable rows and retaining bad spool records while continuing replay.
The MCP HTTP service schedules replay at startup and during service actions.
Thread death or a BaseException before delivery can lose the pending write; the
in-memory snapshot is the last resort while the scope remains reachable.
"""

import contextlib
import copy
import contextvars
import decimal
import os
import sys
import threading
import uuid
import weakref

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
_reachable_billed_scopes = weakref.WeakValueDictionary()
# The acceptance caller copies its context into the transport worker, so the
# one-send rule survives that thread boundary without changing other callers.
_acceptance_single_send_context = contextvars.ContextVar("acceptance_single_send", default=False)


@contextlib.contextmanager
def acceptance_single_send_scope():
    """Disable SDK transport retries for one release acceptance request.

    This scope overrides a general operator retry setting for the accepted
    request only. It restores the previous context on both success and error.
    """
    token = _acceptance_single_send_context.set(True)
    try:
        yield
    finally:
        _acceptance_single_send_context.reset(token)


def acceptance_single_send_active():
    """Whether this request must stop after its first provider send."""
    return _acceptance_single_send_context.get()


def scoped_sdk_retry_count(timeout_s):
    """Keep SDK retries disabled within a ceiling and honor the existing knob outside it."""
    # An operator's general retry override cannot make an accepted row bill twice.
    if acceptance_single_send_active() or current_billed_ceiling_active():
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
        self.scope_id = uuid.uuid4().hex
        from spendguard.store.configuration import coerce_billed_audit_primitive
        label_value, label_rendering = coerce_billed_audit_primitive(label if label is not None else uuid.uuid4().hex)
        self.label = label_value if type(label_value) is str else coerce_billed_audit_primitive(str(label_value))[0]
        self._label_rendering = label_rendering
        self._closed = False
        self._outstanding_at_close = None
        self._ceiling = _billed_decimal(ceiling_usd)
        self._settled = decimal.Decimal(0)
        self._outstanding = decimal.Decimal(0)
        self._admitted = 0
        self._refused = 0
        self._requests = []
        self._violation_sequence = 0
        self._violation_event_write_failures = []
        with _billed_ceiling_lock:
            _reachable_billed_scopes[self.scope_id] = self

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
            violations = sorted((record for record in self._requests
                                 if record["outcome"] == "usage_exceeded_reservation"),
                                key=lambda record: record["sequence"])
            return copy.deepcopy({
                "label": self.label,
                "scope_id": self.scope_id,
                "ceiling": float(self._ceiling),
                "closed": self._closed,
                "late_bound_violation_count": sum(record.get("late_violation", False) for record in self._requests),
                "settled": float(self._settled),
                "outstanding": float(self._outstanding),
                "outstanding_at_close": self._outstanding_at_close,
                "admitted": self._admitted,
                "refused": self._refused,
                "violation_event_write_failures": {"count": len(self._violation_event_write_failures),
                    "records": sorted(self._violation_event_write_failures,
                                      key=lambda item: item["violation"].get("sequence", 0)
                                      if isinstance(item["violation"].get("sequence"), int) else 0)},
                "bound_violation_count": len(violations),
                "bound_violations": violations,
                "requests": list(self._requests),
            })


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

    def __call__(self, *args, **kwargs):
        raise TypeError("billed_request_ceiling is a context manager only; it cannot be used as a decorator")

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
    """Create a single-use billed ceiling context manager only."""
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
    from spendguard.store.configuration import billed_audit_rendering_fallbacks, coerce_billed_audit_primitive
    audit_intent, intent_rendering = coerce_billed_audit_primitive(intent)
    audit_model, model_rendering = coerce_billed_audit_primitive(model)
    audit_reserved, _ = coerce_billed_audit_primitive(float(amount))
    with _billed_ceiling_lock:
        scopes = _effective_billed_scopes()
        if not scopes:
            return None
        _check_billed_scope_reservation(scopes, amount)
        entries = []
        for scope in scopes:
            record = {"intent": audit_intent, "model": audit_model, "reserved": audit_reserved,
                      "rendering_fallbacks": billed_audit_rendering_fallbacks(
                          (("label", scope._label_rendering), ("intent", intent_rendering),
                           ("model", model_rendering))),
                      "settled": None, "outcome": "outstanding"}
            scope._outstanding += amount
            scope._admitted += 1
            scope._requests.append(record)
            entries.append((scope, record))
        return [amount, entries, False]


def _settle_billed_scope_entry(scope, record, amount, actual, outcome, audit_settled):
    scope._outstanding -= amount
    scope._settled += actual
    record["settled"] = audit_settled
    record["outcome"] = "usage_exceeded_reservation" if actual > amount else outcome
    if actual > amount:
        scope._violation_sequence += 1
        record["sequence"] = scope._violation_sequence
        record["scope_id"] = scope.scope_id
        record["late_violation"] = scope._closed
        record["process_id"] = os.getpid()


def _coerce_billed_settlement(actual_usd, outcome):
    from spendguard.store.configuration import coerce_billed_audit_primitive
    audit_outcome, _ = coerce_billed_audit_primitive(outcome)
    actual = _billed_decimal(actual_usd) if actual_usd is not None else None
    audit_settled = coerce_billed_audit_primitive(float(actual))[0] if actual is not None else None
    return actual, audit_settled, audit_outcome


def settle_billed_request(token, actual_usd=None, *, outcome):
    """Settle actual usage, or retain the whole reservation when charge is unknown.

    Capture complete violation records atomically with settlement. Deliver them
    only after releasing the registry lock so a slow sink cannot block admissions.
    A reservation may settle only once, including when the actual is unknown.
    """
    if token is None:
        return
    actual, audit_settled, audit_outcome = _coerce_billed_settlement(actual_usd, outcome)
    with _billed_ceiling_lock:
        if token[2]:
            raise RuntimeError("billed request reservation was already settled")
        amount, entries, _ = token
        if actual_usd is None:
            for _, record in entries:
                record["outcome"] = audit_outcome
            token[2] = True
            return
        for scope, record in entries:
            _settle_billed_scope_entry(scope, record, amount, actual, audit_outcome, audit_settled)
        token[2] = True
        pending, pending_error = _capture_billed_delivery(entries) if actual > amount else ([], [])
    _deliver_billed_records_safely(pending, pending_error)


def _deliver_billed_records_safely(pending, pending_error):
    for error in pending_error:
        _report_billed_delivery_error(error)
    try:
        _record_all_billed_violations(pending)
    except Exception as error:
        _report_billed_delivery_error(error)


def _pending_billed_violations(scope, record):
    return scope, dict(record), record["late_violation"]


def _capture_billed_delivery(entries):
    pending, errors = [], []
    for scope, record in entries:
        try:
            pending.append(_pending_billed_violations(scope, record))
        except Exception as error:
            errors.append(error)
            pending.append((scope, dict(record), record["late_violation"]))
    return pending, errors


def _record_all_billed_violations(entries):
    for scope, record, late in entries:
        try:
            from spendguard.store.configuration import record_billed_scope_violation
            record_billed_scope_violation(scope.label, record, late=late)
        except Exception as error:
            try:
                _retain_billed_delivery_failure(scope, record, late, error)
            except Exception as retention_error:
                _report_billed_delivery_error(retention_error)


def _report_billed_delivery_error(error):
    try:
        print(f"[spend_gate] violation delivery failed: {error!r}", file=sys.stderr)
    except Exception:
        pass


def _retain_billed_delivery_failure(scope, record, late, error):
    from spendguard.store.configuration import coerce_billed_audit_primitive
    error_text, _ = coerce_billed_audit_primitive(error)
    failure = {"error": error_text, "violation": record, "scope_label": scope.label, "late": late}
    with _billed_ceiling_lock:
        scope._violation_event_write_failures.append(failure)
    _billed_admission_accessors.resolve_spool_billed_delivery_failure_via_budget(failure)


def reachable_billed_scope_failures(scope_id):
    """Return delivery failures while the identified scope remains reachable."""
    with _billed_ceiling_lock:
        scope = _reachable_billed_scopes.get(scope_id)
        return scope.billed_ceiling_snapshot()["violation_event_write_failures"] if scope else None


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


def gate_eval_model(model=None, *, read_only=False):
    """Resolve the judge once using the gate's configured precedence."""
    from spendguard.store.configuration import advisor_judge_model
    return (model or _gate_setting("eval_model", None, str) or
            (advisor_judge_model(read_only=True) if read_only else advisor_judge_model()))


def _eval_prompt_fits(judge, prompt, schema):
    import json
    from spendguard.generate.execution import judge_lane_prompt_fits, resolve_output_budget, resolve_safe_input_chars
    reply = resolve_output_budget(judge)
    limit = resolve_safe_input_chars(judge, reply_tokens=reply, prompt_tokens=0)
    if limit is None:
        raise ValueError("no catalog chat context_window available for a prompt-fitting estimate")
    # Include system and schema in the same character budget as the prompt.
    judge_system = _EVAL_SYS + json.dumps(schema)
    whole_prompt = judge_system + "\n\n" + prompt
    return len(whole_prompt) <= limit and judge_lane_prompt_fits(judge, whole_prompt)

def _canonical_eval_request_model(judge):
    """Mirror adapter model normalization while preserving lane spellings."""
    from spendguard.store.reference_data import canonical_model_id, model_record

    canonical = canonical_model_id(judge)
    bare = judge.split(":", 1)[-1]
    spellings = (model_record(judge) or {}).get("lane_spellings") or {}
    if canonical != judge and not any(bare in values for values in spellings.values()):
        return (judge.split(":", 1)[0] + ":" + canonical) if ":" in judge else canonical
    return judge
