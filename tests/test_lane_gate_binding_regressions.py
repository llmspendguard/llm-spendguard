"""Offline regression checks for lane gate authorization and evaluation evidence."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-gate-binding-regressions-")
import os
import hashlib
import json
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("SPENDGUARD_HOME", tempfile.mkdtemp(prefix="lane-gate-binding-"))
os.environ.setdefault("SPENDGUARD_TEST_ISOLATED", "1")

from spendguard.manage.routing import lane_balance, routing_accessors  # noqa: E402
from spendguard.manage.admission import bulkgate  # noqa: E402
from spendguard.manage.admission.spend_refusal_error import GateBlocked  # noqa: E402


class LaneGateBindingRegressions(unittest.TestCase):
    def test_pinned_gate_binds_the_stored_quality_bar(self):
        options = {"pinned_model": "model", "refuse_billed": True, "eval_model": "judge"}
        first = lane_balance.lane_bulk_work_signature("intent", quality_bar="accurate", **options)
        second = lane_balance.lane_bulk_work_signature("intent", quality_bar="complete", **options)
        self.assertNotEqual(first, second)
        with (patch.object(routing_accessors, "resolve_lane_fan_estimate", return_value={"viable": True}),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gate_eval_model", return_value="judge")):
            plan = lane_balance.lane_bulk_gate_plan(["task"], "intent", quality_bar="accurate", **options)
            self.assertEqual(plan["signature"], first)
        with (patch.object(lane_balance._lane_gate_accessors, "resolve_mode", return_value="block"),
              patch.object(lane_balance._lane_gate_accessors, "resolve_preview_max", return_value=1),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status",
                           return_value={"fresh": True, "eval_bar": "accurate"}),
              patch.object(lane_balance._lane_gate_accessors, "resolve__log_block"),
              patch.object(lane_balance, "resolve_lane_gate_judge", return_value=("judge", "fixture"))):
            lane_balance.require_lane_bulk_gate("intent", 2, None, None, None, True, None, first,
                                               pinned_model="model")
            with self.assertRaises(GateBlocked):
                lane_balance.require_lane_bulk_gate("intent", 2, None, None, None, True, None, second,
                                                   pinned_model="model")

    def test_eval_judge_changes_signature_and_dispatch_rechecks_selection(self):
        automatic = ["first"]
        with (patch.object(lane_balance._lane_gate_accessors, "resolve_mode", return_value="block"),
              patch.object(lane_balance._lane_gate_accessors, "resolve_preview_max", return_value=1),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
              patch.object(lane_balance._lane_gate_accessors, "resolve__log_block"),
              patch.object(lane_balance, "resolve_lane_gate_judge",
                           side_effect=lambda model: (model or automatic[0], "fixture"))):
            first = lane_balance.lane_bulk_work_signature("intent", refuse_billed=True, eval_model="first")
            second = lane_balance.lane_bulk_work_signature("intent", refuse_billed=True, eval_model="second")
            self.assertNotEqual(first, second)
            lane_balance.require_lane_bulk_gate("intent", 2, None, None, None, True, None, first)
            automatic[0] = "second"
            with self.assertRaises(GateBlocked):
                lane_balance.require_lane_bulk_gate("intent", 2, None, None, None, True, None, first)
            lane_balance.require_lane_bulk_gate("intent", 2, None, None, None, True, None, first,
                                               eval_model="first")

    def test_dispatch_axes_change_signature(self):
        base = lane_balance.lane_bulk_work_signature("intent")
        for axis in ({"reasoning": "high"}, {"metered_only": True}, {"images": True},
                     {"template_id": "template", "template_version": "version"}):
            with self.subTest(axis=axis):
                self.assertNotEqual(base, lane_balance.lane_bulk_work_signature("intent", **axis))

    def test_effective_lane_change_changes_signature(self):
        with patch.object(lane_balance.config, "_cfg_get", side_effect=lambda *a: ["first"] if a[:2] == ("advisor", "delegate_lanes") else {}):
            first = lane_balance.lane_bulk_work_signature("intent")
        with patch.object(lane_balance.config, "_cfg_get", side_effect=lambda *a: ["second"] if a[:2] == ("advisor", "delegate_lanes") else {}):
            second = lane_balance.lane_bulk_work_signature("intent")
        self.assertNotEqual(first, second)

    def test_actual_dispatch_arguments_are_recomputed(self):
        with (patch.object(lane_balance._lane_gate_accessors, "resolve_mode", return_value="block"),
              patch.object(lane_balance, "resolve_lane_gate_judge", return_value=(None, "fixture")),
              patch.object(lane_balance._lane_gate_accessors, "resolve_preview_max", return_value=1),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
              patch.object(lane_balance._lane_gate_accessors, "resolve__log_block")):
            signed = lane_balance.lane_bulk_work_signature("intent", refuse_billed=True)
            # Even with a ready judge and a fresh status, absent authorization is refused.
            with patch.object(lane_balance, "_preflight_lane_gate_judge", return_value=None):
                lane_balance._preflight_lane_gate_judge("fixture-judge")
                with self.assertRaisesRegex(GateBlocked, "signature missing or belongs to a different lane work class"):
                    lane_balance.require_lane_bulk_gate("intent", 2, None, None, None, True, None, None)
            with self.assertRaises(GateBlocked):
                lane_balance.require_lane_bulk_gate("intent", 2, None, None, None, True, None, signed,
                                                   reasoning="different")
            with self.assertRaisesRegex(GateBlocked, "template_id and template_version"):
                lane_balance.require_lane_bulk_gate("intent", 2, None, None, None, True, None, signed,
                                                   callable_work=True)

    def test_lane_model_changes_signature(self):
        with patch.object(lane_balance, "_bulk_arms", return_value=[("lane", "first")]):
            first = lane_balance.lane_bulk_work_signature("intent")
        with patch.object(lane_balance, "_bulk_arms", return_value=[("lane", "second")]):
            second = lane_balance.lane_bulk_work_signature("intent")
        self.assertNotEqual(first, second)

    def test_pinned_model_signature_ignores_unused_arms(self):
        pinned_arm = ("lane", "model")
        unused_arm = ("lane", "other")
        options = {"lanes": ["lane"], "reasoning": "high", "pinned_model": "model"}
        first = lane_balance.lane_bulk_work_signature("intent", effective_arms=[pinned_arm], **options)
        expanded = lane_balance.lane_bulk_work_signature("intent", effective_arms=[pinned_arm, unused_arm], **options)
        changed = lane_balance.lane_bulk_work_signature("intent", lanes=["lane"], reasoning="high",
                                                        pinned_model="other", effective_arms=[pinned_arm, unused_arm])
        changed_effort = lane_balance.lane_bulk_work_signature("intent", lanes=["lane"], reasoning="low",
                                                               pinned_model="model", effective_arms=[pinned_arm])
        self.assertEqual(first, expanded)
        self.assertNotEqual(first, changed)
        self.assertNotEqual(first, changed_effort)

    def test_pinned_signature_ignores_routing_policy(self):
        first = lane_balance.lane_bulk_work_signature("intent", lanes=["first"], tier="first",
                                                       pinned_model="model", refuse_billed=True)
        second = lane_balance.lane_bulk_work_signature("intent", lanes=["second"], tier="second",
                                                        pinned_model="model", metered_only=True)
        self.assertEqual(first, second)
        for axis in ({"system": "different"}, {"schema": {"type": "object"}}, {"reasoning": "high"},
                     {"images": True}, {"vision_model": "vision"},
                     {"template_id": "template", "template_version": "version"}):
            with self.subTest(axis=axis):
                self.assertNotEqual(first, lane_balance.lane_bulk_work_signature(
                    "intent", pinned_model="model", **axis))

    def test_previous_pinned_signature_remains_accepted(self):
        work = {"intent": "intent", "system": None, "lanes": ["lane"], "tier": None,
                "models": "model", "refuse_billed": True, "schema": None, "reasoning": "high",
                "metered_only": False, "images": False, "vision_model": None, "pinned_model": "model"}
        digest = hashlib.sha256(json.dumps(work, sort_keys=True, default=str).encode()).hexdigest()
        legacy = lane_balance._lane_gate_accessors.resolve_sig(f"{lane_balance.LANE_FAN_MODEL}:{digest}",
                                                                template_id=None, template_version=None)
        with (patch.object(lane_balance._lane_gate_accessors, "resolve_mode", return_value="block"),
              patch.object(lane_balance._lane_gate_accessors, "resolve_preview_max", return_value=1),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
              patch.object(lane_balance._lane_gate_accessors, "resolve__log_block")):
            lane_balance.require_lane_bulk_gate("intent", 2, None, ["lane"], None, True, None, legacy,
                                               reasoning="high", pinned_model="model")

    def test_legacy_pinned_gate_accepts_only_unchanged_work(self):
        arms = [("lane", "model"), ("lane", "unused")]
        work = {"intent": "intent", "system": None, "lanes": ["lane"], "tier": None,
                "models": sorted(arms), "refuse_billed": True, "schema": None, "reasoning": "high",
                "metered_only": False, "images": False, "vision_model": None, "pinned_model": "model"}
        digest = hashlib.sha256(json.dumps(work, sort_keys=True, default=str).encode()).hexdigest()
        legacy = lane_balance._lane_gate_accessors.resolve_sig(f"{lane_balance.LANE_FAN_MODEL}:{digest}",
                                                                template_id=None, template_version=None)
        bulkgate.record_estimate(legacy, lane_balance.LANE_FAN_MODEL, est_usd=0, est_count=2)
        bulkgate.record_tested(legacy, test_n=1, verified=True)
        bulkgate.record_eval(legacy, bar="correct", verdict=True, method="whole")
        self.assertTrue(bulkgate.gate_status(legacy)["fresh"])
        with (patch.object(lane_balance._lane_gate_accessors, "resolve_mode", return_value="block"),
              patch.object(lane_balance._lane_gate_accessors, "resolve_preview_max", return_value=1),
              patch.object(lane_balance._lane_gate_accessors, "resolve__log_block")):
            current = lane_balance.lane_bulk_work_signature("intent", lanes=["lane"], refuse_billed=True,
                                                            reasoning="high", pinned_model="model",
                                                            effective_arms=arms)
            lane_balance.require_lane_bulk_gate("intent", 2, None, ["lane"], None, True, None, current,
                                               reasoning="high", pinned_model="model", effective_arms=arms)
            lane_balance.require_lane_bulk_gate("intent", 2, None, ["lane"], None, True, None, legacy,
                                               reasoning="high", pinned_model="model", effective_arms=arms)
            with self.assertRaises(GateBlocked):
                lane_balance.require_lane_bulk_gate("intent", 2, None, ["lane"], None, True, None, legacy,
                                                   reasoning="low", pinned_model="model", effective_arms=arms)
            with self.assertRaises(GateBlocked):
                lane_balance.require_lane_bulk_gate("intent", 2, None, ["lane"], None, True, None, legacy,
                                                   reasoning="high", pinned_model="other", effective_arms=arms)

    def test_fan_recomputes_signature_from_dispatch_reasoning(self):
        arms = [("lane", "model")]
        with (patch.object(lane_balance, "_bulk_arms", return_value=arms),
              patch.object(lane_balance, "resolve_lane_gate_judge", return_value=(None, "fixture")),
              patch.object(lane_balance.bulk_resilience, "require_resilient"),
              patch.object(lane_balance._lane_gate_accessors, "resolve_mode", return_value="block"),
              patch.object(lane_balance._lane_gate_accessors, "resolve_preview_max", return_value=1),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
              patch.object(lane_balance._lane_gate_accessors, "resolve__log_block")):
            signed = lane_balance.lane_bulk_work_signature("intent", refuse_billed=True, effective_arms=arms)
            with self.assertRaises(GateBlocked):
                lane_balance.bulk_delegate(["task"], "intent", refuse_billed=True, gate_sig=signed,
                                           reasoning="changed")

    def test_configured_lane_change_blocks_fan(self):
        configured = ["first"]
        with (patch.object(lane_balance.config, "_cfg_get", side_effect=lambda *args: configured
                           if args[:2] == ("advisor", "delegate_lanes") else None),
              patch.object(lane_balance, "resolve_lane_gate_judge", return_value=(None, "fixture")),
              patch.object(lane_balance, "_bulk_arms", side_effect=lambda intent, lanes=None:
                           [(lane, "model") for lane in (lanes or configured)]),
              patch.object(lane_balance.bulk_resilience, "require_resilient"),
              patch.object(lane_balance._lane_gate_accessors, "resolve_mode", return_value="block"),
              patch.object(lane_balance._lane_gate_accessors, "resolve_preview_max", return_value=1),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
              patch.object(lane_balance._lane_gate_accessors, "resolve__log_block")):
            signed = lane_balance.lane_bulk_work_signature("intent", refuse_billed=True)
            configured[:] = ["second"]
            with self.assertRaises(GateBlocked):
                lane_balance.bulk_delegate(["task"], "intent", refuse_billed=True, gate_sig=signed)

    def test_judge_receives_full_task_and_output(self):
        observed = []
        contexts = []
        dispatched = []
        class CaptureLaneGateJob:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def note_estimate(self, *args): pass
            def test(self, count, run, verify_fn): return run(count)
            def eval(self, bar, sample, **kwargs):
                observed.extend(sample)
                contexts.append(kwargs.get("shared_context"))
                return {"pass": True}
        estimate = {"viable": True, "lane_plan_values": [], "arms": []}
        task = {"question": "whole question", "tail": "whole tail"}
        output = {"text": "whole answer", "extra": "whole output"}
        def offline_fan(tasks, intent, **kwargs):
            dispatched.extend(kwargs["prompt_for"](item) for item in tasks)
            return [output]
        with (patch.object(lane_balance, "_preflight_lane_gate_judge"),
              patch.object(lane_balance, "resolve_lane_gate_judge", return_value=("judge", "fixture")),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gated_batch", return_value=CaptureLaneGateJob()),
              patch.object(lane_balance._lane_gate_accessors, "resolve_gate_status", return_value={"fresh": True}),
              patch.object(routing_accessors, "resolve_lane_fan_estimate", return_value=estimate),
              patch.object(routing_accessors, "resolve_bulk_delegate", side_effect=offline_fan)):
            lane_balance.lane_bulk_gate_workflow([task], "intent", system="shared instruction", refuse_billed=True,
                                                quality_bar="correct", prompt_for=lambda item: str(item) + " transformed",
                                                template_id="template", template_version="version")
        self.assertEqual(observed, [{"task": task, "prompt": dispatched[0], "output": output}])
        self.assertEqual(contexts, ["shared instruction"])

    def test_image_gate_plan_refuses_before_estimation_or_dispatch(self):
        with (patch.object(routing_accessors, "resolve_lane_fan_estimate", side_effect=AssertionError("estimated")),
              patch.object(routing_accessors, "resolve_bulk_delegate", side_effect=AssertionError("dispatched"))):
            with self.assertRaisesRegex(Exception, "image_fan_text_judge_unsupported"):
                lane_balance.lane_bulk_gate_plan(["task"], "intent", refuse_billed=True, quality_bar="correct",
                                                images_for=lambda task: ["image"])


if __name__ == "__main__":
    unittest.main()
