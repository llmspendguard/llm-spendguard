"""A judge-side spend refusal remains a typed, actionable gate refusal."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-lane-judge-refusal-")

from contextlib import nullcontext  # noqa: E402
from unittest.mock import patch  # noqa: E402
from spendguard.manage.admission import sample_judging  # noqa: E402
from spendguard.manage.admission.spend_refusal_error import SpendGateRefused  # noqa: E402
from spendguard.manage.routing import lane_balance, routing_accessors  # noqa: E402

OUTPUT_CAP = 100
RETRY_DELAY = 17


def test_lane_judge_spend_refusal_is_typed_and_actionable():
    records = []

    class RefusingJudge(SpendGateRefused):
        retry_after = RETRY_DELAY

    def call_judge(*_args, **_kwargs):
        raise RefusingJudge("judge unavailable")

    class RefusalJob:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def note_estimate(self, *_args): pass
        def test(self, count, run, verify_fn):
            rows = run(count)
            assert verify_fn(rows)
            return rows
        def eval(self, bar, sample, model, **_kwargs):
            return sample_judging._run_whole_sample_eval(
                "signature", bar, sample, model, True, "meta", lambda *_args: True, {}, "system",
                lambda result: result, lambda result: result, call_judge,
                lambda **_kwargs: nullcontext(), lambda *args, **kwargs: records.append((args, kwargs)),
                SpendGateRefused, OUTPUT_CAP)

    with (patch.object(lane_balance, "_preflight_lane_gate_judge"),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gate_eval_model", return_value="judge"),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gated_batch", return_value=RefusalJob()),
          patch.object(lane_balance._lane_gate_accessors, "resolve_preview_max", return_value=1),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": False}),
          patch.object(lane_balance, "recorded_lane_gate_judge_state", return_value=(None, None, None, ["ready"])),
          patch.object(lane_balance, "format_recorded_judge_candidates", return_value="ready"),
          patch.object(routing_accessors, "resolve_lane_fan_estimate", return_value={"viable": True}),
          patch.object(routing_accessors, "resolve_bulk_delegate", return_value=[{"text": "answer"}])):
        try:
            lane_balance.lane_bulk_gate_workflow(["task"], "intent", refuse_billed=True, quality_bar="correct")
        except SpendGateRefused as exc:
            assert type(exc).__name__ == "GateEvalCouldNotRun", type(exc)
            assert "RefusingJudge" in str(exc) and str(RETRY_DELAY) in str(exc)
            assert "ready" in str(exc) and "judge" in str(exc)
        else:
            raise AssertionError("judge refusal must block")
    assert records and records[0][0][2] is None


if __name__ == "__main__":
    test_lane_judge_spend_refusal_is_typed_and_actionable()
    print("PASS")
