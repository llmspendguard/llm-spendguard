"""Guards for PROMPT-metered lane economics (e.g. the z.ai Coding Plan) and the self-use reserve that protects a
stops-dead prompt budget. These lock the properties that make #2 correct:

  1. a lane is prompt-metered IFF it has a declared prompt budget (structural, no meter-type flag to interpret);
  2. its economics are computed in the NATIVE unit — prompts/window, $/prompt exact, $/token from MEASURED
     tokens/prompt — and consumption is spendguard's own (flagged visible_only);
  3. once spendguard's own consumption reaches the self-use cap, the lane is RESERVED, and the router drops it from
     discretionary routing so the rest of the budget is left for real coding.
"""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-economics-prompts-")

from _private_module_time import private_module_time

from spendguard import lane_economics as le
from spendguard.platform import lanes


def _cfg(monkeypatch, budget=None, selfuse=0.25, fee=80.0):
    """Point the config-backed readers at test values without touching the real config file."""
    budgets = {"zai-coding": budget} if budget else {}
    def fake(section, key, default=None):
        if section == "subscription" and key == "lane_prompt_budget":
            return budgets
        if section == "advisor" and key == "prompt_lane_selfuse_cap_frac":
            return selfuse
        return default
    monkeypatch.setattr(le.config, "_cfg_get", fake)


def _fix_economics_clock(monkeypatch, now):
    """The economics decision and the headroom snapshot it reads must agree on the time."""
    for module in (le, lanes):
        monkeypatch.setattr(module, "time", private_module_time(module, time=lambda: now))


def test_prompt_metered_lane_detected_only_via_budget(monkeypatch):
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7})
    assert le._prompt_metered_lanes() == ["zai-coding"]
    assert le._prompt_budget("zai-coding") == {"prompts": 2000, "window_days": 7.0}
    assert le._prompt_budget("codex") is None            # no budget declared → not prompt-metered


def test_malformed_budget_is_not_prompt_metered(monkeypatch):
    _cfg(monkeypatch, budget={"prompts": 2000})           # missing window_days → rejected
    assert le._prompt_metered_lanes() == []
    assert le._prompt_budget("zai-coding") is None


def test_prompt_economics_native_unit_and_dollar_math(monkeypatch):
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, fee=80.0)
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 400)     # spendguard sent 400 this window
    monkeypatch.setattr(le, "_tokens_per_prompt", lambda lane: 20000.0)    # measured 20k tok/prompt
    e = le.prompt_economics("zai-coding", 80.0)
    assert e["meter"] == "prompts" and e["visible_only"] is True
    assert e["budget_prompts"] == 2000 and e["remaining_prompts"] == 1600
    # $/prompt = fee * (7/30) / 2000
    assert abs(e["usd_per_prompt"] - (80.0 * 7.0 / 30.0) / 2000) < 1e-9
    # $/token = $/prompt / tokens_per_prompt
    assert abs(e["usd_per_tok"] - e["usd_per_prompt"] / 20000.0) < 1e-15


def test_selfuse_cap_reserves_the_lane(monkeypatch):
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.25)
    monkeypatch.setattr(le, "_tokens_per_prompt", lambda lane: 1000.0)
    # under the cap (0.25 * 2000 = 500): not reserved
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 499)
    assert le.prompt_economics("zai-coding", 80.0)["reserved"] is False
    assert le.prompt_lane_reserved("zai-coding") is False
    # at/over the cap: reserved
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 500)
    assert le.prompt_economics("zai-coding", 80.0)["reserved"] is True
    assert le.prompt_lane_reserved("zai-coding") is True


def test_reserve_never_applies_to_token_metered_lane(monkeypatch):
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7})
    # a lane with no declared prompt budget is never reserved, regardless of its call volume
    assert le.prompt_lane_reserved("agy") is False
    assert le.prompt_lane_reserved("claude-code") is False


def test_fresh_provider_headroom_overrides_declared_count(monkeypatch):
    import time
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    monkeypatch.setattr(le.config, "load_state", lambda name, default=None: {
        "asof": time.time(), "rows": [{"lane": "zai-coding", "known": True,
                                      "remaining_pct": 93, "reset_ts": time.time() + 3600}]})
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 2500)
    monkeypatch.setattr(le, "_tokens_per_prompt", lambda lane: None)
    assert le.prompt_lane_reserved("zai-coding") is False
    assert le.prompt_economics("zai-coding", 0)["reservation_basis"] == "provider"


