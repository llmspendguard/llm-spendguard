"""A judge that produces no verdict must not masquerade as a failed evaluation."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gate-eval-outcome-")

from spendguard.manage.admission import budget  # noqa: E402


def test_gate_missing_verdict_status():
    row = [None] * 40
    row[1] = row[4] = row[14] = 1
    row[6], row[15], row[16], row[19], row[20] = 1, "bar", None, "judge", "whole"
    row[22] = "unknown_judge_input_limit: catalog context_window missing for judge"
    row[23] = row[24] = "test"
    status = budget._derive_gate_ledger_status("signature", row, None, None, bool, lambda: True, lambda x: x)
    assert status["eval_status"] == "could-not-run"
    assert status["eval_verdict"] is None and status["eval_score"] is None
    assert not status["fresh"] and not status["eval_fresh"]
    assert "unknown_judge_input_limit" in status["reason"]
    assert "FAILED its stated bar" not in status["reason"]
    row[16], row[22] = 0, None
    failed = budget._derive_gate_ledger_status("signature", row, None, None, bool, lambda: True, lambda x: x)
    assert failed["eval_status"] == "failed" and "FAILED its stated bar" in failed["reason"]


if __name__ == "__main__":
    test_gate_missing_verdict_status()
    print("PASS")
