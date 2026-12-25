"""Consumer read contracts over isolated SQLite ledger snapshots."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-consumer-ledger-read-accessors-", enabled=__name__ == "__main__")
import sqlite3

from spendguard.store.spend_search.ledger_read import (
    read_intent_day_token_costs,
    read_intent_routing_calls,
    read_intent_day_model_billed_split,
    read_intent_staged_run_evidence,
    read_recorded_call_total,
)
from spendguard.store.spend_search.ledger_read_contracts import unfinished_exposure_of

TEST_INTENT = "consumer:review"
TEST_PREFIX = "consumer:%"
TEST_DAY = "2026-01-02"
TEST_LATER_DAY = "2026-01-03"
TEST_BATCH_CAP = 10


def _seed_consumer_ledger(tmp_path, *, legacy=False):
    path = tmp_path / "ledger.sqlite"
    with sqlite3.connect(path) as connection:
        columns = """ts TEXT, intent TEXT, model TEXT, kind TEXT, executor TEXT,
                     in_tok INTEGER, out_tok INTEGER, latency REAL, finish TEXT,
                     disposition TEXT, redirect_reason TEXT, requested_model TEXT,
                     served_model TEXT, prompt_hash TEXT, resolved_lane TEXT,
                     settlement_complete INTEGER, input_cost_floor REAL"""
        if not legacy:
            columns += ", cost REAL, fell_from TEXT"
        connection.execute(f"CREATE TABLE calls ({columns})")
        connection.execute("""CREATE TABLE batch_jobs
                           (intent TEXT, n_rows INTEGER, submitted_ts TEXT)""")
        common = (TEST_DAY + "T01:00:00", TEST_INTENT, "model-a", "realtime",
                  "lane-a", 3, 5, 0.5, "stop", "served", "none",
                  "model-a", "model-a", "hash-a", "lane-a", 0, 0.0)
        if legacy:
            connection.execute("INSERT INTO calls VALUES (" + ",".join("?" for _ in common) + ")", common)
        else:
            connection.execute("INSERT INTO calls VALUES (" + ",".join("?" for _ in range(len(common)+2)) + ")",
                               common + (0.0, None))
            connection.execute("INSERT INTO calls VALUES (" + ",".join("?" for _ in range(len(common)+2)) + ")",
                               (TEST_DAY + "T02:00:00",) + common[1:5] + (7, 11) + common[7:15]
                               + (1, 0.0, 2.5, "lane-b"))
            connection.execute("INSERT INTO batch_jobs VALUES (?,?,?)",
                               (TEST_INTENT, 4, TEST_LATER_DAY + "T01:00:00"))
            connection.execute("INSERT INTO batch_jobs VALUES (?,?,?)",
                               (TEST_INTENT, TEST_BATCH_CAP+1, TEST_DAY + "T01:00:00"))
    return path


def test_consumer_aggregate_and_routing_reads(tmp_path):
    path = _seed_consumer_ledger(tmp_path)
    aggregate, = read_intent_day_token_costs(TEST_PREFIX, TEST_DAY, path)
    assert (aggregate["day"], aggregate["intent"], aggregate["n"]) == (TEST_DAY, TEST_INTENT, 2)
    assert (aggregate["in_tok"], aggregate["out_tok"], aggregate["cost"]) == (10, 16, 2.5)
    assert aggregate["priced"] == 1 and aggregate["cost_status"] == "priced"
    routing = read_intent_routing_calls(TEST_PREFIX, TEST_DAY, path)
    assert len(routing) == 2
    assert routing[1]["fell_from"] == "lane-b"
    assert routing[1]["requested_model"] == "model-a"
    split, = read_intent_day_model_billed_split(TEST_PREFIX, TEST_DAY, path)
    assert (split["n"], split["cost"], split["billed_count"]) == (2, 2.5, 1)
    assert (split["free_in_tok"], split["free_out_tok"]) == (3, 5)
    assert split["cost_status"] == "priced"


def test_staged_run_reads_batches_and_realtime_in_one_result(tmp_path):
    path = _seed_consumer_ledger(tmp_path)
    result = read_intent_staged_run_evidence(TEST_INTENT, TEST_BATCH_CAP, path)
    assert len(result["batch_rows"]) == 1
    assert result["batch_rows"][0]["n_rows"] == 4
    assert result["realtime_count"] == 2
    assert result["realtime_last_ts"] == TEST_DAY + "T02:00:00"


def test_absent_cost_and_routing_columns_are_unknown(tmp_path):
    path = _seed_consumer_ledger(tmp_path, legacy=True)
    aggregate, = read_intent_day_token_costs(TEST_PREFIX, TEST_DAY, path)
    assert aggregate["cost"] is None and aggregate["priced"] is None
    assert aggregate["cost_status"] == "unknown"
    routing, = read_intent_routing_calls(TEST_PREFIX, TEST_DAY, path)
    assert routing["cost"] is None and routing["fell_from"] is None
    assert routing["cost_status"] == "unknown"
    split, = read_intent_day_model_billed_split(TEST_PREFIX, TEST_DAY, path)
    assert split["cost"] is None and split["billed_count"] is None
    assert split["free_in_tok"] is None and split["cost_status"] == "unknown"


def test_recorded_total_unsettled_opt_in(tmp_path):
    path = _seed_consumer_ledger(tmp_path)
    for total in (read_recorded_call_total(path), read_recorded_call_total(path, allow_unsettled=True)):
        assert total == 2.5
        assert unfinished_exposure_of(total).count == 1


def test_cli_and_mcp_share_consumer_operations(tmp_path, capsys):
    from spendguard.interface.cli import ledger_read_cli
    from spendguard.interface.mcp_server import capability_ledger_read_operation
    path = _seed_consumer_ledger(tmp_path)
    arguments = {"operation": "intent-day-token-costs", "intent_prefix": TEST_PREFIX,
                 "since_day": TEST_DAY, "path": str(path)}
    mcp_result = capability_ledger_read_operation(arguments)
    assert mcp_result["rows"][0]["cost"] == 2.5
    assert ledger_read_cli(["intent-day-token-costs", "--intent-prefix", TEST_PREFIX,
                            "--since-day", TEST_DAY, "--path", str(path)]) == 0
    import json
    cli_result = json.loads(capsys.readouterr().out)
    assert cli_result == mcp_result


if __name__ == "__main__":
    from tempfile import TemporaryDirectory
    from pathlib import Path

    from contextlib import redirect_stdout
    from io import StringIO

    class Capture:
        def readouterr(self):
            class Result:
                out = self.output.getvalue()
            return Result()

    for check in (test_consumer_aggregate_and_routing_reads,
                  test_staged_run_reads_batches_and_realtime_in_one_result,
                  test_absent_cost_and_routing_columns_are_unknown,
                  test_recorded_total_unsettled_opt_in):
        with TemporaryDirectory() as directory:
            check(Path(directory))
    with TemporaryDirectory() as directory:
        capture = Capture()
        capture.output = StringIO()
        with redirect_stdout(capture.output):
            test_cli_and_mcp_share_consumer_operations(Path(directory), capture)
    print("Consumer ledger read accessors: pass")