def test_provider_reading_usable_until_maximum_age(monkeypatch):
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    now = 200000.0
    _fix_economics_clock(monkeypatch, now)
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 2500)
    for age in (31 * 60, 59 * 60, 2 * 3600):
        snapshot = {"asof": now - age, "rows": [{"lane": "zai-coding", "known": True,
                    "remaining_pct": 92, "reset_ts": now + 3600}]}
        monkeypatch.setattr(le.config, "load_state", lambda name, default=None, snapshot=snapshot: snapshot)
        assert le.prompt_lane_reserved("zai-coding") is False, age


def test_provider_reading_too_old_explains_declared_fallback(monkeypatch):
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    now = 200000.0
    _fix_economics_clock(monkeypatch, now)
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 2500)
    snapshot = {"asof": now - 4 * 3600, "rows": [{"lane": "zai-coding", "known": True,
                "remaining_pct": 92, "reset_ts": now + 3600}]}
    monkeypatch.setattr(le.config, "load_state", lambda name, default=None: snapshot)
    assert le.prompt_lane_reserved("zai-coding") is True
    explanation = le.prompt_reservation_explanation("zai-coding")
    assert "too old" in explanation and "4" in explanation and "hour" in explanation


def test_expired_provider_reset_is_never_used(monkeypatch):
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    now = 200000.0
    _fix_economics_clock(monkeypatch, now)
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 2500)
    for age in (0, 31 * 60, 2 * 3600, 4 * 3600):
        snapshot = {"asof": now - age, "rows": [{"lane": "zai-coding", "known": True,
                    "remaining_pct": 92, "reset_ts": now - 1}]}
        monkeypatch.setattr(le.config, "load_state", lambda name, default=None, snapshot=snapshot: snapshot)
        assert le.prompt_economics("zai-coding", 0)["reservation_basis"] == "declared_count"


def test_invalid_provider_maximum_age_uses_default(monkeypatch):
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    original_get = le.config._cfg_get
    now = 200000.0
    _fix_economics_clock(monkeypatch, now)
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 2500)
    snapshot = {"asof": now - 2 * 3600, "rows": [{"lane": "zai-coding", "known": True,
                "remaining_pct": 92, "reset_ts": now + 3600}]}
    monkeypatch.setattr(le.config, "load_state", lambda name, default=None: snapshot)
    for value in (None, "bad", 0, -1, float("nan"), float("inf"), float("-inf"), True):
        monkeypatch.setattr(le.config, "_cfg_get", lambda section, key, default=None, value=value:
                            value if (section, key) == ("lanes", "headroom_max_usable_age_hours")
                            else original_get(section, key, default))
        assert le.prompt_lane_reserved("zai-coding") is False, value
    monkeypatch.setattr(le.config, "_cfg_get", lambda section, key, default=None:
                        1 if (section, key) == ("lanes", "headroom_max_usable_age_hours")
                        else original_get(section, key, default))
    assert le.prompt_lane_reserved("zai-coding") is True


def test_provider_reservation_uses_snapshot_without_fetch_or_count(monkeypatch):
    import time
    from spendguard.platform import lanes

    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    now = time.time()
    snapshot = {"asof": now, "rows": [{"lane": "zai-coding", "known": True,
                                      "remaining_pct": 5, "reset_ts": now + 3600}]}
    monkeypatch.setattr(le.config, "load_state", lambda name, default=None: snapshot)
    def unexpected(*args, **kwargs):
        raise AssertionError("reservation must not fetch or scan the ledger")
    monkeypatch.setattr(lanes, "_lane_mods", unexpected)
    monkeypatch.setattr(le, "_prompts_consumed", unexpected)
    assert le.prompt_lane_reserved("zai-coding") is True
    snapshot["rows"][0]["remaining_pct"] = 93
    assert le.prompt_lane_reserved("zai-coding") is False


