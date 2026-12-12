"""Context reports remain complete when raw turns exceed the ledger read cap."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-cc-context-aggregate-reads-")
import contextlib
import io
import statistics

import pytest

from spendguard import budget, claudecode, config
from spendguard.store.spend_search import ledger_read

CAP = 2
MIN_CONTEXT = 5
MIN_TURNS = 2
CONVERSATIONS = {
    "a": [20, 0, 10, 10],
    "b": [8, 8, 8],
    "c": [1],
    "d": [1, 1],
}
FRACTIONAL_BOUND = 0.1
FRACTIONAL_EVENT = "1970-01-01T00:00:00.500000+00:00"


def test_cc_context_aggregates_exceed_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "db_path", lambda: tmp_path / "fixture.db")
    monkeypatch.setattr(ledger_read, "DEFAULT_LEDGER_READ_ROW_CAP", CAP)
    monkeypatch.setattr(config, "LEDGER_READ_ROW_CAP", CAP)
    monkeypatch.setattr(claudecode, "_cache_read_rate", lambda model: 1.0)
    for conversation, contexts in CONVERSATIONS.items():
        for turn, context in enumerate(contexts):
            budget._record_spend_event("anthropic", "fixture-model", "est_chat", 0.01,
                conv_id=conversation, occurred_at=f"2026-01-{turn + 1:02d}", in_tok=context,
                cache_read_tok=0, cache_write_tok=0, source="claude-code",
                dedup_key=f"{conversation}-{turn}")
    # The previous implementation consumed this exact uncapped raw read.
    with pytest.raises(ledger_read.LedgerReadTooLarge) as overflow:
        ledger_read.read_cc_conversation_turns()
    print(f"PASS old raw-read path raises {type(overflow.value).__name__}")
    trajectory = claudecode.context_trajectory("a")
    assert trajectory["turns"] == len(CONVERSATIONS["a"])
    assert trajectory["current"] == CONVERSATIONS["a"][-1]
    assert trajectory["max"] == max(CONVERSATIONS["a"])
    assert trajectory["mean"] == statistics.mean(CONVERSATIONS["a"])
    assert claudecode.measured_compaction_ratio() == (2.0, 1)
    rows, ratio, stats = claudecode.compaction_candidates(MIN_CONTEXT, MIN_TURNS, limit=1)
    assert ratio == (2.0, 1)
    assert len(rows) == stats["returned"] == 1
    assert stats == {"examined": 4, "flagged": 2, "returned": 1,
                     "too_few_turns": 1, "below_threshold": 1}
    # Reconstruct the original Python fold with an under-cap read.
    monkeypatch.setattr(ledger_read, "DEFAULT_LEDGER_READ_ROW_CAP", sum(map(len, CONVERSATIONS.values())))
    old_rows = claudecode._cc_conv_rows()
    old_ratios = []
    for sequence in old_rows.values():
        previous = None
        for _, _, fresh, cached, written in sequence:
            context = fresh + cached + written
            if previous and context > 0 and previous / context >= 2.0:
                old_ratios.append(previous / context)
            if context > 0:
                previous = context
    assert claudecode.measured_compaction_ratio() == (statistics.median(old_ratios), len(old_ratios))
    for conversation, sequence in old_rows.items():
        contexts = [fresh + cached + written for _, _, fresh, cached, written in sequence]
        observed = claudecode.context_trajectory(conversation)
        assert (observed["turns"], observed["current"], observed["max"], observed["mean"]) == (
            len(contexts), contexts[-1], max(contexts), statistics.mean(contexts))
    expected = {conversation for conversation, sequence in old_rows.items()
                if len(sequence) >= MIN_TURNS and all(
                    fresh + cached + written >= MIN_CONTEXT
                    for _, _, fresh, cached, written in sequence[-MIN_TURNS:])}
    full_rows, _, full_stats = claudecode.compaction_candidates(MIN_CONTEXT, MIN_TURNS, limit=len(old_rows))
    expected_rows = []
    for conversation in expected:
        sequence = old_rows[conversation]
        contexts = [fresh + cached + written for _, _, fresh, cached, written in sequence]
        recurring = sequence[-1][3] * 1.0
        expected_rows.append({"conv_id": conversation, "turns": len(sequence), "current": contexts[-1],
                              "mean": statistics.mean(contexts), "recurring_read_usd_per_turn": recurring,
                              "compact_k": 2.0, "saved_usd_per_turn": recurring * (1.0 - 1.0 / 2.0)})
    assert sorted(full_rows, key=lambda row: row["conv_id"]) == sorted(expected_rows, key=lambda row: row["conv_id"])
    assert full_stats == {"examined": len(old_rows), "flagged": len(expected), "returned": len(expected),
                          "too_few_turns": 1, "below_threshold": 1}


def test_cc_candidate_pages_share_snapshot(tmp_path, monkeypatch):
    import sqlite3

    test_cc_context_aggregates_exceed_cap(tmp_path, monkeypatch)
    database = tmp_path / "fixture.db"
    monkeypatch.setattr(config, "db_path", lambda: database)
    pages = ledger_read.read_cc_compaction_scan(MIN_CONTEXT, 1, limit=1)
    first, scan = next(pages)
    assert first[0]["conv_id"] == "a" and scan["flagged"] == 2
    with sqlite3.connect(database) as writer:
        writer.execute("INSERT INTO spend_events (source, conv_id, occurred_at, in_tok) VALUES (?, ?, ?, ?)",
                       ("claude-code", "0", "2026-01-01", MIN_CONTEXT))
    remaining = [row["conv_id"] for rows, _ in pages for row in rows]
    assert remaining == ["b"]
    assert sum(len(rows) for rows, _ in ledger_read.read_cc_compaction_scan(MIN_CONTEXT, 1, limit=1)) == 3


def test_cc_candidate_surfaces_report_returned(monkeypatch):
    from spendguard import compaction
    from spendguard.interface import mcp_server

    requested = []
    stats = {"examined": 2, "flagged": 2, "returned": 0, "below_threshold": 0, "too_few_turns": 0}

    def candidate_fixture(*args, **kwargs):
        requested.append(kwargs["limit"])
        return [], (None, 0), stats

    monkeypatch.setattr(claudecode, "compaction_candidates", candidate_fixture)
    monkeypatch.setattr(compaction, "compact_snippet", lambda: "fixture")
    monkeypatch.setattr(mcp_server, "_cc_titles", lambda: {})
    response = mcp_server.capability_compaction_candidates_operation({"limit": 1})
    assert response["flagged"] == 2 and response["returned"] == 0
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        claudecode.context_cmd(top=1)
    assert "0 returned" in output.getvalue()
    assert requested == [1, 1]


def test_cc_fractional_occurred_at_filters(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(config, "db_path", lambda: tmp_path / "fixture.db")
    with sqlite3.connect(config.db_path()) as connection:
        connection.execute("CREATE TABLE spend_events (source TEXT, conv_id TEXT, occurred_at TEXT, "
                           "model TEXT, in_tok INTEGER, cache_read_tok INTEGER, cache_write_tok INTEGER)")
        connection.execute("INSERT INTO spend_events (source, conv_id, occurred_at, in_tok) VALUES (?, ?, ?, ?)",
                           ("claude-code", "fractional", FRACTIONAL_EVENT, MIN_CONTEXT))

    def filtered_counts():
        turns = ledger_read.read_cc_conversation_turns(FRACTIONAL_BOUND)
        pages = ledger_read.read_cc_compaction_scan(MIN_CONTEXT, 1, min_day=FRACTIONAL_BOUND)
        return len(turns), sum(len(rows) for rows, _ in pages)

    assert filtered_counts() == (1, 1)
    original_binder = ledger_read.bind_ledger_time_bound
    monkeypatch.setattr(ledger_read, "bind_ledger_time_bound",
                        lambda bound, precision="second": original_binder(bound, precision="second"))
    assert filtered_counts() == (0, 0), "second-precision mutation must exclude both events"


if __name__ == "__main__":
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as fixture_directory, pytest.MonkeyPatch.context() as fixture_patch:
        test_cc_candidate_pages_share_snapshot(Path(fixture_directory), fixture_patch)
    print("PASS test_cc_context_aggregates_exceed_cap")
    print("PASS test_cc_candidate_pages_share_snapshot")
    with pytest.MonkeyPatch.context() as fixture_patch:
        test_cc_candidate_surfaces_report_returned(fixture_patch)
    print("PASS test_cc_candidate_surfaces_report_returned")
    with TemporaryDirectory() as fixture_directory, pytest.MonkeyPatch.context() as fixture_patch:
        test_cc_fractional_occurred_at_filters(Path(fixture_directory), fixture_patch)
    print("PASS test_cc_fractional_occurred_at_filters (second-precision mutation excluded both)")
