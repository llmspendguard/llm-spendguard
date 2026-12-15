"""Disclosure must describe each calls boundary without altering reader values."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-call-time-disclosure-contract-")
import datetime
import copy
import json
import pickle
import tempfile
from pathlib import Path
from unittest import mock

from test_call_day_start_boundary import (
    BOUNDARY_DAY, BOUNDARY_EMPTY_DAY, BOUNDARY_START, BOUNDARY_LATER,
    seed_boundary_partition_ledger,
)
from spendguard import config
from spendguard.store.call_corpus import call_corpus_accessors
from spendguard.store.spend_search import ledger_read
from spendguard.store.spend_search.call_time_boundary import ledger_time_boundary_predicate
from spendguard.store.spend_search.call_time_disclosure import (
    CallTimeDisclosure, attach_call_time_disclosure, call_time_bound_includes_day,
    get_call_time_disclosure, build_call_time_disclosure, CALL_TIME_NO_DAY,
    CALL_TIME_NOT_APPLICABLE, CALL_TIME_INSTANT_GRANULARITY,
    CALL_TIME_DAY_GRANULARITY, CALL_TIME_NULL_BOUND, CallTimeStreamNotStarted,
)

DISCLOSURE_INTENT = "boundary"
DISCLOSURE_PATTERN = "boundary%"
DISCLOSURE_DATABASE = "disclosure.sqlite"
DISCLOSURE_NO_DAY_BOUND = "invalid-bound"
DISCLOSURE_STREAM_EXECUTOR = "api"
DISCLOSURE_STREAM_META_PATTERN = "internal%"
DISCLOSURE_STREAM_SUBSCRIPTION_KIND = "subscription"
DISCLOSURE_OPERATOR_RESULTS = {
    ">=": (True, True, False), ">": (False, False, False),
    "<=": (True, True, True), "<": (False, False, True),
}


DISCLOSURE_REQUIRED_NULL_READERS = {
    "read_intent_day_token_costs", "read_intent_routing_calls",
    "read_intent_day_model_billed_split", "read_receipt_lane_activity",
    "read_receipt_truncation_groups", "read_call_intent_cost",
    "read_call_metered_intents", "count_recent_call_tests",
    "read_lane_subscription_calls", "read_calibration_actuals",
}


def assert_disclosure_null_entry(entry, parameter, operator, bound_text=CALL_TIME_NULL_BOUND):
    assert (entry.parameter, entry.operator, entry.bound_text, entry.day,
            entry.day_resolution_rows, entry.included) == (
                parameter, operator, bound_text, CALL_TIME_NO_DAY,
                CALL_TIME_NOT_APPLICABLE, CALL_TIME_NOT_APPLICABLE)


def test_disclosure_copy_round_trips():
    disclosure = CallTimeDisclosure(rule_id="copy", bounds=())
    for value in ([1, 2], {"a": 1}):
        wrapped = attach_call_time_disclosure(value, disclosure)
        for duplicate in (wrapped.copy(), copy.copy(wrapped), copy.deepcopy(wrapped),
                          pickle.loads(pickle.dumps(wrapped))):
            assert duplicate == wrapped
            assert get_call_time_disclosure(duplicate) == disclosure


def test_advisor_day_disclosure():
    with tempfile.TemporaryDirectory(prefix="advisor-disclosure-") as directory:
        path = Path(directory) / DISCLOSURE_DATABASE
        seed_boundary_partition_ledger(path)
        materialized = ledger_read.read_advisor_evidence(as_of=BOUNDARY_DAY, path=path)
        stream = ledger_read.stream_advisor_evidence(as_of=BOUNDARY_DAY, path=path)
        assert tuple(stream) == materialized
        for result in (materialized, stream):
            disclosure = get_call_time_disclosure(result)
            entry, = disclosure.bounds
            assert (entry.parameter, entry.operator, entry.bound_text, entry.day,
                    entry.day_resolution_rows, entry.included, entry.granularity) == (
                        "as_of", "<=", BOUNDARY_DAY, BOUNDARY_DAY, 1, True, CALL_TIME_DAY_GRANULARITY)
            assert disclosure.to_dict()["bounds"][0]["granularity"] == CALL_TIME_DAY_GRANULARITY


def check_disclosure_sql_agreement(connection):
    spellings = (BOUNDARY_DAY, BOUNDARY_START, BOUNDARY_START.replace("+00:00", "Z"),
                 BOUNDARY_START.replace("T", "t"), BOUNDARY_START.replace("T", " "),
                 BOUNDARY_START.removesuffix("+00:00"), BOUNDARY_LATER)
    for operator, expected in DISCLOSURE_OPERATOR_RESULTS.items():
        for index, text in enumerate(spellings):
            expected_inclusion = expected[0 if index == 0 else 2 if index == len(spellings) - 1 else 1]
            bound = ledger_read.normalize_ledger_time_bound(text, "boundary", operator)
            predicate, parameters = ledger_time_boundary_predicate("ts", bound)
            found = connection.execute("SELECT count(*) FROM calls WHERE ts = ? AND " + predicate,
                                       (BOUNDARY_DAY, *parameters)).fetchone()[0]
            assert bool(found) == expected_inclusion, (operator, text)
            assert call_time_bound_includes_day(operator, text) is expected_inclusion, (operator, text)


def check_disclosure_no_day_probe(connection):
    statements = []
    connection.set_trace_callback(statements.append)
    try:
        disclosure = build_call_time_disclosure(connection, (("since", ">=", DISCLOSURE_NO_DAY_BOUND),))
    finally:
        connection.set_trace_callback(None)
    entry, = disclosure.bounds
    assert (entry.day, entry.day_resolution_rows, entry.included) == (CALL_TIME_NO_DAY, CALL_TIME_NOT_APPLICABLE, CALL_TIME_NOT_APPLICABLE)
    assert statements == []
    numeric_disclosure = build_call_time_disclosure(connection, (("since", ">=", 0.5),))
    numeric_entry, = numeric_disclosure.bounds
    assert numeric_entry.granularity == CALL_TIME_INSTANT_GRANULARITY
    assert numeric_disclosure.to_dict()["bounds"][0]["granularity"] == CALL_TIME_INSTANT_GRANULARITY
    assert (numeric_entry.bound_text, numeric_entry.day, numeric_entry.day_resolution_rows,
            numeric_entry.included) == ("0.5", CALL_TIME_NO_DAY, CALL_TIME_NOT_APPLICABLE, CALL_TIME_NOT_APPLICABLE)


def check_disclosure_scalar_type_contract():
    disclosure = CallTimeDisclosure(rule_id="test", bounds=())
    assert disclosure.no_bounds is True
    assert json.loads(json.dumps(disclosure.to_dict())) == disclosure.to_dict()
    for value in ((1, 2), [1, 2], {"a": 1}, 3, 1.5):
        wrapped = attach_call_time_disclosure(value, disclosure)
        assert isinstance(wrapped, type(value))
        assert wrapped == value
        assert json.dumps(wrapped) == json.dumps(value)
        if isinstance(value, (tuple, int, float)):
            assert hash(wrapped) == hash(value)
        assert get_call_time_disclosure(wrapped) == disclosure
        try:
            get_call_time_disclosure(value)
        except LookupError:
            pass
        else:
            raise AssertionError(("bare result accepted", value))


def disclosure_reader_invocations(path, bound):
    """Exercise the materialized public reader paths against the same ledger."""
    return {
        "read_incomplete_call_settlements": lambda: ledger_read.read_incomplete_call_settlements(bound, path=path),
        "read_intent_day_token_costs": lambda: ledger_read.read_intent_day_token_costs(DISCLOSURE_PATTERN, bound, path=path),
        "read_intent_routing_calls": lambda: ledger_read.read_intent_routing_calls(DISCLOSURE_PATTERN, bound, path=path),
        "read_intent_day_model_billed_split": lambda: ledger_read.read_intent_day_model_billed_split(DISCLOSURE_PATTERN, bound, path=path),
        "read_filtered_ledger_count": lambda: ledger_read.read_filtered_ledger_count(table="calls", since=bound, path=path),
        "read_recent_calls": lambda: ledger_read.read_recent_calls(since=bound, path=path),
        "read_receipt_lane_activity": lambda: ledger_read.read_receipt_lane_activity(bound, path=path),
        "read_receipt_truncation_groups": lambda: ledger_read.read_receipt_truncation_groups(bound, path=path),
        "read_call_intent_cost": lambda: ledger_read.read_call_intent_cost(DISCLOSURE_INTENT, bound, path=path),
        "read_call_lane_outcomes": lambda: ledger_read.read_call_lane_outcomes("api", since=bound, path=path),
        "read_call_metered_intents": lambda: ledger_read.read_call_metered_intents(bound, path=path),
        "count_recent_call_tests": lambda: ledger_read.count_recent_call_tests(DISCLOSURE_INTENT, bound, ("realtime",), path=path),
        "read_lane_subscription_calls": lambda: ledger_read.read_lane_subscription_calls(bound, {"api"}, path=path),
        "read_lane_fallback_costs": lambda: ledger_read.read_lane_fallback_costs(bound, path=path),
        "read_prompt_lint_evidence": lambda: ledger_read.read_prompt_lint_evidence(since=bound, path=path),
        "read_routing_history_report": lambda: ledger_read.read_routing_history_report(DISCLOSURE_INTENT, since=bound),
        "read_calibration_calls": lambda: ledger_read.read_calibration_calls("internal%", as_of=bound, path=path),
        "read_calibration_actuals": lambda: ledger_read.read_calibration_actuals(intent=DISCLOSURE_INTENT, since=bound, until="", path=path),
    }


def check_disclosure_reader_values(path):
    with mock.patch.object(config, "db_path", return_value=path):
        for bound, count in ((BOUNDARY_DAY, 1), (BOUNDARY_EMPTY_DAY, 0), (None, None)):
            for name, invoke in disclosure_reader_invocations(path, bound).items():
                if bound is None and name in DISCLOSURE_REQUIRED_NULL_READERS:
                    try:
                        invoke()
                    except ledger_read.LedgerTimeBoundRequired as error:
                        assert ("since_day" if name == "read_intent_day_token_costs" else "since") in str(error)
                        continue
                    raise AssertionError((name, "required bound accepted"))
                result = invoke()
                try:
                    disclosure = get_call_time_disclosure(result)
                except LookupError as error:
                    raise AssertionError((name, bound, "missing disclosure")) from error
                assert disclosure.rule_id
                parameter = ("since_day" if name == "read_intent_day_token_costs" else
                             "as_of" if name == "read_calibration_calls" else "since")
                entries = disclosure.bounds
                if name == "read_calibration_actuals":
                    assert len(entries) == 1, name
                    assert all(entry.parameter != "until" for entry in entries), name
                if bound is None:
                    assert disclosure.no_bounds and not entries, name
                    continue
                assert not disclosure.no_bounds, name
                entry, = entries
                assert entry.parameter == parameter, name
                assert entry.operator == ("<=" if name == "read_calibration_calls" else ">="), name
                assert entry.bound_text == bound and entry.day == bound, name
                assert entry.day_resolution_rows == count and entry.included is True, name


def check_disclosure_connection_readers(path):
    with config.open_ledger_connection(path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(calls)")}
        for bound, count in ((BOUNDARY_DAY, 1), (BOUNDARY_EMPTY_DAY, 0), (None, None)):
            if bound is None:
                for parameter, invoke in (
                    ("since", lambda bound=bound: call_corpus_accessors.check_family_intent_settlements(connection, bound, DISCLOSURE_INTENT, True, lambda conn, since, intent: {"n": 0}, RuntimeError)),
                    ("cut", lambda bound=bound: call_corpus_accessors.query_intent_spend_total(connection, columns, bound, DISCLOSURE_INTENT, True, ledger_read._prefer_nano_else_legacy_column, {"cost": "cost_nano"}, ledger_read.NANO_USD_PER_USD)),
                ):
                    try:
                        invoke()
                    except ledger_read.LedgerTimeBoundRequired as error:
                        assert parameter in str(error)
                    else:
                        raise AssertionError("required bound accepted")
            results = {
                "_read_incomplete_settlement_totals": (ledger_read._read_incomplete_settlement_totals(connection, bound), "since"),
            }
            if bound is not None:
                results.update({
                "check_family_intent_settlements": (call_corpus_accessors.check_family_intent_settlements(
                    connection, bound, DISCLOSURE_INTENT, True,
                    lambda conn, since, intent: {"n": 0}, RuntimeError), "since"),
                "query_intent_spend_total": (call_corpus_accessors.query_intent_spend_total(
                    connection, columns, bound, DISCLOSURE_INTENT, True,
                    ledger_read._prefer_nano_else_legacy_column, {"cost": "cost_nano"},
                    ledger_read.NANO_USD_PER_USD), "cut"),
                })
            for name, (result, parameter) in results.items():
                disclosure = get_call_time_disclosure(result)
                if bound is None:
                    if name == "_read_incomplete_settlement_totals":
                        assert disclosure.no_bounds and not disclosure.bounds, name
                    else:
                        entry, = disclosure.bounds
                        assert_disclosure_null_entry(entry, parameter, ">=")
                else:
                    entry, = disclosure.bounds
                    assert (entry.parameter, entry.operator, entry.bound_text, entry.day,
                            entry.day_resolution_rows, entry.included) == (parameter, ">=", bound, bound, count, True), name


def check_disclosure_upper_bounds(path):
    with mock.patch.object(config, "db_path", return_value=path):
        for bound, count in ((BOUNDARY_DAY, 1), (BOUNDARY_EMPTY_DAY, 0), (None, None)):
            invocations = {
                "read_filtered_ledger_count": lambda bound=bound: ledger_read.read_filtered_ledger_count(table="calls", until=bound, path=path),
                "read_recent_calls": lambda bound=bound: ledger_read.read_recent_calls(until=bound, path=path),
                "read_routing_history_report": lambda bound=bound: ledger_read.read_routing_history_report(DISCLOSURE_INTENT, as_of=bound),
                "read_calibration_calls": lambda bound=bound: ledger_read.read_calibration_calls("internal%", as_of=bound, path=path),
                "read_calibration_actuals": lambda bound=bound: ledger_read.read_calibration_actuals(intent=DISCLOSURE_INTENT, since="", until=bound, path=path),
            }
            for name, invoke in invocations.items():
                if bound is None and name == "read_calibration_actuals":
                    try:
                        invoke()
                    except ledger_read.LedgerTimeBoundRequired as error:
                        assert "until" in str(error)
                        continue
                    raise AssertionError((name, "required bound accepted"))
                disclosure = get_call_time_disclosure(invoke())
                entries = disclosure.bounds
                if name == "read_calibration_actuals":
                    assert len(entries) == 2
                    assert_disclosure_null_entry(entries[0], "since", ">=", "")
                    entries = entries[1:]
                if bound is None:
                    if name == "read_calibration_actuals":
                        entry, = entries
                        assert_disclosure_null_entry(entry, "until", "<=")
                    else:
                        assert disclosure.no_bounds and not entries, name
                else:
                    entry, = entries
                    parameter = "as_of" if name in ("read_routing_history_report", "read_calibration_calls") else "until"
                    assert (entry.parameter, entry.operator, entry.bound_text, entry.day,
                            entry.day_resolution_rows, entry.included) == (parameter, "<=", bound, bound, count, True), name


def check_disclosure_computed_cutoff(path):
    class DisclosureClock(datetime.datetime):
        current = BOUNDARY_START

        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(cls.current)

    with mock.patch.object(ledger_read.datetime, "datetime", DisclosureClock):
        for text, count in ((BOUNDARY_START, 1), (BOUNDARY_EMPTY_DAY + "T00:00:00+00:00", 0)):
            DisclosureClock.current = text
            result = ledger_read.read_cost_integrity_buckets(0, path=path)
            entry, = get_call_time_disclosure(result).bounds
            assert (entry.parameter, entry.operator, entry.bound_text, entry.day,
                    entry.day_resolution_rows, entry.included) == ("since_days", ">=", text, text[:len(BOUNDARY_DAY)], count, True)


def check_disclosure_rate_row(path):
    for text, count in ((BOUNDARY_DAY, 1), (BOUNDARY_EMPTY_DAY, 0), (None, None)):
        if text is None:
            try:
                ledger_read.read_realized_call_rates(DISCLOSURE_INTENT, text, path=path)
            except ledger_read.LedgerTimeBoundRequired as error:
                assert "adopted_ts" in str(error)
                continue
            raise AssertionError("required bound accepted")
        result = ledger_read.read_realized_call_rates(DISCLOSURE_INTENT, text, path=path)
        bare = ledger_read.LedgerReadRow(result.columns, result.values)
        assert isinstance(result, ledger_read.LedgerReadRow) and result == bare and hash(result) == hash(bare)
        disclosure = get_call_time_disclosure(result)
        if text is None:
            assert len(disclosure.bounds) == 2
            assert_disclosure_null_entry(disclosure.bounds[0], "adopted_ts", "<")
            assert_disclosure_null_entry(disclosure.bounds[1], "adopted_ts", ">=")
        else:
            assert [(entry.parameter, entry.operator, entry.bound_text, entry.day,
                     entry.day_resolution_rows, entry.included) for entry in disclosure.bounds] == [
                ("adopted_ts", "<", text, text, count, False),
                ("adopted_ts", ">=", text, text, count, True)]


def check_disclosure_clause_builder_exception():
    # This helper builds SQL and never owns a connection or performs a read.
    clause = ledger_read._route_realized_where_clause(DISCLOSURE_INTENT, BOUNDARY_DAY)
    try:
        get_call_time_disclosure(clause)
    except LookupError:
        return
    raise AssertionError("connection-free SQL builder unexpectedly reports a read disclosure")


def check_disclosure_empty_valued_subscription():
    with mock.patch.object(ledger_read, "_read_call_rows_with_disclosure", side_effect=AssertionError("unexpected ledger read")):
        result = ledger_read.read_lane_subscription_calls(BOUNDARY_DAY, ())
    assert result == ()
    disclosure = get_call_time_disclosure(result)
    assert disclosure.no_bounds and not disclosure.bounds


def check_disclosure_stream_readers(path):
    cases = (
        (ledger_read.read_lane_subscription_calls, ledger_read.stream_lane_subscription_calls,
         (BOUNDARY_DAY, {DISCLOSURE_STREAM_EXECUTOR}), {}),
        (ledger_read.read_prompt_lint_evidence, ledger_read.stream_prompt_lint_evidence,
         (), {"since": BOUNDARY_DAY}),
        (ledger_read.read_calibration_calls, ledger_read.stream_calibration_calls,
         (DISCLOSURE_STREAM_META_PATTERN,), {"as_of": BOUNDARY_DAY}),
        (ledger_read.read_calibration_actuals, ledger_read.stream_calibration_actuals,
         (), {"intent": DISCLOSURE_INTENT, "since": BOUNDARY_DAY, "until": BOUNDARY_LATER}),
    )
    with config.open_ledger_connection(path) as connection:
        connection.execute("UPDATE calls SET kind=? WHERE ts=?", (DISCLOSURE_STREAM_SUBSCRIPTION_KIND, BOUNDARY_DAY))
        connection.commit()
    for materialized, streaming, args, kwargs in cases:
        expected = materialized(*args, path=path, **kwargs)
        stream = streaming(*args, path=path, **kwargs)
        try:
            get_call_time_disclosure(stream)
        except CallTimeStreamNotStarted:
            pass
        else:
            raise AssertionError((streaming.__name__, "stream started prematurely"))
        first = next(stream)
        assert get_call_time_disclosure(stream) == get_call_time_disclosure(expected)
        assert (first, *stream) == expected
        assert get_call_time_disclosure(stream) == get_call_time_disclosure(expected)
        stream.close()
    empty = ledger_read.stream_lane_subscription_calls(BOUNDARY_DAY, (), path=path)
    assert tuple(empty) == () and get_call_time_disclosure(empty).no_bounds
    empty.close()


def check_call_time_disclosure_contract():
    test_advisor_day_disclosure()
    test_disclosure_copy_round_trips()
    check_disclosure_scalar_type_contract()
    check_disclosure_clause_builder_exception()
    check_disclosure_empty_valued_subscription()
    with tempfile.TemporaryDirectory(prefix="call-disclosure-") as directory:
        path = Path(directory) / DISCLOSURE_DATABASE
        seed_boundary_partition_ledger(path)
        with config.open_ledger_connection(path) as connection:
            before = tuple(connection.execute("SELECT * FROM calls ORDER BY id"))
            check_disclosure_sql_agreement(connection)
            check_disclosure_no_day_probe(connection)
        check_disclosure_reader_values(path)
        check_disclosure_connection_readers(path)
        check_disclosure_upper_bounds(path)
        check_disclosure_computed_cutoff(path)
        check_disclosure_rate_row(path)
        with config.open_ledger_connection(path) as connection:
            assert tuple(connection.execute("SELECT * FROM calls ORDER BY id")) == before
        check_disclosure_stream_readers(path)


def test_route_missing_table_discloses_requested_bounds(tmp_path):
    from spendguard.analyze.measurement import route_realized

    with mock.patch.object(route_realized, "get_db_path", return_value=tmp_path / DISCLOSURE_DATABASE):
        report = route_realized.route_realized_report(DISCLOSURE_INTENT, since=BOUNDARY_DAY, as_of=BOUNDARY_LATER)
    disclosure = get_call_time_disclosure(report)
    assert [(bound.parameter, bound.operator, bound.bound_text, bound.day_resolution_rows)
            for bound in disclosure.bounds] == [
        ("since", ">=", BOUNDARY_DAY, CALL_TIME_NOT_APPLICABLE),
        ("as_of", "<=", BOUNDARY_LATER, CALL_TIME_NOT_APPLICABLE),
    ]


def test_routing_summary_preserves_report_disclosure():
    from spendguard.analyze.measurement import route_realized

    disclosure = CallTimeDisclosure(rule_id="test", bounds=())
    report = attach_call_time_disclosure({"window": {}, "by_executor_lane": [], "shares": {}}, disclosure)
    with mock.patch.object(route_realized, "route_realized_report", return_value=report):
        summary = route_realized.routing_summary(DISCLOSURE_INTENT)
    assert get_call_time_disclosure(summary) == disclosure


def test_intent_spend_preserves_query_disclosure(tmp_path):
    from types import SimpleNamespace
    from spendguard.store.call_corpus import calls
    from spendguard.manage.admission import admission_accessors

    path = tmp_path / DISCLOSURE_DATABASE
    seed_boundary_partition_ledger(path)
    disclosure = CallTimeDisclosure(rule_id="test", bounds=())
    total = attach_call_time_disclosure(1.5, disclosure)
    with config.open_ledger_connection(path) as connection:
        with (mock.patch.object(admission_accessors, "resolve__ledger", return_value=SimpleNamespace(_conn=connection)),
              mock.patch.object(call_corpus_accessors, "check_family_intent_settlements"),
              mock.patch.object(call_corpus_accessors, "query_intent_spend_total", return_value=total)):
            result = calls.intent_spend.__wrapped__(DISCLOSURE_INTENT)
    assert result == total
    assert get_call_time_disclosure(result) == disclosure


if __name__ == "__main__":
    check_call_time_disclosure_contract()
    test_routing_summary_preserves_report_disclosure()
    with tempfile.TemporaryDirectory(prefix="call-disclosure-wrappers-") as directory:
        test_route_missing_table_discloses_requested_bounds(Path(directory))
    with tempfile.TemporaryDirectory(prefix="call-disclosure-intent-") as directory:
        test_intent_spend_preserves_query_disclosure(Path(directory))
    print("call time disclosure contract passed")