def test_unusable_provider_headroom_falls_back_to_declared_count(monkeypatch):
    import time

    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    now = time.time()
    good_row = {"lane": "zai-coding", "known": True, "remaining_pct": 93,
                "reset_ts": now + 3600}
    snapshots = [
        {"asof": now - 86400, "rows": [good_row]},
        {"asof": now, "rows": [dict(good_row, reset_ts=now - 1)]},
        {"asof": now, "rows": [dict(good_row, known=False)]},
        {"asof": now, "rows": [dict(good_row, remaining_pct="invalid")]},
        {"asof": now, "rows": [dict(good_row, remaining_pct=float("nan"))]},
        {"asof": "invalid", "rows": [good_row]},
        {"asof": now, "rows": [None]},
    ]
    for snapshot in snapshots:
        monkeypatch.setattr(le.config, "load_state", lambda name, default=None, snapshot=snapshot: snapshot)
        monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 2000)
        assert le.prompt_lane_reserved("zai-coding") is True, snapshot
        monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 1)
        assert le.prompt_lane_reserved("zai-coding") is False, snapshot


def test_estimate_fan_accepts_fresh_provider_headroom(monkeypatch):
    import time
    from spendguard import lane_balance

    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    now = time.time()
    snapshot = {"asof": now, "rows": [{"lane": "zai-coding", "known": True,
                                      "remaining_pct": 93, "reset_ts": now + 3600}]}
    monkeypatch.setattr(le.config, "load_state", lambda name, default=None: snapshot)
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 2500)
    monkeypatch.setattr(lane_balance, "_bulk_arms", lambda intent, lanes=None: [("zai-coding", "model")])
    result = lane_balance.estimate_fan([], "test-intent")
    assert result["viable"] is True
    assert result["lanes"] == ["zai-coding"]


def test_fan_reserved_refusals_explain_provider_basis(monkeypatch):
    import time
    from spendguard import lane_balance

    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    now = time.time()
    snapshot = {"asof": now, "rows": [{"lane": "zai-coding", "known": True,
                                      "remaining_pct": 5, "reset_ts": now + 3600}]}
    monkeypatch.setattr(le.config, "load_state", lambda name, default=None: snapshot)
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 2000)
    monkeypatch.setattr(lane_balance, "_bulk_arms", lambda intent, lanes=None: [("zai-coding", "model")])
    estimate = lane_balance.estimate_fan(["task"], "test-intent")
    rows = lane_balance.bulk_delegate(["task"], "test-intent", force=True)
    assert estimate["reason"] == rows[0]["reason"] == "all_lanes_reserved"
    for message in (estimate["note"], rows[0]["error"]):
        assert "zai-coding" in message and "provider" in message.lower()
        assert "5" in message and "90" in message
        assert "advisor.prompt_lane_selfuse_cap_frac" in message


def test_fan_reserved_refusals_explain_declared_count(monkeypatch):
    from spendguard import lane_balance

    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    monkeypatch.setattr(le.config, "load_state", lambda name, default=None: {})
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 1900)
    monkeypatch.setattr(lane_balance, "_bulk_arms", lambda intent, lanes=None: [("zai-coding", "model")])
    estimate = lane_balance.estimate_fan(["task"], "test-intent")
    rows = lane_balance.bulk_delegate(["task"], "test-intent", force=True)
    assert estimate["reason"] == rows[0]["reason"] == "all_lanes_reserved"
    for message in (estimate["note"], rows[0]["error"]):
        assert "declared count" in message.lower() and "1900" in message and "2000" in message
        assert "advisor.prompt_lane_selfuse_cap_frac" in message


def test_undeclared_tier_names_each_lane_and_configured_model(monkeypatch):
    from spendguard import lane_balance

    models = {"lane-a": "model-a", "lane-b": "model-b"}
    monkeypatch.setattr(le.config, "_cfg_get", lambda section, key, default=None:
                        models if (section, key) == ("advisor", "lane_models") else default)
    monkeypatch.setattr(lane_balance, "_lane_gate_effective_pool", lambda lanes: list(models))
    monkeypatch.setattr(lane_balance._reference_data_accessors, "resolve_lane_model_for_tier",
                        lambda lane, tier: None)
    estimate = lane_balance.estimate_fan(["task"], "test-intent", tier="test-tier")
    rows = lane_balance.bulk_delegate(["task"], "test-intent", tier="test-tier", force=True)
    assert estimate["reason"] == rows[0]["reason"] == "tier_undeclared"
    for message in (estimate["note"], rows[0]["error"]):
        for lane, model in models.items():
            assert lane in message and model in message
        assert "advisor.tiers" in message and "advisor.lane_models" in message


