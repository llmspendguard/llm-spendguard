"""A receipt refresh saves what it finished, and a failed section is retried instead of remembered."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-refresh-promises-")

import json  # noqa: E402
from contextlib import ExitStack, contextmanager, nullcontext  # noqa: E402
from pathlib import Path  # noqa: E402
from tempfile import TemporaryDirectory  # noqa: E402
from unittest.mock import patch  # noqa: E402

from _private_module_time import ledger_budget_clock

from spendguard.analyze import measurement  # noqa: E402
from spendguard.analyze.spend_reporting import receipt_render, receipt_snapshot_materializer as materializer  # noqa: E402
from spendguard.egress import ReceiptSectionUnavailable  # noqa: E402
from spendguard.generate import spend_capture  # noqa: E402
from spendguard.manage import admission, token_operations  # noqa: E402
from spendguard.store import money_ledger, spend_search  # noqa: E402
from spendguard.store.spend_search import LedgerQueryDeadline  # noqa: E402

TICK_BUDGET = 60
SAVE_RESERVE = TICK_BUDGET * materializer.RECEIPT_CHECKPOINT_RESERVE_FRACTION
COMPUTE_WINDOW = TICK_BUDGET - SAVE_RESERVE
CLOCK_STEP = 1
CLOCK_ORIGIN = 100
LEDGER_GENERATION = 11
OUTAGE = "ledger outage from an earlier tick"
GOOD_TALLY = {"api": {"month": 1}}
EARLIER_STAMP = "2026-01-02T03:04:05+00:00"
SNAPSHOT_SAVE_REASON = "receipt render snapshot"


class ReceiptTickBench:
    """Drive refresh ticks on a hand-moved clock with stand-in cell functions."""

    def __init__(self, directory):
        self.now = CLOCK_ORIGIN
        self.save_seconds = 0
        self.path = Path(directory) / "receipt.json"
        self.partial_path = self.path.with_name(self.path.name + ".partial")
        self.cells = {}

    def run_tick(self):
        return materializer.refresh_receipt_render_snapshot(deadline_s=TICK_BUDGET, maintenance_interval_s=TICK_BUDGET)

    def published(self):
        return json.loads(self.path.read_text())["render_snapshot"]

    def take(self, seconds, value):
        def advance_clock_then_answer(*_args, **_kwargs):
            self.now += seconds
            return value
        return advance_clock_then_answer


@contextmanager
def receipt_tick_bench():
    with TemporaryDirectory() as directory, ExitStack() as stack:
        bench = ReceiptTickBench(directory)

        def stand_in(owner, name, value):
            bench.cells[name] = stack.enter_context(patch.object(owner, name, return_value=value))

        stack.enter_context(ledger_budget_clock(lambda: bench.now, materializer))
        stand_in(materializer, "_receipt_aggregate_cache_path", bench.path)
        stand_in(admission, "receipt_snapshot_closed_days_ready", True)
        stand_in(money_ledger, "read_closed_day_change_counter", LEDGER_GENERATION)
        stack.enter_context(patch.object(spend_search, "resolve__ledger_read_connection",
                                         side_effect=lambda **_kwargs: nullcontext(None)))
        for owner, values in (
            (materializer, {"_est_cells": [], "tally": GOOD_TALLY, "_plan_label": "plan", "_lane_activity": {},
                            "_routed_lane_value": {}, "_est_by_source": {}, "_basis_line": [], "_unpriced_lines": [],
                            "_truncated_lines": [], "_quarantine_lines": [], "_asof_label": ""}),
            (admission, {"receipt_snapshot_basis": {}, "receipt_snapshot_intent_days": [],
                         "intent_family_budget_statuses": [], "intent_family_budget_lines": []}),
            (token_operations, {"queue_depth": {}, "queue_gate_blocked_summary": [], "read_overload_skip": None,
                                "queue_receipt_visibility_lines": [], "queue_overload_warning_lines": []}),
            (receipt_render, {"_conv_org": None, "_saved_lines": [], "render_line": "stop line"}),
            (measurement, {"launchd_receipt_health": "launchd OK"}),
            (spend_capture, {"receipt_residency_snapshot": {"lines": []}, "receipt_codex_session_snapshots": {}}),
            (spend_search, {"print_lane_failure_visibility": None}),
        ):
            for name, value in values.items():
                stand_in(owner, name, value)
        update_json = materializer.config.update_json

        def save_on_the_bench_clock(*args, **kwargs):
            if kwargs.get("reason") == SNAPSHOT_SAVE_REASON:
                check_budget = kwargs["before_replace"]

                def spend_save_time_first():
                    bench.now += bench.save_seconds
                    check_budget()

                kwargs["before_replace"] = spend_save_time_first
            return update_json(*args, **kwargs)

        stack.enter_context(patch.object(materializer.config, "update_json", side_effect=save_on_the_bench_clock))
        yield bench


def raise_ledger_outage(*_args, **_kwargs):
    raise RuntimeError(OUTAGE)


def tally_with_outage_written_into_its_text(*_args, **_kwargs):
    """The tally keeps going when its ledger read fails and mentions the failure in its gap lines."""
    return {"api": {"month": None}, "gaps": [f"CAPTURE GAP: {ReceiptSectionUnavailable(RuntimeError(OUTAGE)).reason}"]}


def test_finished_cells_are_published_in_the_same_tick():
    with receipt_tick_bench() as bench:
        bench.cells["_est_cells"].side_effect = bench.take(COMPUTE_WINDOW - CLOCK_STEP, [])
        bench.save_seconds = SAVE_RESERVE - CLOCK_STEP
        result = bench.run_tick()
        assert result.get("status") != "deferred", result
        assert bench.published()["tally"] == GOOD_TALLY
        assert not bench.partial_path.exists()


def test_a_save_past_the_whole_budget_still_defers_and_keeps_the_cells():
    with receipt_tick_bench() as bench:
        bench.cells["_est_cells"].side_effect = bench.take(COMPUTE_WINDOW - CLOCK_STEP, [])
        bench.save_seconds = SAVE_RESERVE + CLOCK_STEP
        assert bench.run_tick()["status"] == "deferred"
        assert not bench.path.exists()
        bench.save_seconds = 0
        assert bench.run_tick().get("status") != "deferred"
        assert bench.cells["_est_cells"].call_count == 1


def test_an_earlier_failure_is_recomputed_and_never_published():
    for name, failure in (("tally", raise_ledger_outage), ("tally", tally_with_outage_written_into_its_text),
                          ("queue_receipt_visibility_lines", raise_ledger_outage)):
        with receipt_tick_bench() as bench:
            bench.cells["render_line"].side_effect = lambda value, **_kwargs: f"stop line {value}"
            bench.cells[name].side_effect = failure
            bench.save_seconds = TICK_BUDGET  # every cell is computed, but this tick cannot save the snapshot
            assert bench.run_tick()["status"] == "deferred"
            assert bench.partial_path.exists()
            bench.cells[name].side_effect = None
            bench.save_seconds = 0
            assert bench.run_tick().get("status") != "deferred"
            assert bench.cells[name].call_count == 2, name
            assert OUTAGE not in bench.path.read_text()
            assert bench.published()["stop_line"] == f"stop line {GOOD_TALLY}"
            assert bench.published()["failures"] == []


def test_a_section_that_fails_again_is_named_with_its_age():
    with receipt_tick_bench() as bench:
        bench.path.write_text(json.dumps({"render_snapshot": {"as_of": EARLIER_STAMP, "failures": []}}))
        bench.cells["tally"].side_effect = tally_with_outage_written_into_its_text
        for _tick in range(2):
            assert bench.run_tick().get("status") != "deferred"
            snapshot = bench.published()
            section = snapshot["failed_sections"]["tally"]
            assert section["last_good_at"] == EARLIER_STAMP
            line, = snapshot["failures"]
            assert line.startswith("tally: ") and OUTAGE in line
            assert section["failed_at"] in line and EARLIER_STAMP in line
        bench.cells["tally"].side_effect = None
        bench.run_tick()
        assert bench.published()["failed_sections"] == {} and bench.published()["failures"] == []


def test_a_section_cut_off_by_the_clock_is_unfinished_not_failed():
    with receipt_tick_bench() as bench:
        def fail_after_the_window_closed(*_args, **_kwargs):
            bench.now += COMPUTE_WINDOW
            raise RuntimeError(OUTAGE)

        bench.cells["launchd_receipt_health"].side_effect = fail_after_the_window_closed
        assert bench.run_tick()["status"] == "deferred"
        assert not bench.path.exists()


def test_the_next_tick_resumes_only_the_good_cells():
    with receipt_tick_bench() as bench:
        bench.cells["_conv_org"].side_effect = raise_ledger_outage
        bench.cells["queue_depth"].side_effect = LedgerQueryDeadline(TICK_BUDGET)
        assert bench.run_tick()["status"] == "deferred"
        kept = json.loads(bench.partial_path.read_text())[materializer.RECEIPT_PARTIAL_KEY]["cells"]
        assert "est_cells" in kept and "tally" in kept
        bench.cells["_conv_org"].side_effect = None
        bench.cells["queue_depth"].side_effect = None
        assert bench.run_tick().get("status") != "deferred"
        assert bench.cells["_est_cells"].call_count == 1
        assert bench.cells["tally"].call_count == 1
        assert bench.cells["_conv_org"].call_count == 2
        assert bench.published()["org"] is None


if __name__ == "__main__":
    test_finished_cells_are_published_in_the_same_tick()
    test_a_save_past_the_whole_budget_still_defers_and_keeps_the_cells()
    test_an_earlier_failure_is_recomputed_and_never_published()
    test_a_section_that_fails_again_is_named_with_its_age()
    test_a_section_cut_off_by_the_clock_is_unfinished_not_failed()
    test_the_next_tick_resumes_only_the_good_cells()
