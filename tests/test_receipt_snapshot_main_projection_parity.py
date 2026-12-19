"""Compare snapshot projections with the unmodified main receipt implementation."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-main-projection-parity-")

import importlib.util  # noqa: E402
import inspect  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
from pathlib import Path  # noqa: E402

from spendguard import budget  # noqa: E402
from spendguard.analyze.spend_reporting import receipt_cli  # noqa: E402
from spendguard.analyze.spend_reporting.receipt_section_output import ReceiptSectionUnavailable  # noqa: E402

MAIN_RECEIPT_TALLY = Path(__file__).parent / "fixtures" / "receipt_main_288cf97c_tally.py"
PARITY_EVENTS = (
    {"project": "projection-alpha", "cost": "12.50", "kind": "est_chat", "intent": "research", "basis": "subscription"},
    {"project": "projection-beta", "cost": "7.25", "kind": "est_chat", "intent": "coding", "basis": "subscription"},
    {"project": "projection-alpha", "cost": "3.00", "kind": "api", "intent": "research", "basis": "metered"},
    {"project": "projection-beta", "cost": "4.25", "kind": "api", "intent": "coding", "basis": "metered"},
)
DIAGNOSTIC_MAIN_FUNCTIONS = {
    "plan_label": "_plan_label", "lane_activity": "_lane_activity", "routed_lane_value": "_routed_lane_value",
    "est_by_source": "_est_by_source", "basis_lines": "_basis_line", "unpriced": "_unpriced_lines",
    "truncated": "_truncated_lines", "quarantine": "_quarantine_lines",
}


def test_receipt_tally_signature_matches_main():
    from spendguard.analyze.spend_reporting import receipt_tally

    spec = importlib.util.spec_from_file_location(
        "spendguard.analyze.spend_reporting.receipt_main_signature_reference", MAIN_RECEIPT_TALLY)
    main = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main)
    assert inspect.signature(receipt_tally.tally) == inspect.signature(main.tally)


def test_receipt_snapshot_matches_main_projection_cells():
    spec = importlib.util.spec_from_file_location(
        "spendguard.analyze.spend_reporting.receipt_main_projection_reference", MAIN_RECEIPT_TALLY)
    main = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main)
    today, week, month = main._windows()
    for index, event in enumerate(PARITY_EVENTS):
        budget._record_spend_event(provider="fixture", model=None, source="fixture", dedup_key=f"parity-{index}",
                                   occurred_at=today + "T12:00:00+00:00", **event)
    expected_tallies = {project: main.tally(project=project) for project in
                        {event["project"] for event in PARITY_EVENTS}}
    expected_tally = main.tally()
    expected_cells = main._est_cells()
    expected_basis = budget.by_basis(month)
    expected_diagnostics = {key: getattr(main, name)() for key, name in DIAGNOSTIC_MAIN_FUNCTIONS.items()}
    expected_intents = {window: budget.by_intent(since=since) for window, since in
                        (("today", today), ("week", week), ("month", month), ("all", None))}
    assert expected_tally["api"]["today"] > 0 and expected_tally["est_value"]["today"] > 0
    assert len(expected_cells) >= len(expected_tallies)
    assert any(expected_intents["today"].values())
    from spendguard.analyze.spend_reporting import refresh_receipt_render_snapshot
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup
    complete_receipt_fixture_rollup()
    snapshot = refresh_receipt_render_snapshot()
    assert snapshot["tally"] == expected_tally
    from spendguard.analyze.spend_reporting.receipt_render import receipt_render_project_tally
    assert "project_tallies" not in snapshot
    for project, expected in expected_tallies.items():
        assert receipt_render_project_tally(snapshot, project) == expected
    assert snapshot["est_cells"] == expected_cells
    assert snapshot["basis"] == expected_basis
    for key, value in expected_diagnostics.items():
        if isinstance(value, ReceiptSectionUnavailable):
            value = {"error": value.reason}
        assert snapshot["diagnostics"][key] == value, (key, snapshot["diagnostics"][key], value)
    for window, options in (("today", {"today_only": True}), ("week", {"week_only": True}),
                            ("month", {}), ("all", {"all_time": True})):
        output = io.StringIO()
        receipt_cli._render_intent_receipt_to_stream(as_json=True, output=output, snapshot=snapshot, **options)
        actual = json.loads(output.getvalue())
        assert actual["by_intent"] == expected_intents[window], window
        assert actual["total_usd"] == sum(item["cost"] for item in expected_intents[window].values())
        assert actual["calls"] == sum(item["calls"] for item in expected_intents[window].values())


if __name__ == "__main__":
    test_receipt_tally_signature_matches_main()
    test_receipt_snapshot_matches_main_projection_cells()
    print("PASS receipt snapshot main projection cells")