def test_economics_appends_prompt_row(monkeypatch):
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7})
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 100)
    monkeypatch.setattr(le, "_tokens_per_prompt", lambda lane: 5000.0)
    monkeypatch.setattr(le, "_plan_total_fee", lambda: (80.0, False))
    # zai-coding present in headroom as a no-token-gauge lane; economics() must still give it a prompt row
    rows = [{"lane": "zai-coding", "provider": "zai", "known": False, "remaining_pct": None, "buckets": []}]
    out = le.economics(headroom_rows=rows, fee_by_lane={"zai-coding": 80.0})
    zai = [e for e in out if e["lane"] == "zai-coding"]
    assert len(zai) == 1 and zai[0]["meter"] == "prompts" and zai[0]["remaining_prompts"] == 1900


def test_reservation_keeps_unexpired_quota_windows(monkeypatch):
    from spendguard.platform import lanes
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    now = 200000.0
    _fix_economics_clock(monkeypatch, now)
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 1)
    buckets = [{"bucket": "short", "remaining_pct": 1, "reset_ts": now - 1},
               {"bucket": "long", "remaining_pct": 5, "reset_ts": now + 3600},
               {"bucket": "other", "remaining_pct": 30, "reset_ts": now + 3600}]
    snapshot = {"asof": now, "rows": [{"lane": "zai-coding", "known": True,
                "remaining_pct": 1, "reset_ts": now - 1, "buckets": buckets}]}
    monkeypatch.setattr(le.config, "load_state", lambda name, default=None: snapshot)
    assert le.prompt_lane_reserved("zai-coding") is True
    row = lanes.lane_headroom(do_fetch=False)[0]
    assert row["known"] is True and row["remaining_pct"] == 5


def test_malformed_provider_values_use_declared_count_and_explain(monkeypatch):
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    now = 200000.0
    _fix_economics_clock(monkeypatch, now)
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 2000)
    failures = []
    for field, value in (("remaining_pct", 10 ** 1000), ("remaining_pct", True),
                         ("reset_ts", 10 ** 1000), ("asof", 10 ** 1000)):
        row = {"lane": "zai-coding", "known": True, "remaining_pct": 93, "reset_ts": now + 3600}
        snapshot = {"asof": now, "rows": [row]}
        (snapshot if field == "asof" else row)[field] = value
        monkeypatch.setattr(le.config, "load_state", lambda name, default=None, snapshot=snapshot: snapshot)
        try:
            reserved = le.prompt_lane_reserved("zai-coding")
            explanation = le.prompt_reservation_explanation("zai-coding").lower()
            if reserved is not True or "declared" not in explanation:
                failures.append((field, type(value).__name__, reserved, explanation))
        except Exception as error:
            failures.append((field, type(value).__name__, type(error).__name__))
    assert not failures, failures


def test_unreadable_provider_snapshot_uses_declared_count(monkeypatch):
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 2000)
    def unreadable(name, default=None):
        raise OSError("snapshot unavailable")
    monkeypatch.setattr(le.config, "load_state", unreadable)
    assert le.prompt_lane_reserved("zai-coding") is True
    explanation = le.prompt_reservation_explanation("zai-coding").lower()
    assert "declared" in explanation and "snapshot unavailable" in explanation


def test_snapshot_max_age_boundary_shared_with_cached_headroom(monkeypatch):
    from spendguard.platform import lanes
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    now = 200000.0
    _fix_economics_clock(monkeypatch, now)
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 2000)
    original_get = le.config._cfg_get
    max_hours = 2
    monkeypatch.setattr(le.config, "_cfg_get", lambda section, key, default=None:
                        max_hours if (section, key) == ("lanes", "headroom_max_usable_age_hours")
                        else original_get(section, key, default))
    snapshot = {"asof": now - max_hours * 3600, "rows": [{"lane": "zai-coding", "known": True,
                "remaining_pct": 93, "reset_ts": now + 3600}]}
    monkeypatch.setattr(le.config, "load_state", lambda name, default=None: snapshot)
    assert le.prompt_lane_reserved("zai-coding") is False
    assert lanes.lane_headroom(do_fetch=False)[0]["known"] is True
    snapshot["asof"] -= 1
    assert le.prompt_lane_reserved("zai-coding") is True
    assert lanes.lane_headroom(do_fetch=False)[0]["known"] is False


