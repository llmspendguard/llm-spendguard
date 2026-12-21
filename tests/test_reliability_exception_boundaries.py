"""Probe exceptions and setup exits preserve all observed causes."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-reliability-boundaries-")
import contextlib
import io
import importlib
import threading
import time
from unittest.mock import patch

from spendguard import reliability
from spendguard.platform import platform_accessors

REMEDIATION_WAIT_SECONDS = 5


def test_metered_exception_is_a_probe_cause_and_other_probes_continue():
    def probe(provider, model, timeout):
        if provider == "broken":
            raise OSError("optional SDK unavailable")
        return provider, {"model": model, "reachable": True, "reason": None}

    plan = {"metered": [("broken", "model"), ("working", "model")], "lanes": [("lane", "model")]}
    with patch.object(reliability, "plan", return_value=plan), \
         patch.object(reliability, "sweep_estimate", return_value={}), \
         patch.dict("sys.modules", {"anthropic": None, "openai": None}), \
         patch.object(reliability, "_probe_metered_one", side_effect=probe), \
         patch.object(platform_accessors, "resolve_register_consumer"), \
         patch.object(platform_accessors, "resolve_probe", return_value=[{"lane": "lane", "ok": True}]):
        result = reliability.sweep(run=True)
    assert result["metered"]["working"]["reachable"]
    assert result["lanes"]["lane"]["reachable"]
    assert "OSError: optional SDK unavailable" in result["metered"]["broken"]["reason"]
    assert result["metered"]["broken"]["reason"] in result["outcome_reasons"]



def test_optional_sdk_load_exception_is_scoped_to_its_metered_probe():
    original_import = importlib.import_module

    def load_sdk(name, *args, **kwargs):
        if name == "anthropic":
            raise OSError("SDK load error")
        if name == "openai":
            return None
        return original_import(name, *args, **kwargs)

    plan = {"metered": [("anthropic", "model"), ("other", "model")], "lanes": [("lane", "model")]}
    def probe(provider, model, timeout):
        return provider, {"model": model, "reachable": True, "reason": None}

    with patch.object(reliability, "plan", return_value=plan), \
         patch.object(reliability, "sweep_estimate", return_value={}), \
         patch.object(reliability, "_probe_metered_one", side_effect=probe), \
         patch.object(importlib, "import_module", side_effect=load_sdk), \
         patch.object(platform_accessors, "resolve_register_consumer"), \
         patch.object(platform_accessors, "resolve_probe", return_value=[{"lane": "lane", "ok": True}]):
        result = reliability.sweep(run=True)
    assert "OSError: SDK load error" in result["metered"]["anthropic"]["reason"]
    assert result["metered"]["other"]["reachable"] and result["lanes"]["lane"]["reachable"]


def test_cli_setup_failure_renders_earlier_causes():
    estimate = {"n_lanes": 0, "n_metered": 0, "metered_cost": 0, "rows": []}

    def failed_sweep(*args, reasons, **kwargs):
        reasons.record_sweep_reason("earlier cause")
        reasons.record_sweep_reason("setup failed: OSError: setup cause")
        return {"lanes": {}, "metered": {}, "partial": True, "setup_error": "OSError: setup cause",
                "partial_reason": "setup failed: OSError: setup cause"}

    with patch.object(reliability, "sweep_estimate", return_value=estimate), \
         patch.object(reliability, "sweep", side_effect=failed_sweep), \
         contextlib.redirect_stdout(io.StringIO()) as output:
        assert reliability.main(["--run"]) == 1
    assert "earlier cause" in output.getvalue()
    assert "setup failed: OSError: setup cause" in output.getvalue()


def test_sweep_and_remediation_return_paths_preserve_collected_causes():
    prior = "previously observed cause"
    for case in ("estimate", "setup failure", "deadline", "normal"):
        reasons = reliability.SweepReasonAccumulator()
        reasons.record_sweep_reason(prior)
        plan = {"metered": [], "lanes": [("lane", "model")]}
        failure = OSError("setup error") if case == "setup failure" else None
        with patch.object(reliability, "plan", side_effect=failure, return_value=plan), \
             patch.object(reliability, "sweep_estimate", return_value={}), \
             patch.object(platform_accessors, "resolve_probe", return_value=[{"lane": "lane", "ok": True}]):
            result = reliability.sweep(run=case != "estimate", deadline=0 if case == "deadline" else None,
                                       reasons=reasons)
        assert prior in result["outcome_reasons"], case

    down = {"lanes": {"lane": {"reachable": False, "reason": "probe cause"}}, "metered": {}}
    for case in ("no failures", "normal", "deadline", "abort", "timeout exception"):
        reasons = reliability.SweepReasonAccumulator()
        reasons.record_sweep_reason(prior)
        release = threading.Event()

        def classify(*args, selected_case=case, release_event=release):
            if selected_case == "deadline":
                release_event.wait(REMEDIATION_WAIT_SECONDS)
            if selected_case == "abort":
                raise OSError("remediation error")
            if selected_case == "timeout exception":
                raise TimeoutError("remediation timeout")
            return {"issue": "issue", "fix": "fix"}

        try:
            with patch.object(reliability, "_classify_remediation", side_effect=classify):
                result = reliability.remediate({"lanes": {}, "metered": {}} if case == "no failures" else down,
                                               deadline=time.monotonic() if case == "deadline" else None,
                                               reasons=reasons)
                assert bool(result) == (case != "no failures")
                if case == "abort":
                    assert "OSError: remediation error" in result[0]["issue"]
                if case == "timeout exception":
                    assert result[0]["timed_out"] is True
                rendered = {"lanes": down["lanes"], "metered": {}, "partial": case in ("deadline", "abort")}
                reliability.sweep_outcome(rendered, reasons=reasons)
                assert prior in rendered["outcome_reasons"], case
                assert all(reason in rendered["outcome_reasons"] for reason in reasons.snapshot_sweep_reasons())
                if case == "abort":
                    assert any("OSError: remediation error" in reason for reason in reasons.snapshot_sweep_reasons())
        finally:
            release.set()


if __name__ == "__main__":
    test_metered_exception_is_a_probe_cause_and_other_probes_continue()
    test_cli_setup_failure_renders_earlier_causes()
    test_sweep_and_remediation_return_paths_preserve_collected_causes()
    test_optional_sdk_load_exception_is_scoped_to_its_metered_probe()


def test_remediation_exception_does_not_abort_other_resources():
    reasons = reliability.SweepReasonAccumulator()
    down = {"lanes": {name: {"reachable": False, "reason": "probe failed"} for name in ("broken", "working")}, "metered": {}}
    def classify(kind, resource, *args):
        if resource == "broken":
            raise OSError("remediation evidence")
        return {"issue": "working issue", "fix": "working fix"}
    with patch.object(reliability, "_classify_remediation", side_effect=classify):
        actions = reliability.remediate(down, reasons=reasons)
    by_resource = {action["resource"]: action for action in actions}
    assert by_resource["working"]["fix"] == "working fix"
    assert "OSError: remediation evidence" in by_resource["broken"]["issue"]
    assert any("OSError: remediation evidence" in reason for reason in reasons.snapshot_sweep_reasons())


if __name__ == "__main__":
    test_remediation_exception_does_not_abort_other_resources()
