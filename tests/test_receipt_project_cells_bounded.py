"""Project inventory must not multiply receipt refresh cells or partial writes."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-project-cells-")

from contextlib import ExitStack, nullcontext  # noqa: E402
from pathlib import Path  # noqa: E402
from tempfile import TemporaryDirectory  # noqa: E402
from unittest.mock import patch  # noqa: E402

from spendguard.analyze.spend_reporting import receipt_snapshot_materializer as materializer, receipt_tally  # noqa: E402
from spendguard.manage import admission  # noqa: E402
from spendguard.store import money_ledger, spend_search  # noqa: E402

PROJECT_COUNT = 40
REFRESH_BUDGET_SECONDS = 60
GROUPED_PROJECT_CELL_LIMIT = 3


def test_project_inventory_does_not_multiply_snapshot_cells():
    projects = [f"project-{index}" for index in range(PROJECT_COUNT)]
    with TemporaryDirectory() as directory, ExitStack() as stack:
        stack.enter_context(patch.object(materializer, "_receipt_aggregate_cache_path",
                                         return_value=Path(directory) / "receipt.json"))
        stack.enter_context(patch.object(admission, "receipt_snapshot_closed_days_ready", return_value=True))
        stack.enter_context(patch.object(admission, "receipt_flow_project", return_value=None))
        stack.enter_context(patch.object(admission, "receipt_snapshot_projects", return_value=projects))
        stack.enter_context(patch.object(materializer, "_est_cells", return_value=[]))
        stack.enter_context(patch.object(spend_search, "resolve__ledger_read_connection", return_value=nullcontext(None)))
        stack.enter_context(patch.object(money_ledger, "read_closed_day_change_counter", return_value=0))
        stack.enter_context(patch.object(materializer, "tally", side_effect=spend_search.LedgerQueryDeadline(
            REFRESH_BUDGET_SECONDS)))
        result = materializer.refresh_receipt_render_snapshot(deadline_s=REFRESH_BUDGET_SECONDS)
    assert result["status"] == "deferred"
    assert result["cells_total"] <= len(materializer.RECEIPT_BASE_CELL_NAMES) + GROUPED_PROJECT_CELL_LIMIT


def test_grouped_estimates_match_scoped_estimates():
    today = receipt_tally._windows()[0]
    projects = ("alpha", "beta", "absent")
    records = {"fixture": {"asof": today, "by_day": {today: 3.0}, "cells": {
        "one": {"team": "alpha", "project": "beta", "by_day": {today: 1.0}},
        "two": {"team": "beta", "project": "beta", "by_day": {today: 2.0}},
    }}}
    with patch.object(receipt_tally, "_receipt_est_records", return_value=records):
        expected = {project: receipt_tally._est_tally(repo=project) for project in projects}
        actual = receipt_tally.receipt_grouped_project_estimates(projects)
    assert actual == expected
    with patch.object(receipt_tally, "_receipt_est_records", return_value={}):
        assert receipt_tally.receipt_grouped_project_estimates(projects) == {
            project: receipt_tally._est_tally(repo=project) for project in projects}


def test_grouped_estimates_reuse_one_date_window():
    today = receipt_tally._windows()[0]
    projects = [f"estimate-project-{index}" for index in range(PROJECT_COUNT)]
    cells = {project: {"project": project, "by_day": {today: 1.0}} for project in projects}
    records = {"fixture": {"asof": today, "by_day": {today: 1.0}, "cells": cells}}
    with patch.object(receipt_tally, "_receipt_est_records", return_value=records), \
            patch.object(receipt_tally, "_windows", wraps=receipt_tally._windows) as windows:
        result = receipt_tally.receipt_grouped_project_estimates(projects)
    assert windows.call_count == 1
    assert all(result[project]["today"] == 1.0 for project in projects)


def test_estimate_cells_reuse_one_date_window():
    today = receipt_tally._windows()[0]
    cells = {str(index): {"by_day": {today: 1.0}} for index in range(PROJECT_COUNT)}
    with patch.object(receipt_tally, "_windows", wraps=receipt_tally._windows) as windows:
        result = receipt_tally._est_cells({"fixture": {"cells": cells}})
    assert windows.call_count == 1
    assert all(cell["today"] == 1.0 for cell in result)


def test_snapshot_estimate_consumers_share_one_grouped_read():
    today = receipt_tally._windows()[0]
    projects = [f"snapshot-project-{index}" for index in range(PROJECT_COUNT)]
    cells = {project: {"project": project, "by_day": {today: float(index + 1)}}
             for index, project in enumerate(projects)}
    records = {"fixture": {"asof": today, "by_day": {today: sum(range(1, PROJECT_COUNT + 1))}, "cells": cells}}
    with patch.object(receipt_tally, "_read_receipt_est_records", return_value=records) as read:
        with receipt_tally.receipt_estimate_read_scope():
            grouped = receipt_tally.receipt_grouped_project_estimates(projects)
            tally = receipt_tally._est_tally()
            rendered_cells = receipt_tally._est_cells()
            receipt_tally._est_by_source()
        assert read.call_count == 1
    assert tally["today"] == sum(range(1, PROJECT_COUNT + 1))
    assert len(rendered_cells) == PROJECT_COUNT
    assert [grouped[project]["today"] for project in projects] == list(range(1, PROJECT_COUNT + 1))


def test_grouped_project_detail_matches_scoped_reads():
    import datetime
    from spendguard import budget
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup

    today = receipt_tally._windows()[0]
    yesterday = (datetime.date.fromisoformat(today) - datetime.timedelta(days=1)).isoformat()
    projects = ("grouped-detail-alpha", "grouped-detail-beta")
    for index, project in enumerate(projects):
        for day in (yesterday, today):
            budget._record_spend_event(provider="fixture", model=None, kind="realtime", cost="1.25",
                                       source="fixture", dedup_key=f"grouped-detail-{index}-{day}", project=project,
                                       occurred_at=day + "T12:00:00+00:00")
    complete_receipt_fixture_rollup()
    with budget.budget_projection_reader() as ledger:
        expected = {project: ledger._receipt_project_detail_rows(project, yesterday) for project in projects}
        grouped = ledger.receipt_all_project_detail_rows(yesterday)
    for project in projects:
        assert sorted((row[:-1] for row in grouped[project]), key=str) == sorted(expected[project], key=str)


def test_grouped_spend_ranges_preserve_normalized_project_keys():
    import datetime
    from spendguard import budget
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup

    today = receipt_tally._windows()[0]
    yesterday = (datetime.date.fromisoformat(today) - datetime.timedelta(days=1)).isoformat()
    projects = ("  Range-Alpha  ", "range-alpha", " Range-Beta ", "RANGE-GAMMA")
    for index, project in enumerate(projects):
        for day in (yesterday, today):
            budget._record_spend_event(provider="fixture", model=None, kind="realtime", cost="1.25",
                                       source="fixture", dedup_key=f"range-normalized-{index}-{day}",
                                       project=project, occurred_at=day + "T12:00:00+00:00")
    complete_receipt_fixture_rollup()
    with budget.budget_projection_reader() as ledger:
        expected = ledger.receipt_all_project_detail_rows(yesterday)
        combined = {}
        for bounds in ((None, "range-beta"), ("range-beta", "range-gamma"), ("range-gamma", None)):
            part = ledger.receipt_all_project_detail_rows(yesterday, project_bounds=bounds)
            assert not combined.keys() & part.keys()
            combined.update(part)
        assert combined == expected
        for key in ("range-alpha", "range-beta", "range-gamma"):
            assert key in expected
            assert sorted((row[:-1] for row in combined[key]), key=str) == sorted(
                ledger._receipt_project_detail_rows(key, yesterday), key=str)



def test_grouped_project_spend_measures_match_scoped_reads():
    from spendguard import budget
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup

    projects = ("grouped-detail-alpha", "grouped-detail-beta")
    today, week, month = receipt_tally._windows()
    for index, project in enumerate(projects):
        budget._record_spend_event(provider="fixture", model=None, kind="realtime", cost="1.25",
                                   source="fixture", dedup_key=f"grouped-spend-{index}", project=project,
                                   occurred_at=today + "T12:00:00+00:00")
    complete_receipt_fixture_rollup()
    windows = {"today": today, "week": week, "month": month}
    expected = {}
    for project in projects:
        api = {name: budget.spent_since(day, project=project) for name, day in windows.items()}
        expected[project] = {"api": api,
                             "provenance": budget.receipt_reconciliation(windows, api, [], project=project),
                             "input_cache": budget.input_cache_split(month, project=project)}
    grouped = budget.receipt_grouped_project_spend_measures(projects, windows)
    for project in projects:
        assert {key: grouped[project][key] for key in expected[project]} == expected[project]


def test_grouped_tallies_match_scoped_tallies():
    from spendguard import budget
    from spendguard.manage.admission import admission_accessors
    from spendguard.store.spend_search import ledger_read_accessors
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup

    projects = ("grouped-tally-alpha", "grouped-tally-beta", "grouped-tally-empty")
    today = receipt_tally._windows()[0]
    for index, project in enumerate(projects[:2]):
        budget._record_spend_event(provider="fixture", model=None, kind="realtime", cost="1.25",
                                   source="fixture", dedup_key=f"grouped-tally-{index}", project=project,
                                   occurred_at=today + "T12:00:00+00:00")
    complete_receipt_fixture_rollup()
    records = {"fixture": {"asof": today, "by_day": {today: 3.0}, "cells": {
        str(index): {"team": project, "project": project, "by_day": {today: float(index + 1)}}
        for index, project in enumerate(projects[:2])}}}
    with patch.object(receipt_tally, "_receipt_est_records", return_value=records):
        expected = {project: receipt_tally.tally(project=project) for project in projects}
        with ExitStack() as stack:
            for name in ("resolve_spent_since", "resolve_receipt_reconciliation", "resolve_input_cache_split"):
                stack.enter_context(patch.object(admission_accessors, name, side_effect=AssertionError(name)))
            stack.enter_context(patch.object(ledger_read_accessors, "resolve_read_incomplete_call_settlements",
                                             side_effect=AssertionError("per-project settlement read")))
            actual = receipt_tally.receipt_grouped_project_tallies(projects)
    assert actual == expected
    from spendguard.analyze.spend_reporting.receipt_render import _saved_lines, render_line
    for project in projects:
        assert render_line(actual[project]).encode() == render_line(expected[project]).encode()
        assert _saved_lines(actual[project]) == _saved_lines(expected[project])
        assert receipt_tally._asof_label(actual[project]["est_value"] or {}) == receipt_tally._asof_label(
            expected[project]["est_value"] or {})


def test_grouped_tallies_preserve_incomplete_settlement_gap():
    from spendguard.manage.admission import admission_accessors
    from spendguard.store.call_corpus import calls
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup

    project = "grouped-incomplete-settlement"
    today, _week, _month = receipt_tally._windows()
    calls.record_call("fixture", "fixture", "realtime", None, project=project, input_cost_floor=0.25)
    complete_receipt_fixture_rollup()
    records = {"fixture": {"asof": today, "by_day": {today: 1.0}, "cells": {
        "one": {"team": project, "project": project, "by_day": {today: 1.0}}}}}
    with patch.object(receipt_tally, "_receipt_est_records", return_value=records):
        expected = receipt_tally.tally(project=project)
        actual = receipt_tally.receipt_grouped_project_tallies([project])[project]
    assert actual == expected
    assert actual["api"] == {"today": 0, "week": 0, "month": 0}, "measured totals stay available"
    gap, = [gap for gap in actual["gaps"] if "INCOMPLETE SETTLEMENT" in gap]
    assert "1 calls" in gap and "an estimate, not in the measured totals" in gap
    assert not any("ledger read unavailable" in gap for gap in actual["gaps"])
    with patch.object(receipt_tally, "_receipt_est_records", return_value=records), \
            patch.object(admission_accessors, "resolve_spend_event_retry_paths", side_effect=OSError("retry fixture")):
        expected = receipt_tally.tally(project=project)
        actual = receipt_tally.receipt_grouped_project_tallies([project])[project]
    assert actual == expected
    assert any("retry-marker inspection unavailable" in gap for gap in actual["gaps"])





def test_raw_sql_oracle_matches_legacy_real_spend():
    from _receipt_sql_oracle import sql_receipt_fixture_tallies
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup
    from spendguard import budget, config

    projects = ("oracle-spend-alpha", "oracle-spend-beta", "oracle-empty")
    today, week, month = receipt_tally._windows()
    for index, project in enumerate(projects[:2]):
        budget._record_spend_event(provider="fixture", model=None, kind="realtime", cost="1.25",
                                   source="fixture", dedup_key=f"oracle-spend-{index}", project=project,
                                   occurred_at=today + "T12:00:00+00:00")
    complete_receipt_fixture_rollup()
    with config.open_ledger_connection(config.db_path()) as connection:
        expected = sql_receipt_fixture_tallies(connection, projects,
                                               {"today": today, "week": week, "month": month})
    with patch.object(receipt_tally, "_est_tally", return_value=None), \
            patch.object(receipt_tally, "_external_tally", return_value=None), \
            patch.object(receipt_tally, "_remote_tally", return_value=None), \
            patch.object(receipt_tally, "_plan_usd", return_value=(0.0, True)):
        actual = {project: receipt_tally.tally(project=project) for project in projects}
    assert expected == actual
    assert all(expected[project]["api"]["month"] > 0 for project in projects[:2])
    import importlib.util
    script = Path(__file__).resolve().parents[1] / "scripts/probe/measure_receipt_grouped_scale.py"
    spec = importlib.util.spec_from_file_location("receipt_scale_independent_oracle", script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    with patch.object(receipt_tally, "receipt_grouped_project_tallies", side_effect=AssertionError("shared assembly")):
        assert probe.receipt_raw_ledger_reference_tallies(projects) == expected


def test_raw_sql_oracle_matches_legacy_mixed_axes():
    from _receipt_sql_oracle import sql_receipt_fixture_tallies
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup
    from spendguard import budget, config
    from spendguard.store.call_corpus import calls
    from spendguard.store.spend_search import ledger_read_accessors

    projects = ("oracle-mixed-alpha", "oracle-mixed-beta", "oracle-mixed-empty")
    today, week, month = receipt_tally._windows()
    for index, project in enumerate(projects[:2]):
        for kind, cost in (("realtime", "1.25"), ("est_chat", str(index + 1))):
            budget._record_spend_event(provider="fixture", model=None, kind=kind, cost=cost,
                                       source="fixture", dedup_key=f"oracle-mixed-{index}-{kind}", project=project,
                                       occurred_at=today + "T12:00:00+00:00")
    budget._record_spend_event(provider="fixture", model=None, kind="external", cost="0.75",
                               source="fixture", dedup_key="oracle-mixed-external", project=projects[0],
                               occurred_at=today + "T12:00:00+00:00")
    calls.record_call("fixture", "fixture", "realtime", None, project=projects[1], input_cost_floor=0.25)
    unfinished_estimate = ledger_read_accessors.resolve_read_unfinished_call_exposure(
        month, project=projects[1]).estimated_usd
    assert unfinished_estimate >= 0.25
    complete_receipt_fixture_rollup()
    with config.open_ledger_connection(config.db_path()) as connection:
        expected = sql_receipt_fixture_tallies(connection, projects,
                                               {"today": today, "week": week, "month": month},
                                               plan_usd=12.0, plan_assumed=False,
                                               unfinished_estimates={projects[1]: unfinished_estimate})
    with patch.object(receipt_tally, "_plan_usd", return_value=(12.0, False)):
        actual = {project: receipt_tally.tally(project=project) for project in projects}
        grouped = receipt_tally.receipt_grouped_project_tallies(projects)
    assert expected == actual == grouped, (expected, actual, grouped)
    assert expected[projects[0]]["external"]["month"] > 0
    assert expected[projects[0]]["est_value"]["month"] > 0
    assert any("INCOMPLETE SETTLEMENT" in gap for gap in expected[projects[1]]["gaps"])
    assert expected[projects[2]]["api"]["month"] == 0


if __name__ == "__main__":
    test_grouped_project_detail_matches_scoped_reads()
    test_grouped_spend_ranges_preserve_normalized_project_keys()
    test_grouped_estimates_match_scoped_estimates()
    test_grouped_estimates_reuse_one_date_window()
    test_estimate_cells_reuse_one_date_window()
    test_snapshot_estimate_consumers_share_one_grouped_read()
    test_grouped_project_spend_measures_match_scoped_reads()
    test_grouped_tallies_match_scoped_tallies()
    test_grouped_tallies_preserve_incomplete_settlement_gap()
    test_project_inventory_does_not_multiply_snapshot_cells()
    test_raw_sql_oracle_matches_legacy_real_spend()
    test_raw_sql_oracle_matches_legacy_mixed_axes()
