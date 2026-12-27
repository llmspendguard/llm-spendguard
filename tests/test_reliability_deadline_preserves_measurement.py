"""A deadline records an attempt without replacing actual health evidence."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-deadline-preserves-")
import threading
import time
import concurrent.futures
import queue
from contextlib import contextmanager
from unittest.mock import Mock, patch

from _private_module_time import private_module_time
from _runner_budget_calibration import scaled_test_hang_guard_seconds

from spendguard import reliability

CLIPPED_PROBE_TIMEOUT_S = 100
CLIPPED_SWEEP_DEADLINE_S = 5
BLOCKED_SWEEP_DEADLINE_S = 1
SETUP_SWEEP_DEADLINE_S = 1


@contextmanager
def reliability_sweep_setup_before_budget(frozen_at):
    real_wait = concurrent.futures.wait
    controlled_threading = Mock(wraps=threading)

    def await_completed_health_probes(futures, timeout):
        done, unfinished = real_wait(futures, timeout=scaled_test_hang_guard_seconds())
        assert not unfinished
        return done, unfinished

    class CompletedHealthSetupThread:
        def __init__(self, *args, target=None, kwargs=None, **options):
            self.target = target
            self.kwargs = kwargs or {}
            self.ident = None

        def start(self):
            self.target(**self.kwargs)

        def join(self, timeout=None):
            return None

        def is_alive(self):
            return False

    controlled_threading.Thread = CompletedHealthSetupThread
    with patch.object(reliability, "threading", controlled_threading), \
         patch.object(concurrent.futures, "wait", side_effect=await_completed_health_probes), \
         patch.object(reliability, "time", private_module_time(reliability, monotonic=lambda: frozen_at["now"])):
        yield


def test_async_setup_expiry_keeps_inflight_setup_out_of_result():
    entered = threading.Event()
    release = threading.Event()
    setup_finished = threading.Event()
    now = {"value": time.monotonic()}
    deadline = now["value"] + SETUP_SWEEP_DEADLINE_S

    def blocked_setup_plan():
        try:
            entered.set()
            assert release.wait(scaled_test_hang_guard_seconds())
            return {"lanes": [], "metered": []}
        finally:
            setup_finished.set()

    def observe_setup_wait(setup_queue, block=True, timeout=None):
        assert entered.wait(scaled_test_hang_guard_seconds())
        assert timeout is not None and 0 <= timeout <= SETUP_SWEEP_DEADLINE_S
        assert not release.is_set() and not setup_finished.is_set()
        now["value"] = deadline
        raise queue.Empty

    try:
        with patch.object(reliability, "plan", side_effect=blocked_setup_plan), \
             patch.object(queue.Queue, "get", side_effect=observe_setup_wait, autospec=True), \
             patch.object(reliability, "time", private_module_time(
                 reliability, monotonic=lambda: now["value"])):
            result = reliability.sweep(run=True, deadline=deadline)
        assert result["partial_reason"] == "warm-up deadline exceeded"
        assert result["estimate"] is None and not result["lanes"] and not result["metered"]
        assert not setup_finished.is_set()
    finally:
        release.set()
        assert setup_finished.wait(scaled_test_hang_guard_seconds())


def test_deadline_preserves_metered_measurement_and_alert():
    provider = "deadline-fixture-provider"
    healthy = {"lanes": {}, "metered": {provider: {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}}
    aborted = {"lanes": {}, "metered": {provider: {"reachable": False, "reason": "overall deadline exceeded", "causes": [{"kind": "unreviewed", "source": "fixture", "reason": "overall deadline exceeded"}]}}}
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
    reliability._persist_health({"lanes": {}, "metered": {failed: {"reachable": False, "reason": "authentication failed", "causes": [{"kind": "failure", "source": "fixture", "reason": "authentication failed"}]}}}, None)
    db = reliability._health_db()
    before = db.execute("SELECT reachable, reason, ts FROM lane_health WHERE resource=?", (failed,)).fetchone()
    reliability._persist_health({"lanes": {}, "metered": {name: {"reachable": False, "reason": "overall deadline exceeded", "causes": [{"kind": "unreviewed", "source": "fixture", "reason": "overall deadline exceeded"}]}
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
    reliability._persist_health({"lanes": {lane: {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}}, None)
    estimate = {"n_lanes": 1, "n_metered": 0, "metered_cost": 0, "rows": []}
    def aborted():
        return {"lanes": {lane: {"reachable": False, "reason": "overall deadline exceeded", "causes": [{"kind": "unreviewed", "source": "fixture", "reason": "overall deadline exceeded"}]}}, "metered": {}, "partial": True}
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


def test_early_clipped_metered_timeout_preserves_health():
    provider, lane = "clipped-provider", "clipped-lane"
    reliability._persist_health({"lanes": {}, "metered": {provider: {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}})
    db = reliability._health_db()
    def timeout_probe(prov, mid, timeout_s):
        return prov, {"model": mid, "reachable": False, "reason": "probe timed out", "timed_out": True}
    frozen_at = {"now": time.monotonic()}
    with reliability_sweep_setup_before_budget(frozen_at), \
         patch.object(reliability, "plan", return_value={"lanes": [(lane, None)], "metered": [(provider, "fixture")]}), \
         patch.object(reliability, "sweep_estimate", return_value={}), \
         patch.dict("sys.modules", {"anthropic": None, "openai": None}), \
         patch.object(reliability, "_probe_metered_one", side_effect=timeout_probe), \
         patch("spendguard.platform.platform_accessors.resolve_register_consumer"), \
         patch("spendguard.platform.platform_accessors.resolve_probe", return_value=[{"lane": lane, "ok": True}]):
        result = reliability.sweep(run=True, timeout_s=CLIPPED_PROBE_TIMEOUT_S,
                                   deadline=frozen_at["now"] + CLIPPED_SWEEP_DEADLINE_S)
    assert result["partial"]
    assert result["metered"][provider]["reason"] == "probe timed out"
    reliability._persist_health(result)
    assert db.execute("SELECT reachable FROM lane_health WHERE resource=?", (provider,)).fetchone()[0] == 1


if __name__ == "__main__":
    test_early_clipped_metered_timeout_preserves_health()


def test_lane_clipped_timeout_and_full_budget_timeout_are_distinct():
    lane = "clipped-lane-result"
    reliability._persist_health({"lanes": {lane: {"reachable": True, "causes": [{"kind": "ok", "source": "fixture", "reason": "probe succeeded"}]}}, "metered": {}})
    db = reliability._health_db()
    plan = {"lanes": [(lane, None)], "metered": []}
    def run_probe(clipped):
        frozen_at = {"now": time.monotonic()}
        row = {"lane": lane, "ok": False, "error": "probe timed out", "timed_out": True, "timeout_clipped": clipped,
               "causes": [{"kind": "unreviewed", "source": "lane", "reason": "probe timed out"}]}
        with reliability_sweep_setup_before_budget(frozen_at), \
             patch.object(reliability, "plan", return_value=plan), \
             patch.object(reliability, "sweep_estimate", return_value={}), \
             patch("spendguard.platform.platform_accessors.resolve_probe", return_value=[row]):
            return reliability.sweep(run=True, deadline=frozen_at["now"] + CLIPPED_SWEEP_DEADLINE_S)
    clipped = run_probe(True)
    assert clipped["partial"] and clipped["lanes"][lane]["reason"] == "probe timed out"
    reliability._persist_health(clipped)
    assert db.execute("SELECT reachable FROM lane_health WHERE resource=?", (lane,)).fetchone()[0] == 1
    full = run_probe(False)
    assert full["lanes"][lane]["reason"] == "probe timed out"
    reliability._persist_health(full)
    assert db.execute("SELECT reachable FROM lane_health WHERE resource=?", (lane,)).fetchone()[0] == 1


if __name__ == "__main__":
    test_lane_clipped_timeout_and_full_budget_timeout_are_distinct()


def test_scheduled_lane_timeout_classifies_actual_deadline_exhaustion():
    from unittest.mock import patch
    from spendguard.platform import lanes
    deadline = CLIPPED_SWEEP_DEADLINE_S
    row = {"lane": "fixture-lane", "ok": False, "timed_out": True, "error": "probe timed out"}
    with patch.object(lanes.config, "_cfg_get", return_value={}), \
         patch.object(lanes, "_run_lane_probe", side_effect=lambda *args: dict(row)), \
         patch.object(lanes, "time", private_module_time(
                 lanes, monotonic=Mock(side_effect=[0, deadline - 1, 0, deadline]))):
        early = lanes._scheduled_lane_probe(row["lane"], None, CLIPPED_PROBE_TIMEOUT_S, deadline)
        exhausted = lanes._scheduled_lane_probe(row["lane"], None, CLIPPED_PROBE_TIMEOUT_S, deadline)
    assert early["error"] == "probe timed out"
    assert exhausted["error"] == "overall deadline exceeded"


if __name__ == "__main__":
    test_scheduled_lane_timeout_classifies_actual_deadline_exhaustion()


def test_metered_probe_unfinished_at_deadline_is_unmeasured():
    import concurrent.futures
    provider = "deadline-unfinished-provider"
    release = threading.Event()
    finished = threading.Event()
    entered = threading.Event()
    frozen_at = {"now": time.monotonic()}
    deadline = frozen_at["now"] + BLOCKED_SWEEP_DEADLINE_S
    def blocked_probe(prov, mid, budget):
        try:
            entered.set()
            release.wait()
            return prov, {"model": mid, "reachable": False, "timed_out": True, "reason": "probe timed out"}
        finally:
            finished.set()
    def finish_wait_at_deadline(futures, timeout):
        assert entered.wait(scaled_test_hang_guard_seconds())
        frozen_at["now"] = deadline
        return set(), set(futures)
    try:
        with reliability_sweep_setup_before_budget(frozen_at), \
             patch.object(concurrent.futures, "wait", side_effect=finish_wait_at_deadline), \
             patch.object(reliability, "plan", return_value={"lanes": [], "metered": [(provider, "fixture")]}), \
             patch.dict("sys.modules", {"anthropic": None, "openai": None}), \
             patch.object(reliability, "sweep_estimate", return_value={}), \
             patch.object(reliability, "_probe_metered_one", side_effect=blocked_probe), \
             patch("spendguard.platform.platform_accessors.resolve_register_consumer"):
            result = reliability.sweep(run=True, timeout_s=CLIPPED_PROBE_TIMEOUT_S,
                                       deadline=deadline)
        assert result["partial"]
        assert result["metered"][provider]["reason"] == "overall deadline exceeded"
    finally:
        release.set()
        assert finished.wait(scaled_test_hang_guard_seconds())


if __name__ == "__main__":
    test_metered_probe_unfinished_at_deadline_is_unmeasured()


def test_missing_target_receipt_preserves_measured_failure():
    from unittest.mock import patch
    from spendguard import receipt
    provider = "missing-target-fixture-provider"
    reliability._persist_health({"lanes": {}, "metered": {provider: {"reachable": False, "reason": "measured failure", "causes": [{"kind": "failure", "source": "fixture", "reason": "measured failure"}]}}})
    db = reliability._health_db()
    before = db.execute("SELECT reachable, reason, ts FROM lane_health WHERE resource=?", (provider,)).fetchone()
    reliability._persist_health({"lanes": {}, "metered": {provider: {"reachable": False, "reason": "no probe target", "causes": [{"kind": "unreviewed", "source": "fixture", "reason": "no probe target"}]}}})
    with patch.object(reliability, "_metered_target", return_value=None):
        alert = receipt._lane_health_alert()
        assert provider in alert and "not measured (no probe target); last reported unreachable" in alert
        assert any(row["resource"] == provider and row["reason"] == "measured failure"
                   for row in reliability.health_reds())
        assert reliability._health_db().execute(
            "SELECT reachable, reason, ts FROM lane_health WHERE resource=?", (provider,)).fetchone() == before


if __name__ == "__main__":
    test_missing_target_receipt_preserves_measured_failure()


def test_completed_probe_timeouts_are_unreviewed_in_both_cli_modes():
    import contextlib
    import io
    import json
    from unittest.mock import patch
    lane, provider = "completed-timeout-lane", "completed-timeout-provider"
    plan = {"lanes": [(lane, None)], "metered": [(provider, "fixture")]}
    estimate = {"n_lanes": 1, "n_metered": 1, "metered_cost": 0, "rows": []}
    for failed_kind in ("lane", "metered"):
        lane_row = {"lane": lane, "ok": failed_kind != "lane",
                    "error": "probe timed out" if failed_kind == "lane" else None,
                    "timed_out": failed_kind == "lane"}
        provider_row = {"model": "fixture", "reachable": failed_kind != "metered",
                        "reason": "probe timed out" if failed_kind == "metered" else None,
                        "timed_out": failed_kind == "metered"}
        for source, row in (("lane", lane_row), ("metered", provider_row)):
            timed_out = row["timed_out"]
            row["causes"] = [{"kind": "unreviewed" if timed_out else "ok", "source": source,
                              "reason": "probe timed out" if timed_out else "probe succeeded"}]
        for json_mode in (False, True):
            output = io.StringIO()
            with patch.object(reliability, "plan", return_value=plan), \
                 patch.object(reliability, "sweep_estimate", return_value=estimate), \
                 patch.dict("sys.modules", {"anthropic": None, "openai": None}), \
                 patch.object(reliability, "_probe_metered_one", return_value=(provider, provider_row)), \
                 patch("spendguard.platform.platform_accessors.resolve_register_consumer"), \
                 patch("spendguard.platform.platform_accessors.resolve_probe", return_value=[lane_row]), \
                 contextlib.redirect_stdout(output):
                assert reliability.main(["--run"] + (["--json"] if json_mode else [])) == 1
            if json_mode:
                result = json.loads(output.getvalue())
                assert result["partial"]
                assert result["lanes"][lane]["reachable"] == (failed_kind != "lane")
                assert result["metered"][provider]["reachable"] == (failed_kind != "metered")
                failed = result["lanes"][lane] if failed_kind == "lane" else result["metered"][provider]
                assert failed["reason"] == "probe timed out"
            else:
                assert "probe timed out" in output.getvalue() and "UNREVIEWED" in output.getvalue()


if __name__ == "__main__":
    test_completed_probe_timeouts_are_unreviewed_in_both_cli_modes()


def test_clipped_metered_timeout_preserves_probe_cause():
    import concurrent.futures

    provider = "clipped-evidence-provider"
    real_wait = concurrent.futures.wait
    frozen_at = {"now": time.monotonic()}
    deadline = frozen_at["now"] + TEST_CLIPPED_EVIDENCE_DEADLINE_S

    def timed_out_probe(prov, mid, timeout_s):
        frozen_at["now"] = deadline + TEST_CLIPPED_EVIDENCE_MARGIN_S
        return prov, {"model": mid, "reachable": False, "timed_out": True, "reason": "distinct timeout evidence"}

    def wait_for_completed_probe(futures, timeout):
        done, unfinished = real_wait(futures, timeout=scaled_test_hang_guard_seconds())
        assert not unfinished
        return done, unfinished

    with reliability_sweep_setup_before_budget(frozen_at), \
         patch.object(reliability, "plan", return_value={"lanes": [], "metered": [(provider, "fixture")]}), \
         patch.object(reliability, "sweep_estimate", return_value={}), \
         patch.dict("sys.modules", {"anthropic": None, "openai": None}), \
         patch.object(reliability, "_probe_metered_one", side_effect=timed_out_probe), \
         patch("spendguard.platform.platform_accessors.resolve_register_consumer"), \
         patch("concurrent.futures.wait", side_effect=wait_for_completed_probe):
        result = reliability.sweep(run=True, timeout_s=CLIPPED_PROBE_TIMEOUT_S, deadline=deadline)
    assert result["outcome_reasons"] == ["distinct timeout evidence", "overall deadline exceeded"]


TEST_CLIPPED_EVIDENCE_DEADLINE_S = 1
TEST_CLIPPED_EVIDENCE_MARGIN_S = 0.05


if __name__ == "__main__":
    test_clipped_metered_timeout_preserves_probe_cause()


def test_changed_failure_discards_prior_remedy():
    lane = "remedy-current-reason-fixture"
    auth = {"lanes": {lane: {"reachable": False, "reason": "authentication failed", "causes": [{"kind": "failure", "source": "fixture", "reason": "authentication failed"}]}}, "metered": {}}
    failure = {"lanes": {lane: {"reachable": False, "reason": "service refused", "causes": [{"kind": "failure", "source": "fixture", "reason": "service refused"}]}}, "metered": {}}
    acts = [{"kind": "lane", "resource": lane, "fix": "log in", "command": "login"}]
    reliability._persist_health(auth, acts)
    reliability._persist_health(auth)
    db = reliability._health_db()
    assert db.execute("SELECT fix, command FROM lane_health WHERE resource=?", (lane,)).fetchone() == ("log in", "login")
    reliability._persist_health(failure)
    assert db.execute("SELECT reason, fix, command FROM lane_health WHERE resource=?", (lane,)).fetchone() == ("service refused", None, None)


if __name__ == "__main__":
    test_changed_failure_discards_prior_remedy()
    test_async_setup_expiry_keeps_inflight_setup_out_of_result()