def test_future_snapshot_triggers_refresh(monkeypatch):
    from spendguard.platform import lanes
    now = 200000.0
    monkeypatch.setattr(lanes, "time", private_module_time(lanes, time=lambda: now))
    monkeypatch.setattr(lanes.config, "load_state", lambda name, default=None:
                        {"asof": now + 1, "rows": [{"lane": "zai-coding"}]})
    monkeypatch.setattr(lanes, "headroom_refresh_hours", lambda: 1)
    calls = []
    monkeypatch.setattr(lanes, "lane_headroom", lambda do_fetch=True: calls.append(do_fetch) or [])
    assert lanes.refresh_headroom_if_stale().get("refreshed") is True
    assert calls == [True]


def test_admission_ignores_stale_and_expired_headroom(monkeypatch):
    from spendguard.manage.admission import plan_admission
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    now = 200000.0
    _fix_economics_clock(monkeypatch, now)
    monkeypatch.setattr(plan_admission, "_shed_set", lambda: set())
    snapshot = {"asof": now, "rows": [{"lane": "codex", "known": True,
                "remaining_pct": 0, "reset_ts": now + 3600}]}
    monkeypatch.setattr(le.config, "load_state", lambda name, default=None: snapshot)
    assert plan_admission.lane_risk("codex")["capped"] is True
    snapshot["rows"][0]["reset_ts"] = now - 1
    expired = plan_admission.lane_risk("codex")
    assert expired["known"] is False and expired["at_risk"] is False
    snapshot["rows"][0]["reset_ts"] = now + 3600
    snapshot["asof"] = now - 86400
    stale = plan_admission.lane_risk("codex")
    assert stale["known"] is False and stale["at_risk"] is False


def test_fan_reservation_reads_and_explains_once_per_lane(monkeypatch):
    from spendguard import lane_balance
    _cfg(monkeypatch, budget={"prompts": 2000, "window_days": 7}, selfuse=0.9)
    calls = []
    decisions, explanations = [], []
    original_decision = le._prompt_reservation_state
    original_explanation = le.prompt_reservation_explanation
    def count_decision(*args, **kwargs):
        decisions.append(args[0])
        return original_decision(*args, **kwargs)
    def count_explanation(*args, **kwargs):
        explanations.append(args[0])
        return original_explanation(*args, **kwargs)
    monkeypatch.setattr(le, "_prompt_reservation_state", count_decision)
    monkeypatch.setattr(le, "prompt_reservation_explanation", count_explanation)
    monkeypatch.setattr(le.config, "load_state", lambda name, default=None: calls.append(name) or {})
    monkeypatch.setattr(le, "_prompts_consumed", lambda lane, wd: 1900)
    monkeypatch.setattr(lane_balance, "_bulk_arms", lambda intent, lanes=None: [("zai-coding", "model")])
    rows = lane_balance.bulk_delegate(["first", "second", "third"], "test-intent", force=True)
    assert len(rows) == 3 and all(row["reason"] == "all_lanes_reserved" for row in rows)
    assert (len(calls), decisions, explanations) == (1, ["zai-coding"], ["zai-coding"])
    assert len({row["error"] for row in rows}) == 1


if __name__ == "__main__":
    import os as _os, sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    from _pytest_fixture_bridge import run_pytest_style
    _new_regressions = (
        test_fresh_provider_headroom_overrides_declared_count,
        test_provider_reading_usable_until_maximum_age,
        test_provider_reading_too_old_explains_declared_fallback,
        test_expired_provider_reset_is_never_used,
        test_invalid_provider_maximum_age_uses_default,
        test_provider_reservation_uses_snapshot_without_fetch_or_count,
        test_unusable_provider_headroom_falls_back_to_declared_count,
        test_estimate_fan_accepts_fresh_provider_headroom,
        test_fan_reserved_refusals_explain_provider_basis,
        test_fan_reserved_refusals_explain_declared_count,
        test_undeclared_tier_names_each_lane_and_configured_model,
        test_reservation_keeps_unexpired_quota_windows,
        test_malformed_provider_values_use_declared_count_and_explain,
        test_unreadable_provider_snapshot_uses_declared_count,
        test_snapshot_max_age_boundary_shared_with_cached_headroom,
        test_future_snapshot_triggers_refresh,
        test_admission_ignores_stale_and_expired_headroom,
        test_fan_reservation_reads_and_explains_once_per_lane,
    )
    _sys.exit(run_pytest_style(globals()))
