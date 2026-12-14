"""Aggregates must consume a full ledger even when detail reads refuse it."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-streamed-advisor-measurement-aggregates-")
from unittest.mock import patch

from spendguard import calls, config
from spendguard.analyze.cost_estimation import calibrate
from spendguard.analyze.learning import advise
from spendguard.analyze.measurement import measurement, prompts
from spendguard.analyze.treasury import lane_value
from spendguard.store.reference_data import reference_data_accessors
from spendguard.store.spend_search import ledger_read, ledger_read_accessors
from spendguard.store.spend_search.ledger_read_contracts import LedgerReadTooLarge

INTENT = "streamed-aggregate-fixture"
CHAIN = "aggregate-chain"
LANE = "aggregate-lane"
PROVIDER = "fixture-provider"
MODEL = "fixture-model"
MEMBER = "fixture-member"

calls.insert(PROVIDER, MODEL, "batch", 1, in_tok=1, out_tok=2,
             intent=INTENT, quality="good", who="bakeoff", chain=CHAIN)
small_advice = advise.evidence(intent=INTENT)
small_measurement = measurement.reconstruct_reading(INTENT)
small_lint = prompts.lint(intent=INTENT)
small_calibration = calibrate._calls_rows(INTENT, None, None)
with patch.object(advise, "resolve_stream_advisor_evidence", advise.read_advisor_evidence):
    assert advise.evidence(intent=INTENT) == small_advice
with patch.object(ledger_read_accessors, "resolve_stream_bakeoff_measurements",
                  ledger_read_accessors.resolve_read_bakeoff_measurements):
    assert measurement.reconstruct_reading(INTENT) == small_measurement

with patch.object(ledger_read_accessors, "resolve_stream_prompt_lint_evidence",
                  ledger_read_accessors.resolve_read_prompt_lint_evidence):
    assert prompts.lint(intent=INTENT) == small_lint
with patch.object(ledger_read_accessors, "resolve_stream_calibration_calls",
                  ledger_read_accessors.resolve_read_calibration_calls):
    assert calibrate._calls_rows(INTENT, None, None) == small_calibration

con = config.open_ledger_connection(config.db_path(), tune=False)
columns = [row[1] for row in con.execute("PRAGMA table_info(calls)") if row[1] != "id"]
column_sql = ",".join(columns)
con.executemany(
    f"INSERT INTO calls (id,{column_sql}) SELECT ?,{column_sql} FROM calls WHERE intent=? LIMIT 1",
    ((f"aggregate-fixture-{i}", INTENT) for i in range(ledger_read.DEFAULT_LEDGER_READ_ROW_CAP)),
)
con.execute("UPDATE calls SET finish=? WHERE intent=?", ("length", INTENT))
con.commit()
count = con.execute("SELECT COUNT(*) FROM calls WHERE intent=?", (INTENT,)).fetchone()[0]
con.close()
assert count > ledger_read.DEFAULT_LEDGER_READ_ROW_CAP
assert advise.evidence(intent=INTENT)[f"{PROVIDER}:{MODEL}"]["jobs"] == count
assert measurement.reconstruct_reading(INTENT)["n_labeled"] == count
assert len(calibrate._calls_rows(INTENT, None, None)) == count
assert any(finding["kind"] == "truncation" and f"{count}/{count}" in finding["detail"]
           for finding in prompts.lint(intent=INTENT))
with patch.object(calibrate.pricing, "price", side_effect=ValueError("fixture unpriced")):
    assert calibrate.backtest()["overall"]["skipped_unpriced_rows"] == count
    with patch.object(ledger_read_accessors, "resolve_stream_calibration_calls",
                      ledger_read_accessors.resolve_read_calibration_calls):
        try:
            calibrate.backtest()
        except LedgerReadTooLarge:
            pass
        else:
            raise AssertionError("old capped backtest did not fail")
with patch.object(calibrate, "_fill_obs", return_value=[]), \
     patch.object(calibrate, "_in_ratio_obs", return_value=[]), \
     patch.object(calibrate, "_residual_obs", return_value=[]):
    assert any(cell["n"] == count for cell in calibrate.cell_stats())
    with patch.object(ledger_read_accessors, "resolve_stream_calibration_calls",
                      ledger_read_accessors.resolve_read_calibration_calls):
        try:
            calibrate.cell_stats()
        except LedgerReadTooLarge:
            pass
        else:
            raise AssertionError("old capped cell_stats did not fail")

for owner, name, old, invoke in (
    (ledger_read_accessors, "resolve_stream_prompt_lint_evidence",
     ledger_read_accessors.resolve_read_prompt_lint_evidence, lambda: prompts.lint(intent=INTENT)),
    (ledger_read_accessors, "resolve_stream_calibration_calls",
     ledger_read_accessors.resolve_read_calibration_calls, lambda: calibrate._calls_rows(INTENT, None, None)),
    (advise, "resolve_stream_advisor_evidence", advise.read_advisor_evidence, lambda: advise.evidence(intent=INTENT)),
    (ledger_read_accessors, "resolve_stream_bakeoff_measurements",
     ledger_read_accessors.resolve_read_bakeoff_measurements, lambda: measurement.reconstruct_reading(INTENT)),
):
    with patch.object(owner, name, old):
        try:
            invoke()
        except LedgerReadTooLarge:
            pass
        else:
            raise AssertionError(f"old capped reader did not fail for {name}")
assert calibrate.record_prediction(CHAIN, INTENT, MODEL, 1)
with patch.object(ledger_read_accessors, "resolve_stream_calibration_actuals",
                  ledger_read_accessors.resolve_read_calibration_actuals):
    try:
        calibrate.pair()
    except LedgerReadTooLarge:
        pass
    else:
        raise AssertionError("old capped pair did not fail")
assert calibrate.pair()["paired"] == 1
con = config.open_ledger_connection(config.db_path(), tune=False)
assert con.execute("SELECT actual_calls FROM cost_predictions WHERE job_id=?", (CHAIN,)).fetchone()[0] == count
con.close()
assert calibrate._calibration_actual_totals(ledger_read.stream_calibration_actuals(chain=CHAIN))[0] == count
try:
    calibrate._calibration_actual_totals(ledger_read.read_calibration_actuals(chain=CHAIN))
except LedgerReadTooLarge:
    pass
else:
    raise AssertionError("old capped calibration actuals did not fail")
con = config.open_ledger_connection(config.db_path(), tune=False)
con.execute("UPDATE calls SET kind=?, executor=? WHERE intent=?", ("subscription", LANE, INTENT))
con.commit()
assert sum(1 for _ in lane_value._subscription_rows("", {LANE})) == count
with patch.object(lane_value, "ledger_valued_lanes", return_value={LANE}), \
     patch.object(reference_data_accessors, "resolve_use_name_cost", return_value=1):
    with patch.object(ledger_read_accessors, "resolve_stream_lane_subscription_calls",
                      ledger_read_accessors.resolve_read_lane_subscription_calls):
        assert lane_value.stamp_from_ledger() is None
    assert lane_value.stamp_from_ledger()[LANE] == count
    assert sum(row["calls"] for row in lane_value.day_totals(MEMBER)) == count
    with patch.object(ledger_read_accessors, "resolve_stream_lane_subscription_calls",
                      ledger_read_accessors.resolve_read_lane_subscription_calls):
        try:
            lane_value.day_totals(MEMBER)
        except LedgerReadTooLarge:
            pass
        else:
            raise AssertionError("old capped day_totals did not fail")

with patch.object(ledger_read_accessors, "resolve_stream_lane_subscription_calls",
                  ledger_read_accessors.resolve_read_lane_subscription_calls):
    try:
        list(lane_value._subscription_rows("", {LANE}))
    except LedgerReadTooLarge:
        pass
    else:
        raise AssertionError("old capped lane reader did not fail")
con.close()
print("OK streamed advisor, measurement, lint, calibration: small equivalence, independent above-cap count, old-reader mutations fail")
