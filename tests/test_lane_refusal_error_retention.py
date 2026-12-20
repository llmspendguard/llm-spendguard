"""Lane refusal errors retain their full evidence when the inline limit is exceeded."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-lane-refusal-error-")

import gzip
import hashlib
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard.generate.execution import vendor_call

GZIP_DEFLATE_FIRST_BYTE = 10
DEFLATE_INVALID_BLOCK_TYPE = 0x06
EVIDENCE_JSON_MARKER = "[spendguard evidence: JSON string] "


def test_lane_refusal_distinguishes_surrogate_from_literal_escape():
    raw = b"provider-detail\xfftail"
    errors = (raw.decode("utf-8", "surrogateescape"), r"provider-detail\udcfftail")
    with patch.object(vendor_call.config, "_cfg_get", return_value=1024):
        details = [vendor_call._lane_refusal_error_detail(error) for error in errors]
    assert details[0] != details[1]
    assert details[0].startswith(EVIDENCE_JSON_MARKER)
    assert json.loads(details[0][len(EVIDENCE_JSON_MARKER):]).encode("utf-8", "surrogateescape") == raw
    assert details[1] == errors[1]
    with patch.object(vendor_call.config, "_cfg_get", return_value=0):
        archived = [vendor_call._lane_refusal_error_detail(error) for error in errors]
    for original, detail in zip(errors, archived):
        path = Path(detail.split("copy=", 1)[1].removesuffix("]"))
        with gzip.open(path, "rt", encoding="utf-8") as saved:
            retained = saved.read()
        decoded = json.loads(retained[len(EVIDENCE_JSON_MARKER):]) if retained.startswith(EVIDENCE_JSON_MARKER) else retained
        assert decoded == original
    marker_literal = EVIDENCE_JSON_MARKER + '"literal"'
    with patch.object(vendor_call.config, "_cfg_get", return_value=1024):
        marked = vendor_call._lane_refusal_error_detail(marker_literal)
    assert json.loads(marked[len(EVIDENCE_JSON_MARKER):]) == marker_literal


def test_lane_retry_refusal_retains_each_attempt_in_order():
    from test_lane_failure_decision_grid import observe_lane_failure_cell

    errors = ["first attempt evidence", "retry attempt evidence"]
    outcome = observe_lane_failure_cell(refuse_billed=True, changing_errors=errors, retry_backoff="zero",
                                        queue_deadline="zero")
    detail = outcome["recorded_reason"]
    assert detail.index(errors[0]) < detail.index(errors[1]), outcome


def test_lane_executor_error_is_recorded_on_refusal_and_fallback():
    from test_lane_failure_decision_grid import LANE_GRID_FAILURE, observe_lane_failure_cell
    from spendguard.generate.execution import adapters

    for options in ({"refuse_billed": True}, {"allow_metered": True}):
        outcome = observe_lane_failure_cell(**options)
        assert LANE_GRID_FAILURE["error"] in outcome["recorded_reason"], outcome
    with patch.object(adapters._sub_guard, "on", True, create=True):
        outcome = observe_lane_failure_cell(refuse_billed=True)
    assert LANE_GRID_FAILURE["error"] in outcome["recorded_reason"], outcome


def test_raised_lane_error_retains_its_tail_in_decisions():
    from test_lane_failure_decision_grid import observe_lane_failure_cell

    error = "raised lane failure " * 12 + "DISTINCTIVE_EXCEPTION_TAIL"
    for options in ({"refuse_billed": True}, {"allow_metered": True}):
        outcome = observe_lane_failure_cell(raised_error=error, **options)
        assert error in outcome["recorded_reason"], outcome


def test_lane_refusal_error_detail_retains_oversized_payload():
    error = "multibyte λ and a detailed executor failure"
    payload = error.encode("utf-8")
    with patch.object(vendor_call.config, "_cfg_get", return_value=12):
        detail = vendor_call._lane_refusal_error_detail(error)
    digest = hashlib.sha256(payload).hexdigest()
    copy = Path(vendor_call.config.HOME) / "lane-refusal-oversized" / (digest + ".txt.gz")
    assert digest in detail and str(copy) in detail
    with gzip.open(copy, "rb") as saved:
        assert saved.read() == payload
    assert error not in detail


def test_lane_refusal_error_detail_keeps_small_error_inline():
    error = "executor failed"
    with patch.object(vendor_call.config, "_cfg_get", return_value=1024):
        assert vendor_call._lane_refusal_error_detail(error) == error


def test_lane_transition_records_oversized_error_copy():
    from spendguard.analyze.measurement import guard
    from test_lane_failure_decision_grid import LANE_GRID_LANE

    error = "executor detail λ " * 200
    payload = error.encode("utf-8")
    decisions = []
    with (patch.object(vendor_call.config, "_cfg_get", return_value=12),
          patch.object(guard, "record_decision", side_effect=lambda **row: decisions.append(row))):
        vendor_call._record_lane_metering_transition(LANE_GRID_LANE, "miss:lane_error", allow_metered=True,
                                                    lane_error=error)
    digest = hashlib.sha256(payload).hexdigest()
    copy = Path(vendor_call.config.HOME) / "lane-refusal-oversized" / (digest + ".txt.gz")
    assert digest in decisions[0]["why"] and str(copy) in decisions[0]["why"]
    with gzip.open(copy, "rb") as saved:
        assert saved.read() == payload


def test_lane_refusal_preserves_invalid_executor_bytes():
    from spendguard.manage.admission import LaneUnavailableRefusal
    from test_lane_failure_decision_grid import LANE_GRID_LANE

    error = b"executor invalid byte: \xff".decode("utf-8", "surrogateescape")
    decisions = []
    with patch("spendguard.analyze.measurement.record_decision", side_effect=lambda **row: decisions.append(row)):
        for allowed in (False, True):
            try:
                vendor_call._record_lane_metering_transition(LANE_GRID_LANE, "miss:lane_error",
                                                            allow_metered=allowed, lane_error=error)
                assert allowed
            except LaneUnavailableRefusal:
                assert not allowed
    assert len(decisions) == 2
    assert all(r"\udcff" in row["why"] for row in decisions)


def test_lane_refusal_preserves_evidence_when_archive_fails():
    from spendguard.manage.admission import LaneUnavailableRefusal
    from test_lane_failure_decision_grid import LANE_GRID_LANE

    error = "whole executor evidence " * 20
    for target, failure in (("tempfile.mkstemp", OSError("disk full")),
                            ("gzip.open", OSError("verification failed"))):
        decisions = []
        with (patch.object(vendor_call.config, "_cfg_get", return_value=12),
              patch(f"spendguard.store.configuration.compressed_segment.{target}", side_effect=failure),
              patch("spendguard.analyze.measurement.record_decision",
                    side_effect=lambda decisions=decisions, **row: decisions.append(row))):
            for allowed in (False, True):
                try:
                    vendor_call._record_lane_metering_transition(LANE_GRID_LANE, "miss:lane_error",
                                                                allow_metered=allowed, lane_error=error)
                    assert allowed
                except LaneUnavailableRefusal:
                    assert not allowed
        assert len(decisions) == 2
        assert all(error in row["why"] and str(failure) in row["why"] for row in decisions)


def test_lane_refusal_preserves_evidence_when_existing_archive_is_corrupt():
    from spendguard.manage.admission import LaneUnavailableRefusal
    from test_lane_failure_decision_grid import LANE_GRID_LANE

    error = "whole corrupt archive evidence λ " * 20
    payload = error.encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    corrupt = bytearray(gzip.compress(payload))
    corrupt[GZIP_DEFLATE_FIRST_BYTE] = DEFLATE_INVALID_BLOCK_TYPE
    decisions = []
    with tempfile.TemporaryDirectory() as home:
        destination = Path(home) / "lane-refusal-oversized" / (digest + ".txt.gz")
        destination.parent.mkdir()
        destination.write_bytes(corrupt)
        with (patch.object(vendor_call.config, "HOME", home),
              patch.object(vendor_call.config, "_cfg_get", return_value=12),
              patch("spendguard.analyze.measurement.record_decision",
                    side_effect=lambda **row: decisions.append(row))):
            for allowed in (False, True):
                try:
                    vendor_call._record_lane_metering_transition(LANE_GRID_LANE, "miss:lane_error",
                                                                allow_metered=allowed, lane_error=error)
                    assert allowed
                except LaneUnavailableRefusal:
                    assert not allowed
        assert len(decisions) == 2
        assert all(error in row["why"] and "full error copy failed" in row["why"] for row in decisions)
        assert destination.read_bytes() == corrupt


def test_lane_routing_and_admission_refusals_describe_their_remedies():
    from test_lane_failure_decision_grid import LANE_GRID_LANE

    decisions = []
    with patch("spendguard.analyze.measurement.record_decision", side_effect=lambda **row: decisions.append(row)):
        for reason in ("generation knobs require metered dispatch", "lane admission shed"):
            vendor_call._record_lane_metering_transition(LANE_GRID_LANE, reason, allow_metered=True)
    assert "routing decision" in decisions[0]["why"] and "generation" in decisions[0]["why"]
    assert "admission" in decisions[1]["why"] and "retry" in decisions[1]["why"]
    assert all("reliability" not in row["why"] for row in decisions)


if __name__ == "__main__":
    test_lane_refusal_distinguishes_surrogate_from_literal_escape()
    test_lane_retry_refusal_retains_each_attempt_in_order()
    test_lane_executor_error_is_recorded_on_refusal_and_fallback()
    test_raised_lane_error_retains_its_tail_in_decisions()
    test_lane_refusal_error_detail_retains_oversized_payload()
    test_lane_refusal_error_detail_keeps_small_error_inline()
    test_lane_transition_records_oversized_error_copy()
    test_lane_refusal_preserves_evidence_when_archive_fails()
    test_lane_refusal_preserves_evidence_when_existing_archive_is_corrupt()
    test_lane_refusal_preserves_invalid_executor_bytes()
    test_lane_routing_and_admission_refusals_describe_their_remedies()
    print("PASS: lane refusal error evidence")
