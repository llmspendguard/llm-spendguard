"""Bound-shape coverage for calibration's paired-prediction observations."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-calibrate-as-of-prediction-timestamp-")
import datetime
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from spendguard.analyze.cost_estimation import calibrate
from spendguard.store.spend_search.ledger_read import LedgerTimeBoundError


PREDICTION_BOUND_LABEL = "bound-shape-prediction-label"
PREDICTION_BOUND_MODEL = "bound-shape-prediction-model"
PREDICTION_BOUND_INSTANT = datetime.datetime(2026, 12, 10, 12, tzinfo=datetime.timezone.utc)
PREDICTION_BOUND_CANONICAL = PREDICTION_BOUND_INSTANT.isoformat(timespec="seconds")


class CalibrationPredictionBoundShapeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = Path(self.directory.name) / "predictions.sqlite"
        with sqlite3.connect(self.database) as connection:
            calibrate._initialize_cost_predictions_schema(connection)
            connection.executemany(
                "INSERT INTO cost_predictions "
                "(job_id, ts, label, model, n_req, est_in, actual_in, actual_calls, paired_ts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [("bound-shape-before", (PREDICTION_BOUND_INSTANT - datetime.timedelta(seconds=1)).isoformat(),
                  PREDICTION_BOUND_LABEL, PREDICTION_BOUND_MODEL, 1, 10, 20, 1, PREDICTION_BOUND_CANONICAL),
                 ("bound-shape-after", (PREDICTION_BOUND_INSTANT + datetime.timedelta(seconds=1)).isoformat(),
                  PREDICTION_BOUND_LABEL, PREDICTION_BOUND_MODEL, 1, 10, 30, 1, PREDICTION_BOUND_CANONICAL)],
            )
        connection_patch = patch.object(calibrate, "_con", side_effect=lambda: sqlite3.connect(self.database))
        connection_patch.start()
        self.addCleanup(connection_patch.stop)

    def test_calibrate_as_of_prediction_timestamp_numeric_and_aware_equivalence(self):
        """_in_ratio_obs normalizes numeric and aware cutoffs for cost_predictions.ts."""
        expected = calibrate._in_ratio_obs(PREDICTION_BOUND_LABEL, None, PREDICTION_BOUND_CANONICAL)
        offset = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        for value in (PREDICTION_BOUND_INSTANT.timestamp(), PREDICTION_BOUND_INSTANT.astimezone(offset),
                      PREDICTION_BOUND_INSTANT.astimezone(offset).replace(microsecond=500000)):
            with self.subTest(value=value):
                self.assertEqual(calibrate._in_ratio_obs(PREDICTION_BOUND_LABEL, None, value), expected)

    def test_calibrate_as_of_prediction_timestamp_invalid_refusal(self):
        """_in_ratio_obs refuses invalid cost_predictions.ts cutoff values."""
        for value in ("unparseable-bound-shape", datetime.datetime(2026, 12, 10, 12), True, []):
            with self.subTest(value=value):
                with self.assertRaises(LedgerTimeBoundError):
                    calibrate._in_ratio_obs(PREDICTION_BOUND_LABEL, None, value)

    def test_calibrate_as_of_prediction_timestamp_canonical_selection(self):
        self.assertEqual(calibrate._in_ratio_obs(PREDICTION_BOUND_LABEL, None, PREDICTION_BOUND_CANONICAL),
                         [("exact", [2.0]), ("label", [2.0]), ("global", [2.0])])

    def test_calibrate_as_of_prediction_timestamp_fractional_includes_boundary_second(self):
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                "INSERT INTO cost_predictions (job_id, ts, label, model, n_req, est_in, actual_in, actual_calls, paired_ts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("boundary-second", PREDICTION_BOUND_CANONICAL, PREDICTION_BOUND_LABEL,
                 PREDICTION_BOUND_MODEL, 1, 10, 40, 1, PREDICTION_BOUND_CANONICAL))
        self.assertEqual(calibrate._in_ratio_obs(PREDICTION_BOUND_LABEL, None,
                         PREDICTION_BOUND_INSTANT.replace(microsecond=500000)),
                         [("exact", [2.0, 4.0]), ("label", [2.0, 4.0]), ("global", [2.0, 4.0])])


if __name__ == "__main__":
    unittest.main()
