"""A failed lane sample is reported as execution failure and never sent to the judge."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-lane-sample-failures-")
from unittest.mock import patch  # noqa: E402

from spendguard.manage.admission import budget, bulkgate  # noqa: E402
from spendguard.manage.admission.spend_refusal_error import GateBlocked  # noqa: E402
from spendguard.manage.routing import lane_balance, routing_accessors  # noqa: E402


def test_lane_sample_timeouts_skip_judge():
    eval_calls = []
    class SampleFailureJob:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def note_estimate(self, *args): pass
        def test(self, count, run, verify_fn):
            sample = run(count)
            self.verification = verify_fn(sample)
            return sample
        def eval(self, *args, **kwargs):
            eval_calls.append(args)
            return {"pass": True}
        def record_unjudgeable_sample(self, bar, judge, intent, n_sampled, cause):
            self.unjudgeable = (bar, judge, intent, n_sampled, cause)
    job = SampleFailureJob()
    failures = [{"text": None, "reason": reason, "error": "failed"} for reason in
                ("fan_coordinator_timeout", "fan_coordinator_timeout", "dispatch_saturated")]
    with (patch.object(lane_balance, "_preflight_lane_gate_judge"),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gate_eval_model", return_value="judge"),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gated_batch", return_value=job),
          patch.object(lane_balance._lane_gate_accessors, "resolve_preview_max", return_value=len(failures)),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": False}),
          patch.object(routing_accessors, "resolve_lane_fan_estimate", return_value={"viable": True}),
          patch.object(routing_accessors, "resolve_bulk_delegate", return_value=failures)):
        try:
            lane_balance.lane_bulk_gate_workflow(list(range(len(failures))), "intent", refuse_billed=True,
                                                quality_bar="correct")
        except GateBlocked as exc:
            message = str(exc)
        else:
            raise AssertionError("failed sample must block")
    assert "2/3 fan_coordinator_timeout" in message and "1/3 dispatch_saturated" in message, message
    assert not eval_calls
    assert job.unjudgeable[3] == len(failures)


def test_lane_sample_failure_ledger_reason():
    summary = "sample did not run: 2/2 fan_coordinator_timeout"
    with (patch.object(bulkgate, "truncated_recently", return_value=False),
          patch.object(bulkgate, "record_tested") as record):
        bulkgate.test_job("signature", lambda n: [], n=2, verify_fn=lambda rows: (False, summary))
    assert record.call_args.kwargs["failure"] == summary
    reason = budget._gate_status_failure_reason(False, True, True, False, True, True, True, False, False, "", summary)
    assert reason == summary


def _check_lane_partial_sample_evaluation(reject):
    judged = []
    class PartialSampleJob:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def note_estimate(self, *args): pass
        def test(self, count, run, verify_fn):
            rows = run(count)
            assert verify_fn(rows)
            return rows
        def eval(self, bar, sample, **kwargs):
            judged.extend(sample)
            return {"pass": not reject, "rationale": "quality below bar"}
    replies = [{"text": "answer"}, {"text": None, "reason": "dispatch_saturated", "error": "failed"}]
    with (patch.object(lane_balance, "_preflight_lane_gate_judge"),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gate_eval_model", return_value="judge"),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gated_batch", return_value=PartialSampleJob()),
          patch.object(lane_balance._lane_gate_accessors, "resolve_preview_max", return_value=len(replies)),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
          patch.object(routing_accessors, "resolve_lane_fan_estimate", return_value={"viable": True}),
          patch.object(routing_accessors, "resolve_bulk_delegate", return_value=replies)):
        if reject:
            try:
                lane_balance.lane_bulk_gate_workflow(list(range(len(replies))), "intent", refuse_billed=True,
                                                    quality_bar="correct")
            except GateBlocked as exc:
                result = {"sample_excluded": str(exc)}
                assert "quality below bar" in str(exc)
            else:
                raise AssertionError("failed evaluation must block")
        else:
            result = lane_balance.lane_bulk_gate_workflow(list(range(len(replies))), "intent", refuse_billed=True,
                                                          quality_bar="correct")
    assert len(judged) == 1 and judged[0]["output"] == replies[0]
    assert "1/2 dispatch_saturated" in result["sample_excluded"]


def test_lane_partial_sample_only_evaluates_returned_text():
    _check_lane_partial_sample_evaluation(False)


def test_lane_partial_sample_eval_refusal_names_excluded_failures():
    _check_lane_partial_sample_evaluation(True)


if __name__ == "__main__":
    test_lane_sample_timeouts_skip_judge()
    test_lane_sample_failure_ledger_reason()
    test_lane_partial_sample_only_evaluates_returned_text()
    test_lane_partial_sample_eval_refusal_names_excluded_failures()
