"""A per-lane plan-share refusal leaves other delegation lanes available."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-delegate-plan-share-")

import json
from unittest.mock import patch

import spendguard
from spendguard.generate.execution import adapters
from spendguard.store.configuration import config
from spendguard.manage.token_operations import delegate_router, resource_state
from spendguard.manage.token_operations import dispatch
from spendguard.manage.admission import admission_accessors
from spendguard.manage.admission import plan_admission
from spendguard.manage.routing import lane_balance
from spendguard.manage.routing import route_utility
from spendguard.analyze.treasury import lane_quota_cost
from spendguard.analyze.learning import lane_bandit
from spendguard.analyze.measurement import reliability
from spendguard.store.call_corpus import calls
from spendguard.store.reference_data import reference_data_accessors

spendguard.require()

FIRST_LANE = "gemini"
SECOND_LANE = "zai-coding"
NAMED_VENDOR = "codex"
PLAN_CAP_TOKENS = 1_000_000
LOW_AVAILABILITY_PERCENT = 10.0
AMPLE_AVAILABILITY_PERCENT = 100.0
PROJECTED_CALL_TOKENS = 10_000
TEST_INTENT = "test:delegate-plan-share"
TEST_TASK = "Classify this independent task."
ORIGINAL_MODEL = "openai:fixture-original"
PRIMARY_LANE_TIMEOUT_S = 30
LANE_MODELS = {FIRST_LANE: "fixture-first", SECOND_LANE: "fixture-second", NAMED_VENDOR: "fixture-vendor"}
HEADROOM_ROWS = [
    {"lane": FIRST_LANE, "known": True, "remaining_pct": LOW_AVAILABILITY_PERCENT, "buckets": []},
    {"lane": SECOND_LANE, "known": True, "remaining_pct": AMPLE_AVAILABILITY_PERCENT, "buckets": []},
]
TOKEN_COSTS = {
    lane: {"tokens_per_call": PROJECTED_CALL_TOKENS, "samples": lane_quota_cost.MIN_SAMPLES_FOR_MEASURED,
           "basis": "measured"}
    for lane in (FIRST_LANE, SECOND_LANE)
}


def plan_share_fixture_economics(headroom_rows=None):
    return [{"lane": row["lane"], "binding": {
        "cap": PLAN_CAP_TOKENS * row["remaining_pct"] / AMPLE_AVAILABILITY_PERCENT,
        "eff_usd_per_tok": None}}
            for row in headroom_rows or []]


def plan_share_fixture_config(original, section, key, default=None):
    if (section, key) == ("advisor", "lane_models"):
        return LANE_MODELS
    if (section, key) == ("advisor", "delegate_lanes"):
        return [FIRST_LANE, SECOND_LANE]
    if (section, key) == ("advisor", "lane_bandit"):
        return False
    return original(section, key, default)


def plan_share_fixture_adapter(sent, answer_lanes, headroom_rows=HEADROOM_ROWS):
    def answer(model, task, **kwargs):
        base_model = model.rsplit(":", 1)[-1]
        lane = next((name for name in (FIRST_LANE, SECOND_LANE)
                     if LANE_MODELS[name] == base_model), None)
        assert lane is not None, model
        lane_quota_cost.enforce_single_call_plan_fraction(
            lane, PROJECTED_CALL_TOKENS, headroom_rows=headroom_rows, token_costs=TOKEN_COSTS)
        sent.append(lane)
        if lane not in answer_lanes:
            return {"text": None, "error": "fixture transport failure", "cost": None}
        if kwargs.get("schema") is not None:
            payload = {"route": delegate_router.DELEGATE_ROUTE_CODEX, "provider": NAMED_VENDOR,
                       "self_contained": True, "why": "self-contained fixture task"}
            return {"text": json.dumps(payload), "cost": 0.0, "executor": lane}
        return {"text": f"answer from {lane}", "cost": 0.0, "executor": lane}
    return answer


def test_first_lane_share_refusal_advances_without_transport():
    sent = []
    with patch.object(adapters, "call", side_effect=plan_share_fixture_adapter(sent, {SECOND_LANE})):
        result = lane_balance.delegate(TEST_TASK, intent=TEST_INTENT)
    assert result["lane"] == SECOND_LANE and sent == [SECOND_LANE], result
    assert result["failures"][0]["lane"] == FIRST_LANE, result
    assert result["failures"][0]["share_refusal"] is True, result
    assert "above" in result["failures"][0]["error"], result


def test_every_lane_share_refusal_names_each_reason():
    sent = []
    rows = [{**row, "remaining_pct": LOW_AVAILABILITY_PERCENT} for row in HEADROOM_ROWS]
    with patch.object(adapters, "call", side_effect=plan_share_fixture_adapter(sent, set(), rows)):
        result = lane_balance.delegate(TEST_TASK, intent=TEST_INTENT)
    assert result["error"].startswith("no viable delegation lane answered"), result
    assert all(lane in result["error"] for lane in (FIRST_LANE, SECOND_LANE)), result
    assert len(result["failures"]) == 2 and all(row["share_refusal"] for row in result["failures"]), result
    assert sent == [], sent


def test_confined_lane_preserves_guard_message():
    sent = []
    with patch.object(adapters, "call", side_effect=plan_share_fixture_adapter(sent, set())):
        try:
            lane_balance.delegate(TEST_TASK, lanes=[FIRST_LANE], intent=TEST_INTENT)
        except lane_quota_cost.PlanQuotaRefusal as refusal:
            expected = None
            try:
                lane_quota_cost.enforce_single_call_plan_fraction(
                    FIRST_LANE, PROJECTED_CALL_TOKENS, headroom_rows=HEADROOM_ROWS, token_costs=TOKEN_COSTS)
            except lane_quota_cost.PlanQuotaRefusal as direct:
                expected = str(direct)
            assert str(refusal) == expected
        else:
            raise AssertionError("single-lane plan-share refusal was swallowed")
    assert sent == [], sent


def test_classifier_honors_vendor_after_first_lane_refusal():
    sent = []
    with patch.object(adapters, "call", side_effect=plan_share_fixture_adapter(sent, {SECOND_LANE})), \
         patch.object(config, "read_json_cache_entry", return_value=None), \
         patch.object(delegate_router, "_write_cached_delegate_verdict"):
        result = delegate_router.classify_task(TEST_TASK, provider=NAMED_VENDOR)
    assert result["provider"] == NAMED_VENDOR and result["classifier_lane"] == SECOND_LANE, result
    assert sent == [SECOND_LANE], sent


def test_share_refusal_does_not_record_provider_fault():
    sent = []
    with patch.object(adapters, "call", side_effect=plan_share_fixture_adapter(sent, {SECOND_LANE})), \
         patch.object(lane_bandit, "record_trial") as trial, \
         patch.object(reliability, "note_lane_down") as failure, \
         patch.object(resource_state, "cool") as cooldown:
        result = lane_balance.delegate(TEST_TASK, intent=TEST_INTENT)
    assert result["lane"] == SECOND_LANE
    trial.assert_not_called()
    failure.assert_not_called()
    cooldown.assert_not_called()


def test_bulk_call_tries_another_arm_after_share_refusal():
    sent = []
    arms = [(lane, LANE_MODELS[lane]) for lane in (FIRST_LANE, SECOND_LANE)]
    with patch.object(lane_balance, "_bulk_arms", return_value=arms), \
         patch.object(lane_quota_cost, "quota_preflight", return_value={"ok": True}), \
         patch.object(dispatch, "acquire", return_value=0.0), \
         patch.object(dispatch, "release"), \
         patch.object(adapters, "call", side_effect=plan_share_fixture_adapter(sent, {SECOND_LANE})):
        for refuse_billed in (False, True):
            sent.clear()
            result = lane_balance.bulk_delegate(
                [TEST_TASK], TEST_INTENT, lanes=[FIRST_LANE, SECOND_LANE], refuse_billed=refuse_billed)
            assert len(result) == 1 and result[0]["lane"] == SECOND_LANE, result
            assert sent == [SECOND_LANE], sent


def test_bandit_share_refusal_reaches_heuristic_lane_without_loss_trial():
    sent = []
    delegate_config = config._cfg_get

    def bandit_config(section, key, default=None):
        if (section, key) == ("advisor", "lane_bandit"):
            return True
        return delegate_config(section, key, default)

    with patch.object(config, "_cfg_get", side_effect=bandit_config), \
         patch.object(lane_bandit, "should_bakeoff", return_value=False), \
         patch.object(lane_bandit, "choose_arm", return_value=(FIRST_LANE, LANE_MODELS[FIRST_LANE])), \
         patch.object(lane_bandit, "record_trial") as trial, \
         patch.object(reference_data_accessors, "resolve_parse_use_name", side_effect=lambda name, lane: (name, None)), \
         patch.object(reference_data_accessors, "resolve_quirk", return_value={"style": "suffix"}), \
         patch.object(adapters, "call", side_effect=plan_share_fixture_adapter(sent, {SECOND_LANE})):
        result = lane_balance.delegate(TEST_TASK, intent=TEST_INTENT)
    assert result["lane"] == SECOND_LANE and sent == [SECOND_LANE], result
    assert result["failures"][0]["share_refusal"] is True, result
    trial.assert_not_called()


def test_proactive_substitute_tries_next_approved_lane():
    sent = []
    approved = [f"gemini:{LANE_MODELS[FIRST_LANE]}", f"zai:{LANE_MODELS[SECOND_LANE]}"]

    def choose_substitute(intent, model, reactive=False, excluded=None, prompt=None, system=None):
        assert prompt == TEST_TASK
        remaining = [candidate for candidate in approved if candidate not in (excluded or ())]
        return (remaining[0], "approved fixture substitute") if remaining else (None, "no substitute remains")

    with patch.object(lane_balance, "route_decision", side_effect=choose_substitute), \
         patch.object(adapters, "call", side_effect=plan_share_fixture_adapter(sent, {SECOND_LANE})), \
         patch.object(adapters, "_lane_model_cool") as cooldown, \
         calls.context(intent=TEST_INTENT):
        result = adapters._call_guarded(ORIGINAL_MODEL, TEST_TASK)
    assert result["text"] == f"answer from {SECOND_LANE}" and sent == [SECOND_LANE], result
    cooldown.assert_not_called()


class PlanSharePrimaryLaneTransport:
    TIMEOUT_S = PRIMARY_LANE_TIMEOUT_S

    @staticmethod
    def run_prompt(prompt, **kwargs):
        return {"text": None, "error": "fixture primary lane miss"}


def test_reactive_free_substitute_tries_next_lane():
    sent = []
    approved = [f"gemini:{LANE_MODELS[FIRST_LANE]}", f"zai:{LANE_MODELS[SECOND_LANE]}"]
    with patch.object(adapters, "_lane_for", side_effect=lambda provider:
                      (NAMED_VENDOR, PlanSharePrimaryLaneTransport) if provider == "openai" else None), \
         patch.object(adapters, "_authoritative_lane_auth_status", return_value={"authed": True, "causes": []}), \
         patch.object(lane_balance, "quality_equivalent_free_substitutes", return_value=approved), \
         patch.object(admission_accessors, "resolve__ready", return_value=True), \
         patch.object(adapters, "call", side_effect=plan_share_fixture_adapter(sent, {SECOND_LANE})), \
         calls.context(intent=TEST_INTENT):
        result = adapters._call_once(
            ORIGINAL_MODEL, TEST_TASK, max_tokens=PROJECTED_CALL_TOKENS, no_metered_fallback=True)
    assert result["text"] == f"answer from {SECOND_LANE}" and sent == [SECOND_LANE], result


def test_plan_admission_redirect_skips_share_refused_lane():
    substitutes = [f"gemini:{LANE_MODELS[FIRST_LANE]}", f"zai:{LANE_MODELS[SECOND_LANE]}"]
    with patch.object(plan_admission, "lane_risk", return_value={"at_risk": True, "capped": True}), \
         patch.object(plan_admission, "_ready", return_value=True), \
         patch.object(reference_data_accessors, "resolve_lanes", return_value=[FIRST_LANE, SECOND_LANE]), \
         patch.object(lane_balance, "substitutes_for", return_value=substitutes), \
         patch.object(route_utility, "rank_lanes", side_effect=lambda rows: [
             {**row, "available": True} for row in rows]), \
         patch.object(lane_quota_cost, "measured_lane_token_cost", return_value=TOKEN_COSTS), \
         patch.object(lane_quota_cost._platform_accessors, "resolve_lane_headroom", return_value=HEADROOM_ROWS):
        result = plan_admission.decide(ORIGINAL_MODEL, TEST_INTENT)
    assert result["model"] == substitutes[1], result
    assert result["share_failures"][0]["lane"] == FIRST_LANE, result


if __name__ == "__main__":
    original_config = config._cfg_get
    with patch.object(config, "_cfg_get", side_effect=lambda section, key, default=None:
                      plan_share_fixture_config(original_config, section, key, default)), \
         patch.object(lane_balance, "lane_utilization", return_value={"lanes": []}), \
         patch.object(lane_quota_cost.lane_economics, "economics", side_effect=plan_share_fixture_economics):
        cases = (test_first_lane_share_refusal_advances_without_transport,
                 test_every_lane_share_refusal_names_each_reason,
                 test_confined_lane_preserves_guard_message,
                 test_classifier_honors_vendor_after_first_lane_refusal,
                 test_share_refusal_does_not_record_provider_fault,
                 test_bulk_call_tries_another_arm_after_share_refusal,
                 test_bandit_share_refusal_reaches_heuristic_lane_without_loss_trial,
                 test_proactive_substitute_tries_next_approved_lane,
                 test_reactive_free_substitute_tries_next_lane,
                 test_plan_admission_redirect_skips_share_refused_lane)
        failures = []
        for case in cases:
            try:
                case()
            except Exception as error:
                failures.append(f"{case.__name__}: {type(error).__name__}: {error}")
        if failures:
            raise AssertionError("\n".join(failures))
