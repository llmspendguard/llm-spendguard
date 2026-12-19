"""A deadline records an attempt without replacing actual health evidence."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-deadline-preserves-")

from spendguard import reliability

CLIPPED_PROBE_TIMEOUT_S = 100
CLIPPED_SWEEP_DEADLINE_S = 5


def test_deadline_preserves_metered_measurement_and_alert():
    provider = "deadline-fixture-provider"
    healthy = {"lanes": {}, "metered": {provider: {"reachable": True}}}
    aborted = {"lanes": {}, "metered": {provider: {"reachable": False, "reason": "overall deadline exceeded"}}}
    reliability._persist_health(healthy, None)
    db = reliability._health_db()
    before = db.execute("SELECT reachable, ts FROM lane_health WHERE resource=?", (provider,)).fetchone()
    reliability._persist_health(aborted, None)
    after = db.execute("SELECT reachable, ts FROM lane_health WHERE resource=?", (provider,)).fetchone()
    assert after == before
    assert reliability.metered_key_ok(provider) is True
    alert = reliability.health_alert()
    assert provider in alert and "not measured (deadline)" in alert
    assert "last reported healthy" in alert and "old" in alert
    reliability._persist_health(healthy, None)
    assert provider not in (reliability.health_alert() or "")


def test_deadline_with_failure_and_no_prior_measurement():
    from unittest.mock import patch
    failed, unknown = "deadline-failed-provider", "deadline-unknown-provider"
    reliability._persist_health({"lanes": {}, "metered": {failed: {"reachable": False, "reason": "authentication failed"}}}, None)
    db = reliability._health_db()
    before = db.execute("SELECT reachable, reason, ts FROM lane_health WHERE resource=?", (failed,)).fetchone()
    reliability._persist_health({"lanes": {}, "metered": {name: {"reachable": False, "reason": "overall deadline exceeded"}
                                                        for name in (failed, unknown)}}, None)
    assert db.execute("SELECT reachable, reason, ts FROM lane_health WHERE resource=?", (failed,)).fetchone() == before
    assert reliability.metered_key_ok(failed) is False
    assert reliability.metered_key_ok(unknown) is None
    with patch.object(reliability, "health_reds", return_value=[]):
        alert = reliability.health_alert()
    assert f"{failed}: not measured (deadline); last reported unreachable" in alert
    assert f"{unknown}: not measured (deadline)" in alert


def test_deadline_sweep_displays_and_persists_prior_evidence_in_both_modes():
    import contextlib
    import io
    import json
    from unittest.mock import patch
    lane = "deadline-cli-lane"
    reliability._persist_health({"lanes": {lane: {"reachable": True}}, "metered": {}}, None)
    estimate = {"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}
    def aborted():
        return {"lanes": {lane: {"reachable": False, "reason": "overall deadline exceeded"}}, "metered": {}, "partial": True}
    for json_mode in (False, True):
        output = io.StringIO()
        with patch.object(reliability, "sweep", return_value=aborted()), \
             patch.object(reliability, "sweep_estimate", return_value=estimate), \
             contextlib.redirect_stdout(output):
            assert reliability.main(["--run"] + (["--json"] if json_mode else [])) != 0
        if json_mode:
            previous = json.loads(output.getvalue())["lanes"][lane]["last_measurement"]
            assert previous["reachable"] and previous["ts"] and previous["age_hours"] >= 0
        else:
            assert "not measured (deadline); last reported healthy" in output.getvalue()
            assert "old" in output.getvalue()
        assert "not measured (deadline); last reported healthy" in reliability.health_alert()


if __name__ == "__main__":
    test_deadline_preserves_metered_measurement_and_alert()
    test_deadline_with_failure_and_no_prior_measurement()
    test_deadline_sweep_displays_and_persists_prior_evidence_in_both_modes()


def test_clipped_probe_timeout_preserves_previous_health():
    import time
    from unittest.mock import patch
    provider, lane = "clipped-provider", "clipped-lane"
    reliability._persist_health({"lanes": {}, "metered": {provider: {"reachable": True}}})
    db = reliability._health_db()
    before = db.execute("SELECT reachable, ts FROM lane_health WHERE resource=?", (provider,)).fetchone()
    def timeout_probe(prov, mid, timeout_s):
        return prov, {"model": mid, "reachable": False, "reason": "probe timed out", "timed_out": True}
    with patch.object(reliability, "plan", return_value={"lanes": [(lane, None)], "metered": [(provider, "fixture")]}), \
         patch.object(reliability, "_probe_metered_one", side_effect=timeout_probe), \
         patch("spendguard.platform.platform_accessors.resolve_register_consumer"), \
         patch("spendguard.platform.platform_accessors.resolve_probe", return_value=[{"lane": lane, "ok": True}]):
        result = reliability.sweep(run=True, timeout_s=CLIPPED_PROBE_TIMEOUT_S,
                                   deadline=time.monotonic() + CLIPPED_SWEEP_DEADLINE_S)
    assert result["partial"]
    assert result["metered"][provider]["reason"] == "overall deadline exceeded"
    reliability._attach_deadline_prior_results(result)
    assert result["metered"][provider]["last_measurement"]["ts"] == before[1]
    reliability._persist_health(result)
    assert db.execute("SELECT reachable, ts FROM lane_health WHERE resource=?", (provider,)).fetchone() == before


if __name__ == "__main__":
    test_clipped_probe_timeout_preserves_previous_health()


def test_lane_clipped_timeout_and_full_budget_timeout_are_distinct():
    import time
    from unittest.mock import patch
    lane = "clipped-lane-result"
    reliability._persist_health({"lanes": {lane: {"reachable": True}}, "metered": {}})
    db = reliability._health_db()
    before = db.execute("SELECT reachable, ts FROM lane_health WHERE resource=?", (lane,)).fetchone()
    plan = {"lanes": [(lane, None)], "metered": []}
    def run_probe(clipped):
        row = {"lane": lane, "ok": False, "error": "probe timed out", "timed_out": True, "timeout_clipped": clipped}
        with patch.object(reliability, "plan", return_value=plan), \
             patch("spendguard.platform.platform_accessors.resolve_probe", return_value=[row]):
            return reliability.sweep(run=True, deadline=time.monotonic() + CLIPPED_SWEEP_DEADLINE_S)
    clipped = run_probe(True)
    assert clipped["partial"] and clipped["lanes"][lane]["reason"] == "overall deadline exceeded"
    reliability._persist_health(clipped)
    assert db.execute("SELECT reachable, ts FROM lane_health WHERE resource=?", (lane,)).fetchone() == before
    full = run_probe(False)
    assert full["lanes"][lane]["reason"] == "probe timed out"
    reliability._persist_health(full)
    assert db.execute("SELECT reachable FROM lane_health WHERE resource=?", (lane,)).fetchone()[0] == 0


if __name__ == "__main__":
    test_lane_clipped_timeout_and_full_budget_timeout_are_distinct()
