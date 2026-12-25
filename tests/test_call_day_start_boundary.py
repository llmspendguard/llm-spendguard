"""The calls ledger assigns day-only timestamps to the start of their UTC day."""
import datetime
from pathlib import Path
import tempfile
from unittest import mock

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix=__name__)

from spendguard import calls, config
from spendguard.store.spend_search import ledger_read

BOUNDARY_DAY = "2026-04-12"
BOUNDARY_PREVIOUS_DAY = "2026-04-11"
BOUNDARY_NEXT_DAY = "2026-04-13"
BOUNDARY_EMPTY_DAY = "2026-04-14"
BOUNDARY_START = BOUNDARY_DAY + "T00:00:00+00:00"
BOUNDARY_LATER = BOUNDARY_DAY + "T12:00:00+00:00"
BOUNDARY_TIMESTAMPS = (BOUNDARY_PREVIOUS_DAY, BOUNDARY_DAY, BOUNDARY_START,
                       BOUNDARY_LATER, BOUNDARY_NEXT_DAY)
BOUNDARY_DATABASE_NAME = "call-day-boundary.sqlite"


def seed_boundary_partition_ledger(path):
    connection = config.open_ledger_connection(path)
    calls._ensure_call_observation_schema(connection)
    for index, timestamp in enumerate(BOUNDARY_TIMESTAMPS):
        connection.execute("INSERT INTO calls (id, ts, intent, provider, model, kind, executor, in_tok, out_tok, cost, "
                           "cost_nano, finish, fell_from, settlement_complete, input_cost_floor_nano) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (str(index), timestamp, "boundary", "api", "boundary", "realtime", "api", 1, 1, 1,
                            ledger_read.NANO_USD_PER_USD, "length", "fallback", 1, ledger_read.NANO_USD_PER_USD))
    connection.commit()
    connection.close()


def check_call_boundary_readers(path):
    midnight = datetime.datetime.fromisoformat(BOUNDARY_START)
    spellings = ((BOUNDARY_START, {BOUNDARY_DAY, BOUNDARY_START, BOUNDARY_LATER, BOUNDARY_NEXT_DAY}),
                 (BOUNDARY_START.replace("+00:00", "Z"), {BOUNDARY_DAY, BOUNDARY_LATER, BOUNDARY_NEXT_DAY}),
                 (BOUNDARY_START.replace("T", "t"), {BOUNDARY_DAY, BOUNDARY_NEXT_DAY}),
                 (midnight.timestamp(), {BOUNDARY_DAY, BOUNDARY_START, BOUNDARY_LATER, BOUNDARY_NEXT_DAY}),
                 (midnight, {BOUNDARY_DAY, BOUNDARY_START, BOUNDARY_LATER, BOUNDARY_NEXT_DAY}))
    for bound, expected in spellings:
        actual = {row["ts"] for row in ledger_read.read_recent_calls(since=bound, path=path)}
        assert actual == expected, (bound, actual)
    for bound, expected in ((BOUNDARY_LATER, {BOUNDARY_LATER, BOUNDARY_NEXT_DAY}),
                            (BOUNDARY_DAY, {BOUNDARY_DAY, BOUNDARY_START, BOUNDARY_LATER, BOUNDARY_NEXT_DAY})):
        actual = {row["ts"] for row in ledger_read.read_recent_calls(since=bound, path=path)}
        assert actual == expected, (bound, actual)


