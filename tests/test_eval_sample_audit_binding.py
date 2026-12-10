"""Offline checks for evaluation sample and refusal audit binding."""
import contextlib
import os
from unittest import mock

assert os.environ.get("SPENDGUARD_HOME")
from spendguard.manage.admission import bulkgate, sample_judging  # noqa: E402

BAR = "Each output is correct."
MODEL = "offline-judge"
SAMPLE = [{"output": "tested"}]
FAILURES = []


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
