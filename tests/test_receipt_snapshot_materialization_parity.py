"""Background snapshot preserves the live ledger's receipt totals and cell axes."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-snapshot-parity-")

from unittest.mock import patch  # noqa: E402

from spendguard import budget  # noqa: E402
from spendguard.analyze.spend_reporting import receipt_render, receipt_tally  # noqa: E402

FIXTURE_PROJECTS = ("snapshot-parity-alpha", "snapshot-parity-beta")
FIXTURE_VALUES = ("12.50", "7.25")


def test_receipt_snapshot_matches_live_ledger_cells():
    day = receipt_tally._windows()[0]
    for index, (project, value) in enumerate(zip(FIXTURE_PROJECTS, FIXTURE_VALUES)):
        budget._record_spend_event(provider="fixture", model=None, kind="est_chat", cost=value,
                                   source="fixture", dedup_key=f"snapshot-parity-{index}",
                                   occurred_at=day + "T12:00:00+00:00", project=project)
    live_cells = receipt_tally._est_cells()
    live_tallies = {project: receipt_tally.tally(project=project) for project in FIXTURE_PROJECTS}
    assert {cell["project"] for cell in live_cells} >= set(FIXTURE_PROJECTS)
    for project, value in zip(FIXTURE_PROJECTS, FIXTURE_VALUES):
        assert live_tallies[project]["est_value"]["month"] == float(value)
    from spendguard.analyze.spend_reporting import refresh_receipt_render_snapshot
    snapshot = refresh_receipt_render_snapshot()
    assert snapshot["est_cells"] == live_cells
    for project, live in live_tallies.items():
        assert snapshot["project_tallies"][project]["est_value"] == live["est_value"]
        assert snapshot["project_tallies"][project]["api"] == live["api"]
    with patch("sqlite3.connect", side_effect=AssertionError("render opened database")), \
         patch("subprocess.Popen", side_effect=AssertionError("render started subprocess")):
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

    def run_snapshot_operation(name, operation):
        if name == "receipt_render_snapshot":
            operation()

    with patch.object(lane_queue, "_acquire_drain_lock", return_value=1), \
         patch.object(lane_queue, "_release_drain_lock"), \
         patch.object(lane_queue, "run_recorded_background_maintenance", side_effect=run_snapshot_operation), \
         patch.object(spend_reporting, "refresh_receipt_render_snapshot", side_effect=lambda **kwargs: refreshed.append(True)):
        assert lane_queue.run_queue_background_maintenance() == []
    assert refreshed == [True]


if __name__ == "__main__":
    test_receipt_snapshot_matches_live_ledger_cells()
    test_queue_background_owner_refreshes_receipt_snapshot()
