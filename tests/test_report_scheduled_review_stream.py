"""Scheduled review diagnostics follow the report stream, including failures."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-report-scheduled-review-stream-")
import io
from unittest.mock import patch

from spendguard.analyze.measurement import review
from spendguard.analyze.spend_reporting import report
from spendguard.manage.admission import admission_accessors
from spendguard import ledger_sync, anomaly, realized, calibrate, learn, notify


def exercise_report_scheduled_review_stream():
    process_output = io.StringIO()
    marker = "scheduled-review-marker"

    def failing_review(*, run, top):
        print(marker)
        return {"error": marker}

    with patch("sys.stdout", process_output), patch.object(report, "_fetch_sources_concurrently", return_value=({}, 0, {}, {}, {}, None)), patch.object(
            report, "build_rows", return_value=[("total", 0, 0, 0)]), patch.object(
            admission_accessors, "resolve_realtime_by_day", return_value=({}, {})), patch.object(
            admission_accessors, "resolve_meta_spent_since", return_value=0), patch.object(
            review.config, "_cfg_get", return_value="daily"), patch.object(
            review.config, "update_json"), patch.object(review, "review", failing_review), patch.object(
            ledger_sync, "_compute", return_value={"leak": 0}), patch.object(
            ledger_sync, "leak_line", return_value=""), patch.object(anomaly, "lines", return_value=[]), patch.object(
            realized, "sync_to_guarded", return_value={}), patch.object(calibrate, "pair", return_value={}), patch.object(
            calibrate, "push_shared"), patch.object(calibrate, "fetch_shared", return_value={}), patch.object(
            learn, "insights", return_value=[]), patch.object(notify, "is_configured", return_value=True), patch.object(
            notify, "send_email", return_value="recipient") as send_email:
        report.produce_periodic_spend_report(email=True)
    report_text = send_email.call_args.args[1]
    assert marker in report_text
    assert "review step FAILED" in report_text
    assert marker in process_output.getvalue()
    print("PASS: scheduled review diagnostics reach the report")


if __name__ == "__main__":
    exercise_report_scheduled_review_stream()