def check_call_boundary_partition(path):
    from spendguard.store.spend_search.call_time_boundary import ledger_time_boundary_predicate

    connection = config.open_ledger_connection(path)
    before = tuple(connection.execute("SELECT id, ts FROM calls WHERE length(ts) = ? ORDER BY id", (len(BOUNDARY_DAY),)))
    for bound in (BOUNDARY_START, BOUNDARY_LATER, BOUNDARY_DAY, BOUNDARY_EMPTY_DAY + "T00:00:00+00:00"):
        selected = {}
        for comparison in ("<", ">=", "<=", ">"):
            normalized = ledger_read.normalize_ledger_time_bound(bound, "boundary", comparison)
            fragment, parameters = ledger_time_boundary_predicate("ts", normalized)
            selected[comparison] = {row[0] for row in connection.execute("SELECT ts FROM calls WHERE " + fragment, parameters)}
        for left, right in (("<", ">="), ("<=", ">")):
            assert not selected[left] & selected[right], (bound, left, right)
            assert selected[left] | selected[right] == set(BOUNDARY_TIMESTAMPS), (bound, left, right)
        if bound == BOUNDARY_START:
            assert selected["<"] == {BOUNDARY_PREVIOUS_DAY}
            assert selected[">="] == {BOUNDARY_DAY, BOUNDARY_START, BOUNDARY_LATER, BOUNDARY_NEXT_DAY}
            assert selected["<="] == {BOUNDARY_PREVIOUS_DAY, BOUNDARY_DAY, BOUNDARY_START}
            assert selected[">"] == {BOUNDARY_LATER, BOUNDARY_NEXT_DAY}
    after = tuple(connection.execute("SELECT id, ts FROM calls WHERE length(ts) = ? ORDER BY id", (len(BOUNDARY_DAY),)))
    assert before == after
    connection.close()


