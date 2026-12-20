"""Background snapshot preserves the live ledger's receipt totals and cell axes."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-snapshot-parity-")

from unittest.mock import patch  # noqa: E402

from spendguard import budget  # noqa: E402
from spendguard.analyze.spend_reporting import receipt_render, receipt_tally  # noqa: E402

FIXTURE_PROJECTS = ("snapshot-parity-alpha", "snapshot-parity-beta")
FIXTURE_VALUES = ("12.50", "7.25")
FIXTURE_CLOSED_DAY_OFFSET = 35
FIXTURE_GENERATION_RETRIES = 5
from _receipt_rollup_fixture import complete_receipt_fixture_rollup  # noqa: E402


def test_receipt_snapshot_matches_live_ledger_cells():
    day = receipt_tally._windows()[0]
    for index, (project, value) in enumerate(zip(FIXTURE_PROJECTS, FIXTURE_VALUES)):
        budget._record_spend_event(provider="fixture", model=None, kind="est_chat", cost=value,
                                   source="fixture", dedup_key=f"snapshot-parity-{index}",
                                   occurred_at=day + "T12:00:00+00:00", project=project)
    complete_receipt_fixture_rollup()
    live_cells = receipt_tally._est_cells()
    live_tallies = {project: receipt_tally.tally(project=project) for project in FIXTURE_PROJECTS}
    assert {cell["project"] for cell in live_cells} >= set(FIXTURE_PROJECTS)
    for project, value in zip(FIXTURE_PROJECTS, FIXTURE_VALUES):
        assert live_tallies[project]["est_value"]["month"] == float(value)
    from spendguard.analyze.spend_reporting import refresh_receipt_render_snapshot
    snapshot = refresh_receipt_render_snapshot()
    assert snapshot["est_cells"] == live_cells
    for project, live in live_tallies.items():
        actual = receipt_render.receipt_render_project_tally(snapshot, project)
        assert actual["est_value"] == live["est_value"]
        assert actual["api"] == live["api"]
    with patch("subprocess.Popen", side_effect=AssertionError("render started subprocess")):
        rendered = receipt_render.render_materialised_receipt_tree(snapshot, project=FIXTURE_PROJECTS[0])
    assert FIXTURE_PROJECTS[0] in rendered
    assert FIXTURE_PROJECTS[1] not in rendered
    assert "Actual $" in rendered and "Est value $" in rendered, rendered
    assert "$19.75" in rendered, rendered
    assert "all project" in rendered.lower() or "all-project" in rendered.lower(), rendered


def test_queue_background_owner_refreshes_receipt_snapshot():
    from spendguard.manage.token_operations import lane_queue
    from spendguard.analyze import spend_reporting

    refreshed = []

    def run_snapshot_operation(name, operation, **kwargs):
        if name == "receipt_render_snapshot":
            operation()

    with patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
         patch.object(lane_queue, "_release_drain_lock"), \
         patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_snapshot_operation), \
         patch.object(spend_reporting, "refresh_receipt_render_snapshot", side_effect=lambda **kwargs: refreshed.append(True)):
        assert lane_queue.run_queue_background_maintenance() == []
    assert refreshed == [True]




def test_receipt_snapshot_rollup_matches_full_scan_and_bounds_reads():
    """The actual refresh preserves estimate and basis cells across closed days."""
    import datetime
    from spendguard.store.money_ledger import ledger_project_est_rollup, ledger_receipt_est_rollup
    from spendguard.analyze.spend_reporting import refresh_receipt_render_snapshot, receipt_snapshot_materializer

    closed_days = 25
    today = datetime.datetime.now(datetime.timezone.utc).date()
    anchor = (today.replace(day=1) - datetime.timedelta(days=1)).replace(day=closed_days)
    windows = (anchor.isoformat(), (anchor - datetime.timedelta(days=6)).isoformat(),
               anchor.replace(day=1).isoformat())
    project = FIXTURE_PROJECTS[0]
    for offset in range(closed_days):
        day = (anchor - datetime.timedelta(days=offset)).isoformat()
        for kind, cost in (("est_chat", FIXTURE_VALUES[0]), ("realtime", FIXTURE_VALUES[1])):
            budget._record_spend_event(provider="fixture", model=None, kind=kind, cost=cost,
                                       basis=kind, source="fixture", project=project,
                                       dedup_key=f"rollup-parity-{kind}-{offset}",
                                       occurred_at=day + "T12:00:00+00:00")
    complete_receipt_fixture_rollup()
    from spendguard.store.reference_data import NANO_USD_PER_USD
    with budget.budget_projection_reader() as ledger:
        expected_days = dict(ledger._conn.execute(
            f"SELECT day,SUM(COALESCE(est_chat_usd_nano,0))/{NANO_USD_PER_USD}.0 FROM spend_events "
            "WHERE day>=? AND project_primary=? AND est_chat_usd IS NOT NULL AND billed=0 "
            f"AND {ledger._LIVE_FILTER} GROUP BY day", (min(windows[1:]), project)).fetchall())
        raw_basis = ledger.sum_by("cost_basis", since=windows[2],
                                  where={"is_meta": 0, "reconciled": 0}, filt=ledger._NOT_UNPRICED)
    expected_api = budget.spent_since(windows[2], project=project)
    expected_basis = {(key or ""): {"cost": float(value["usd"]), "n": value["n"]}
                      for key, value in raw_basis.items()}
    reads = []
    original = ledger_receipt_est_rollup.read_receipt_est_rollup
    original_project = ledger_project_est_rollup.read_project_est_rollup

    def trace_project_est_rollup(connection, *args, **kwargs):
        statements = []
        connection.set_trace_callback(statements.append)
        try:
            return original_project(connection, *args, **kwargs)
        finally:
            connection.set_trace_callback(None)
            reads.append((False, statements))

    def trace_receipt_rollup(instance, since, until, boundary, request_maintenance, *, basis=False):
        statements = []
        instance._conn.set_trace_callback(statements.append)
        try:
            return original(instance, since, until, boundary, request_maintenance, basis=basis)
        finally:
            instance._conn.set_trace_callback(None)
            reads.append((basis, statements))

    with patch.object(receipt_tally, "_windows", return_value=windows), \
         patch.object(receipt_snapshot_materializer, "_windows", return_value=windows), \
         patch.object(ledger_project_est_rollup, "read_project_est_rollup", trace_project_est_rollup), \
         patch.object(ledger_receipt_est_rollup, "read_receipt_est_rollup", trace_receipt_rollup):
        for _ in range(FIXTURE_GENERATION_RETRIES):
            snapshot = refresh_receipt_render_snapshot()
            if snapshot.get("reason") != "generation_changed":
                break
    assert isinstance(snapshot["est_cells"], list), snapshot["est_cells"]

    cell = next(cell for cell in snapshot["est_cells"] if cell["project"] == project)
    assert cell["by_day"] == expected_days
    assert cell["month"] == sum(value for day, value in expected_days.items() if day >= windows[2])
    assert snapshot["basis"] == expected_basis, (snapshot["basis"], expected_basis)
    with patch.object(receipt_tally, "_windows", return_value=windows):
        actual = receipt_render.receipt_render_project_tally(snapshot, project)
    assert actual["est_value"]["month"] == cell["month"]
    assert actual["api"]["month"] == expected_api
    assert {basis for basis, _ in reads} == {False, True}
    event_reads = [sql.lower() for _, statements in reads for sql in statements
                   if "from spend_events" in sql.lower()]
    assert event_reads
    for sql in event_reads:
        predicate = sql.partition(" where ")[2].replace(" ", "")
        assert "day=" in predicate or ("day>=" in predicate and "day<=" in predicate), sql


def test_receipt_snapshot_all_ledger_reads_are_bounded_and_cells_match():
    """Trace every SQLite connection through the complete background refresh."""
    import datetime
    import re
    import sqlite3
    from spendguard.analyze.spend_reporting import refresh_receipt_render_snapshot
    from spendguard.store.money_ledger import LLM_USD_COLS

    day = (datetime.datetime.now(datetime.timezone.utc).date()
           - datetime.timedelta(days=FIXTURE_CLOSED_DAY_OFFSET)).isoformat()
    budget._record_spend_event(provider="fixture", model=None, kind="realtime", cost=FIXTURE_VALUES[0],
                               source="fixture", project=FIXTURE_PROJECTS[1], intent="fixture-intent",
                               dedup_key="snapshot-complete-spy", occurred_at=day + "T12:00:00+00:00")
    complete_receipt_fixture_rollup()
    with budget.budget_projection_reader() as ledger:
        raw_intents = ledger.sum_by(["day", "intent"], cols=LLM_USD_COLS, filt=ledger._COUNTABLE)
    expected_intents = {}
    for (intent_day, intent), value in raw_intents.items():
        expected_intents.setdefault(intent_day, {})[intent or "(unlabelled)"] = {
            "cost": float(value["usd"]), "calls": value["n"]}
    statements = []
    original_connect = sqlite3.connect

    def trace_complete_snapshot_connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    with patch.object(sqlite3, "connect", side_effect=trace_complete_snapshot_connect):
        snapshot = refresh_receipt_render_snapshot()
    assert "project_tallies" not in snapshot
    assert snapshot["intent_by_day"] == expected_intents
    reads = [sql for sql in statements if re.search(
        r'\b(?:from|join)\s+(?:(?:"?\w+"?)\s*\.\s*)?["`\[]?(?:spend_events|calls)\b', sql, re.I)]
    assert reads, "the complete refresh query spy observed no ledger reads"
    for sql in reads:
        assert re.search(r"\bwhere\b[\s\S]*\b(?:day|ts)\s*(?:[<>=]|between\b)", sql, re.I), sql


if __name__ == "__main__":
    test_receipt_snapshot_matches_live_ledger_cells()
    test_queue_background_owner_refreshes_receipt_snapshot()
    test_receipt_snapshot_rollup_matches_full_scan_and_bounds_reads()
    test_receipt_snapshot_all_ledger_reads_are_bounded_and_cells_match()
