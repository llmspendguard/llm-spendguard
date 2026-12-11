"""The lane gate records plan value separately from policy and fallback costs."""
import contextlib
import io
import json
import os
from unittest.mock import patch

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")

from spendguard.manage.admission import bulkgate  # noqa: E402
from spendguard.manage.routing import lane_balance, routing_accessors  # noqa: E402
from spendguard.platform import lanes  # noqa: E402


class LaneCostPreviewJob:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def note_estimate(self, amount, count):
        self.amount, self.count = amount, count

    def test(self, count, run, verify_fn):
        result = run(count)
        assert verify_fn(result)
        return result

    def eval(self, *args, **kwargs):
        return {"pass": True}


for value in (2.5, None):
    job = LaneCostPreviewJob()
    unpriced = [] if value else [__name__]
    estimate = {"viable": True, "lane_plan_values": [{"lane": "example", "basis": "measured" if value else "unknown", "estimated_plan_value_usd": value}], "est_metered_usd_worst": 4.0 if value else None, "unpriced_models": unpriced, "metered_most_expensive_arm_estimate_basis": "Output size is estimated; pricing arms: example."}
    with (patch.object(lane_balance, "_preflight_lane_gate_judge"),
          patch.object(lane_balance, "lane_bulk_work_signature", return_value="signature"),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gate_eval_model", return_value="judge"),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gated_batch", return_value=job),
          patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
          patch.object(routing_accessors, "resolve_lane_fan_estimate", return_value=estimate),
          patch.object(routing_accessors, "resolve_bulk_delegate", return_value=[{"text": "ok"}]),
          contextlib.redirect_stdout(io.StringIO()) as output):
        assert lanes._run_lane_bulk_gate_cli(["task"], "intent", None, None, None, True, "bar", None, None) == 0
    result = json.loads(output.getvalue())
    assert job.amount == value and job.count == 1
    assert result["estimated_lane_plan_value_usd"] == value
    assert result["estimated_lane_plan_value_by_lane"] == estimate["lane_plan_values"]
    assert result["billed_usd_by_refuse_billed_policy"] == 0
    assert result["metered_most_expensive_arm_estimate_usd"] == estimate["est_metered_usd_worst"]
    assert result["metered_most_expensive_arm_estimate_basis"] == estimate["metered_most_expensive_arm_estimate_basis"]
    assert result["metered_estimate_unpriced_models"] == unpriced
    assert "metered_worst_case_ceiling_usd" not in result
    assert "metered_ceiling_unpriced_models" not in result
    assert "total" not in result
print("[OK] full fan plan value, unknown and separated JSON costs")

with (patch.object(lane_balance, "lane_bulk_work_signature", return_value="signature"),
      patch.object(lane_balance._lane_gate_accessors, "resolve_gate_eval_model", return_value="judge"),
      patch.object(routing_accessors, "resolve_lane_fan_estimate", return_value={"viable": True, "est_metered_usd_worst": 4.0})):
    for special in ({"model_for": lambda task: None},
                    {"prompt_for": lambda task: task}):
        plan = lane_balance.lane_bulk_gate_plan(["task"], "intent", refuse_billed=True, quality_bar="bar",
                                                template_id=__name__, template_version=__name__, **special)
        assert plan["metered_most_expensive_arm_estimate_usd"] is None
        assert plan["metered_most_expensive_arm_estimate_basis"] is None
print("[OK] callable work shape has unknown estimate")

with contextlib.redirect_stderr(io.StringIO()) as output:
    bulkgate._log_block("lane-bulk", "lanes", 30, None, "blocked")
assert "cost not computed" in output.getvalue()
with open(os.path.join(os.path.dirname(bulkgate.config.db_path()), "gate_blocks.jsonl")) as handle:
    assert json.loads(handle.readlines()[-1])["est_usd"] is None
print("[OK] refusal reports cost not computed")