def check_boundary_consumer_accessors(path):
    """Assert concrete counts and rows from each applicable ledger reader."""
    from spendguard.store.call_corpus import call_corpus_accessors

    expected_times = {BOUNDARY_DAY, BOUNDARY_START, BOUNDARY_LATER, BOUNDARY_NEXT_DAY}
    for bound, expected_count in ((BOUNDARY_START, 4), (BOUNDARY_LATER, 2), (BOUNDARY_DAY, 4)):
        assert ledger_read.read_filtered_ledger_count(table="calls", since=bound, path=path) == expected_count
        assert ledger_read.count_recent_call_tests("boundary", bound, ("realtime",), path=path) == expected_count
        assert ledger_read.read_call_intent_cost("boundary", bound, path=path) == expected_count
        assert ledger_read.read_call_lane_outcomes("api", since=bound, path=path)[0]["n"] == expected_count
        assert ledger_read.read_call_metered_intents(bound, path=path)[0]["n"] == expected_count
        assert ledger_read.read_lane_fallback_costs(bound, path=path)[0]["n"] == expected_count
        assert len(ledger_read.read_prompt_lint_evidence(since=bound, path=path)) == expected_count
        assert ledger_read.read_receipt_truncation_groups(bound, path=path)[0]["n"] == expected_count
        assert len(ledger_read.read_intent_routing_calls("boundary%", bound, path=path)) == expected_count
        assert sum(row["n"] for row in ledger_read.read_intent_day_model_billed_split("boundary%", bound, path=path)) == expected_count
        assert len(ledger_read.read_calibration_actuals(intent="boundary", since=bound, until=BOUNDARY_NEXT_DAY, path=path)) == expected_count
        with config.open_ledger_connection(path) as connection:
            available = {row[1] for row in connection.execute("PRAGMA table_info(calls)")}
            total = call_corpus_accessors.query_intent_spend_total(
                connection, available, bound, "boundary", True, ledger_read._prefer_nano_else_legacy_column,
                {"cost": "cost_nano"}, ledger_read.NANO_USD_PER_USD)
            assert total == expected_count
            connection.execute("SAVEPOINT unfinished_boundary")
            connection.execute("UPDATE calls SET settlement_complete=0 WHERE intent=?", ("boundary",))
            unfinished = ledger_read._read_unfinished_call_exposure(connection, bound, intent="boundary")
            assert unfinished.count == expected_count
            connection.execute("ROLLBACK TO unfinished_boundary")
            connection.execute("RELEASE unfinished_boundary")
    assert {row["ts"] for row in ledger_read.read_calibration_actuals(intent="boundary", since=BOUNDARY_START, until=BOUNDARY_NEXT_DAY, path=path)} == expected_times
    assert {row["ts"] for row in ledger_read.read_calibration_calls("internal%", as_of=BOUNDARY_START, path=path)} == {BOUNDARY_PREVIOUS_DAY, BOUNDARY_DAY, BOUNDARY_START}
    for bound, expected in ((BOUNDARY_START, (1.0, 1, 1.0, 4)),
                            (BOUNDARY_LATER, (1.0, 3, 1.0, 2)),
                            (BOUNDARY_DAY, (1.0, 1, 1.0, 4))):
        rates = ledger_read.read_realized_call_rates("boundary", bound, path=path)
        assert tuple(rates.values) == expected
    class BoundaryClock(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(BOUNDARY_START)

    with mock.patch.object(ledger_read.datetime, "datetime", BoundaryClock):
        assert {(row["d"], row["n"]) for row in ledger_read.read_cost_integrity_buckets(0, path=path)} == {(BOUNDARY_DAY, 3), (BOUNDARY_NEXT_DAY, 1)}
    clause, parameters = ledger_read._route_realized_where_clause("boundary", BOUNDARY_START, BOUNDARY_NEXT_DAY)
    with config.open_ledger_connection(path) as connection:
        assert {row[0] for row in connection.execute("SELECT ts FROM calls WHERE " + clause, parameters)} == expected_times
        connection.execute("UPDATE calls SET intent=? WHERE ts=?", ("boundary:day", BOUNDARY_DAY))
        connection.execute("SAVEPOINT unfinished_family")
        connection.execute("UPDATE calls SET settlement_complete=0")
        family = ledger_read._read_unfinished_call_exposure(connection, BOUNDARY_START).matching(
            lambda call: call["intent"].startswith("boundary"))
        assert {call["intent"] for call in family.rows} == {"boundary", "boundary:day"}
        connection.execute("ROLLBACK TO unfinished_family")
        connection.execute("RELEASE unfinished_family")
        connection.execute("UPDATE calls SET intent=? WHERE ts=?", ("boundary", BOUNDARY_DAY))
        connection.execute("UPDATE calls SET kind='subscription'")
        connection.commit()
    assert {row["ts"] for row in ledger_read.read_lane_subscription_calls(BOUNDARY_START, {"api"}, path=path)} == expected_times
    assert ledger_read.read_receipt_lane_activity(BOUNDARY_START, path=path)[0]["n"] == 4
    assert [(row["day"], row["n"]) for row in ledger_read.read_intent_day_token_costs("boundary%", BOUNDARY_DAY, path=path)] == [(BOUNDARY_DAY, 3), (BOUNDARY_NEXT_DAY, 1)]
    from spendguard.analyze.spend_reporting import receipt_tally
    from spendguard.store.spend_search import ledger_read_accessors
    with mock.patch.object(receipt_tally, "_windows", return_value=(BOUNDARY_START,) * 3), \
         mock.patch.object(ledger_read_accessors, "resolve_read_receipt_truncation_groups", side_effect=lambda since: ledger_read.read_receipt_truncation_groups(since, path=path)), \
         mock.patch.object(ledger_read_accessors, "resolve_read_filtered_ledger_count", side_effect=lambda **kwargs: ledger_read.read_filtered_ledger_count(path=path, **kwargs)), \
         mock.patch.object(receipt_tally, "truncation_remedy", return_value=("label", "advice", "")):
        assert "4/4 calls" in receipt_tally._truncation_rows(None)[0]
    with config.open_ledger_connection(path) as connection:
        connection.execute("UPDATE calls SET settlement_complete=0")
        connection.commit()
    for bound, expected_count in ((BOUNDARY_START, 4), (BOUNDARY_LATER, 2), (BOUNDARY_DAY, 4)):
        assert ledger_read.read_incomplete_call_settlements(bound, path=path)["n"] == expected_count



def check_day_start_boundary_regressions():
    with tempfile.TemporaryDirectory(prefix="call-day-boundary-") as directory:
        path = Path(directory) / BOUNDARY_DATABASE_NAME
        seed_boundary_partition_ledger(path)
        check_call_boundary_partition(path)
        with config.open_ledger_connection(path) as connection:
            original = tuple(connection.execute("SELECT id, ts FROM calls ORDER BY id"))
        check_call_boundary_readers(path)
        check_boundary_consumer_accessors(path)
        with config.open_ledger_connection(path) as connection:
            assert tuple(connection.execute("SELECT id, ts FROM calls ORDER BY id")) == original


if __name__ == "__main__":
    check_day_start_boundary_regressions()
    print("call day-start boundary regressions passed")
