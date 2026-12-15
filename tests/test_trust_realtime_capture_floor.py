"""Trust must distinguish provider billing from the local realtime capture floor."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-trust-realtime-capture-floor-")
from unittest.mock import patch

from spendguard.analyze.reconciliation import trust


def exercise_trust_source_split():
    with (patch.object(trust, "provider_attested_batches", return_value={"openai": 10.0, "anthropic": 5.0}),
          patch.object(trust, "ledger_spend_kind", side_effect=lambda since, kind: 15.0 if kind == "batch" else 30.0),
          patch.object(trust, "realtime_capture_floor", return_value=(20.0, None))):
        report = trust.trust_report(since="2026-12-01", with_server=False)
    assert report["ledger_verdict"]["level"] == "ok", report
    assert "$10.00" in report["realtime_capture"]["msg"], report
    assert "capture loss" in report["realtime_capture"]["msg"], report
    assert "no admin/usage source configured" in report["coverage"]["gaps"][0], report
    assert report["level"] != "ok", report
    with (patch.object(trust, "provider_attested_batches", return_value={"openai": 10.0, "anthropic": 5.0}),
          patch.object(trust, "ledger_spend_kind", side_effect=lambda since, kind: 30.0 if kind == "batch" else 20.0),
          patch.object(trust, "realtime_capture_floor", return_value=(20.0, None))):
        report = trust.trust_report(since="2026-12-01", with_server=False)
    assert report["ledger_verdict"]["level"] == "alarm", report
    assert "DOUBLE-COUNT" in report["ledger_verdict"]["msg"], report
    assert "ungated/missed" in trust.realtime_capture_verdict(30.0, 20.0)["msg"]
    print("OK test_trust_realtime_capture_floor")


if __name__ == "__main__":
    exercise_trust_source_split()
