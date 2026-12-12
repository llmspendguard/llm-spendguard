"""Offline checks for evaluation sample and refusal audit binding."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-eval-sample-audit-binding-")
import contextlib
import io
import os
import subprocess
import sys
from unittest import mock

assert os.environ.get("SPENDGUARD_HOME")
from spendguard.manage.admission import bulkgate, sample_judging  # noqa: E402

BAR = "Each output is correct."
MODEL = "offline-judge"
SAMPLE = [{"output": "tested"}]
FAILURES = []
LATE_DELIVERY_CEILING = 4
LATE_DELIVERY_BOUND = 1
LATE_DELIVERY_ACTUAL = 2


def audit_check(label, callback):
    try:
        callback()
    except Exception as exc:
        FAILURES.append(label)
        print(f"FAIL {label}: {exc!r}")
    else:
        print(f"PASS {label}")


def verify_explicit_binding_refusal():
    sig = "external-binding"
    bulkgate.record_tested(sig, 1)
    identity = bulkgate._gate_test_identity(sig)
    bulkgate.record_tested(sig, 1)
    try:
        bulkgate.record_eval(sig, BAR, True, test_identity=identity)
    except ValueError:
        pass
    else:
        raise AssertionError("stale identity accepted")
    assert not bulkgate.gate_status(sig)["eval_ok"]


def verify_test_sample_binding():
    sig = "sample-binding"
    bulkgate.test_job(sig, lambda n: SAMPLE, n=1, verify_fn=lambda out: True)
    with mock.patch.object(sample_judging, "_run_whole_sample_eval", side_effect=AssertionError("judge called")):
        result = bulkgate.eval_job(sig, BAR, [{"output": "different"}], model=MODEL)
    assert result["failure"] == "eval_sample_mismatch"


def verify_unbound_sample_audit():
    sig = "unbound-sample"
    bulkgate.record_tested(sig, 1)
    def judge(*args, **kwargs):
        args[-3](sig, BAR, True, method="whole", calls=1)
        return {"pass": True}
    with mock.patch.object(sample_judging, "_run_whole_sample_eval", side_effect=judge), \
         mock.patch.object(bulkgate._execution_accessors, "resolve_output_budget", return_value=1):
        bulkgate.eval_job(sig, BAR, SAMPLE, model=MODEL)
    status = bulkgate.gate_status(sig)
    assert status["eval_sample_hash"] and not status["test_sample_hash"]


def verify_iterator_sample_audit():
    sig = "iterator-sample"
    sample = bulkgate.test_job(sig, lambda n: iter(SAMPLE), n=1, verify_fn=lambda out: bool(list(out)))
    assert list(sample) == SAMPLE
    def judge(*args, **kwargs):
        args[-3](sig, BAR, True, method="whole", calls=1)
        return {"pass": True}
    with mock.patch.object(sample_judging, "_run_whole_sample_eval", side_effect=judge), \
         mock.patch.object(bulkgate._execution_accessors, "resolve_output_budget", return_value=1):
        assert bulkgate.eval_job(sig, BAR, sample, model=MODEL)["pass"]


def verify_spend_refusal_audit():
    sig = "refusal-audit"
    bulkgate.record_tested(sig, 1)
    def refusing_judge(*args, **kwargs):
        args[-3](sig, BAR, False, method="whole", calls=1, failure="refused")
        raise bulkgate.SpendGateRefused("offline refusal")
    with mock.patch.object(sample_judging, "_run_whole_sample_eval", side_effect=refusing_judge), \
         mock.patch.object(bulkgate._execution_accessors, "resolve_output_budget", return_value=1):
        with contextlib.suppress(bulkgate.SpendGateRefused):
            bulkgate.eval_job(sig, BAR, SAMPLE, model=MODEL)
    status = bulkgate.gate_status(sig)
    assert status["eval_method"] == "whole" and status["eval_calls"] == 1


for label, callback in (("stale external identity", verify_explicit_binding_refusal),
                        ("test sample mismatch", verify_test_sample_binding),
                        ("unbound sample audit", verify_unbound_sample_audit),
                        ("iterator sample audit", verify_iterator_sample_audit),
                        ("spend refusal audit", verify_spend_refusal_audit)):
    audit_check(label, callback)
if FAILURES:
    raise SystemExit(1)

# Binding provenance must remain visible in compatibility mode and enforceable in strict mode.
def verify_eval_binding_provenance():
    sig = "provenance-implicit"
    bulkgate.record_estimate(sig, MODEL, None, 1)
    bulkgate.record_tested(sig, 1)
    bulkgate.record_eval(sig, BAR, True)
    status = bulkgate.gate_status(sig)
    assert status["eval_binding"] == "implicit_current_test"
    assert status["eval_sample_verification"] == "recorded"
    assert status["fresh"]
    with mock.patch.dict(os.environ, {"SPENDGUARD_REQUIRE_VERIFIED_EVAL_BINDING": "1"}):
        status = bulkgate.gate_status(sig)
        assert not status["fresh"] and status["reason"] == "eval_binding_not_explicit"
    with mock.patch.dict(os.environ, {"SPENDGUARD_REQUIRE_VERIFIED_EVAL_BINDING": ""}, clear=False), \
         mock.patch("spendguard.store.configuration.reclaim_config_value", return_value=True):
        os.environ.pop("SPENDGUARD_REQUIRE_VERIFIED_EVAL_BINDING")
        status = bulkgate.gate_status(sig)
        assert not status["fresh"] and status["reason"] == "eval_binding_not_explicit"


def verify_eval_verified_sample_requirement():
    sig = "provenance-explicit-unverified"
    bulkgate.record_estimate(sig, MODEL, None, 1)
    bulkgate.record_tested(sig, 1)
    def judge(*args, **kwargs):
        args[-3](sig, BAR, True, method="whole", calls=1)
        return {"pass": True}
    with mock.patch.object(sample_judging, "_run_whole_sample_eval", side_effect=judge), \
         mock.patch.object(bulkgate._execution_accessors, "resolve_output_budget", return_value=1):
        bulkgate.eval_job(sig, BAR, SAMPLE, model=MODEL)
    status = bulkgate.gate_status(sig)
    assert status["eval_binding"] == "explicit_identity"
    assert status["eval_sample_verification"] == "recorded"
    with mock.patch.dict(os.environ, {"SPENDGUARD_REQUIRE_VERIFIED_EVAL_BINDING": "1"}):
        status = bulkgate.gate_status(sig)
        assert not status["fresh"] and status["reason"] == "eval_sample_not_verified"
    sig = "provenance-verified"
    bulkgate.record_estimate(sig, MODEL, None, 1)
    sample = bulkgate.test_job(sig, lambda n: SAMPLE, n=1, verify_fn=lambda out: True)
    with mock.patch.object(sample_judging, "_run_whole_sample_eval", side_effect=judge), \
         mock.patch.object(bulkgate._execution_accessors, "resolve_output_budget", return_value=1):
        bulkgate.eval_job(sig, BAR, sample, model=MODEL)
    with mock.patch.dict(os.environ, {"SPENDGUARD_REQUIRE_VERIFIED_EVAL_BINDING": "1"}):
        status = bulkgate.gate_status(sig)
        assert status["eval_sample_verification"] == "verified" and status["fresh"]


verify_eval_binding_provenance()
verify_eval_verified_sample_requirement()


def verify_eval_bound_violation_audit():
    from spendguard.manage.admission import billed_ceiling_door, billed_ceiling_scope
    sig = "eval-bound-violation-audit"
    record = {"outcome": "usage_exceeded_reservation"}
    class Scope:
        def billed_ceiling_snapshot(self):
            return {"settled": 2, "outstanding": 0, "admitted": 1, "refused": 0,
                    "bound_violation_count": 1, "bound_violations": [record]}
    @contextlib.contextmanager
    def scope_stub(approved, *, label):
        yield Scope()
    def judge(*args, **kwargs):
        args[-3](sig, BAR, False, method="whole", calls=1)
        raise billed_ceiling_scope.BilledBoundViolation("offline bound violation")
    with mock.patch.object(billed_ceiling_door, "plan_actual_eval_billed", return_value={"strict": 0, "reason": None}), \
         mock.patch.object(billed_ceiling_scope, "billed_request_ceiling", side_effect=scope_stub), \
         mock.patch.object(sample_judging, "_run_whole_sample_eval", side_effect=judge), \
         mock.patch.object(bulkgate._execution_accessors, "resolve_output_budget", return_value=1):
        try:
            bulkgate.eval_job(sig, BAR, SAMPLE, model=MODEL, approved_eval_billed_usd=0)
        except billed_ceiling_scope.BilledBoundViolation:
            pass
        else:
            raise AssertionError("bound violation was swallowed")
    status = bulkgate.gate_status(sig)
    assert status["eval_scope_bound_violation_count"] == 1
    assert status["eval_scope_bound_violations"] == [record]
    assert status["eval_scope_settled_usd"] == 2 and not status["eval_verdict"]


verify_eval_bound_violation_audit()


def verify_late_eval_violation_audit():
    from spendguard.manage.admission import billed_ceiling_door, billed_ceiling_scope
    from spendguard.config import record_billed_scope_violation
    sig = "late-eval-bound-violation-audit"
    record = {"outcome": "usage_exceeded_reservation", "scope_id": "late-eval-scope", "sequence": 1,
              "intent": "eval", "model": MODEL, "reserved": 0, "settled": 1, "late_violation": True}
    class Scope:
        scope_id = record["scope_id"]
        def billed_ceiling_snapshot(self):
            return {"settled": 0, "outstanding": 0, "admitted": 0, "refused": 0}
    @contextlib.contextmanager
    def scope_stub(approved, *, label):
        yield Scope()
    def judge(*args, **kwargs):
        args[-3](sig, BAR, True, method="whole", calls=1)
        return {"pass": True}
    with mock.patch.object(billed_ceiling_door, "plan_actual_eval_billed", return_value={"strict": 0, "reason": None}), \
         mock.patch.object(billed_ceiling_scope, "billed_request_ceiling", side_effect=scope_stub), \
         mock.patch.object(sample_judging, "_run_whole_sample_eval", side_effect=judge), \
         mock.patch.object(bulkgate._execution_accessors, "resolve_output_budget", return_value=1):
        result = bulkgate.eval_job(sig, BAR, SAMPLE, model=MODEL, approved_eval_billed_usd=0)
    assert bulkgate.gate_status(sig)["eval_scope_late_bound_violation_count"] == 0
    warning = io.StringIO()
    with contextlib.redirect_stderr(warning):
        record_billed_scope_violation(result["eval_scope_label"], record, late=True)
    assert result["eval_scope_label"] in warning.getvalue()
    status = bulkgate.gate_status(sig)
    assert status["eval_verdict"] and status["eval_scope_late_bound_violation_count"] == 1
    assert status["eval_scope_late_bound_violations"] == [{**record, "late": True}]
    from spendguard.store import configuration
    manager = billed_ceiling_scope.billed_request_ceiling(LATE_DELIVERY_CEILING, label=result["eval_scope_label"])
    reachable_scope = manager.__enter__()
    token = billed_ceiling_scope.reserve_billed_request("late-delivery", MODEL, LATE_DELIVERY_BOUND)
    manager.__exit__(None, None, None)
    with mock.patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("ledger failed")):
        billed_ceiling_scope.settle_billed_request(token, LATE_DELIVERY_ACTUAL, outcome="usage")
    failures = bulkgate.gate_status(sig)["eval_scope_violation_event_write_failures"]
    assert failures is None  # Equal labels do not identify the same scope.


verify_late_eval_violation_audit()


def verify_spooled_late_eval_after_restart():
    from spendguard.manage.admission import billed_ceiling_door, billed_ceiling_scope
    from spendguard.store import configuration
    sig = "spooled-late-eval"
    reservations = []
    def judge(*args, **kwargs):
        reservations.append(billed_ceiling_scope.reserve_billed_request("offline", MODEL, LATE_DELIVERY_BOUND))
        args[-3](sig, BAR, True, method="whole", calls=1)
        return {"pass": True}
    with mock.patch.object(billed_ceiling_door, "plan_actual_eval_billed", return_value={"strict": 0, "reason": None}), \
         mock.patch.object(sample_judging, "_run_whole_sample_eval", side_effect=judge), \
         mock.patch.object(bulkgate._execution_accessors, "resolve_output_budget", return_value=1):
        bulkgate.eval_job(sig, BAR, SAMPLE, model=MODEL, approved_eval_billed_usd=LATE_DELIVERY_CEILING)
    with mock.patch.object(configuration, "record_billed_scope_violation", side_effect=OSError("event write failed")):
        billed_ceiling_scope.settle_billed_request(reservations[0], LATE_DELIVERY_ACTUAL, outcome="usage")
    program = ("import json,sys; from spendguard.manage.admission.bulkgate import gate_status; "
               "print(json.dumps(gate_status(sys.argv[1])))")
    import json
    status = json.loads(subprocess.run([sys.executable, "-c", program, sig], check=True,
                                       capture_output=True, text=True).stdout)
    assert status["eval_scope_late_bound_violation_count"] == 0
    from spendguard.store.money_ledger.ledger_deadletter import drain_spend_deadletter_events
    drain_spend_deadletter_events()
    assert bulkgate.gate_status(sig)["eval_scope_late_bound_violation_count"] == 1


verify_spooled_late_eval_after_restart()


def verify_eval_uses_closed_scope_snapshot():
    from spendguard.manage.admission import billed_ceiling_door, billed_ceiling_scope
    sig = "eval-close-snapshot"
    class Scope:
        _close_snapshot = None
        def billed_ceiling_snapshot(self):
            return {"settled": 0, "outstanding": 1, "admitted": 1, "refused": 0}
    @contextlib.contextmanager
    def scope_stub(approved, *, label):
        scope = Scope()
        yield scope
        scope._close_snapshot = {"settled": 1, "outstanding": 0, "admitted": 1, "refused": 0}
    def judge(*args, **kwargs):
        args[-3](sig, BAR, True, method="whole", calls=1)
        return {"pass": True}
    with mock.patch.object(billed_ceiling_door, "plan_actual_eval_billed", return_value={"strict": 0, "reason": None}), \
         mock.patch.object(billed_ceiling_scope, "billed_request_ceiling", side_effect=scope_stub), \
         mock.patch.object(sample_judging, "_run_whole_sample_eval", side_effect=judge), \
         mock.patch.object(bulkgate._execution_accessors, "resolve_output_budget", return_value=1):
        result = bulkgate.eval_job(sig, BAR, SAMPLE, model=MODEL, approved_eval_billed_usd=0)
    assert result["eval_scope_settled_usd"] == 1 and result["eval_scope_outstanding_usd"] == 0


verify_eval_uses_closed_scope_snapshot()


def verify_eval_binding_config_read_failure():
    sig = "binding-config-read-error"
    bulkgate.record_estimate(sig, MODEL, None, 1)
    bulkgate.record_tested(sig, 1)
    bulkgate.record_eval(sig, BAR, True)
    with mock.patch.dict(os.environ, {}, clear=False), \
         mock.patch("spendguard.store.configuration.reclaim_config_value", side_effect=OSError("unreadable")):
        os.environ.pop("SPENDGUARD_REQUIRE_VERIFIED_EVAL_BINDING", None)
        status = bulkgate.gate_status(sig)
    assert not status["fresh"] and status["reason"] == "eval_binding_config_error"


verify_eval_binding_config_read_failure()
