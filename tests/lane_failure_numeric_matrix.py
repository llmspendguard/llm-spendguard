"""Observe the configured retry and back-off settings through the lane harness."""
from itertools import product
from unittest.mock import patch

from spendguard.manage.token_operations import lane_recovery


NUMERIC_MATRIX_ZERO = 0
NUMERIC_MATRIX_ONE = 1
NUMERIC_MATRIX_FAILURES = (
    ("generic", {"failure": "generic"}),
    ("rejected", {"failure": "rejected"}),
    ("marked_unserved", {"marked": True}),
)


def observe_lane_failure_numeric_matrix(observer, defaults):
    """Return all prescribed numeric cells, recording dispatches and requested back-off."""
    original_setting = lane_recovery.recovery_setting
    retry_values = (("zero", NUMERIC_MATRIX_ZERO), ("one", NUMERIC_MATRIX_ONE),
                    ("default", defaults["attempts"]))
    backoff_values = (("zero", NUMERIC_MATRIX_ZERO), ("default", defaults["backoff_s"]))
    records = []
    for (failure, failure_inputs), (retry_name, retries), (backoff_name, backoff) in product(
            NUMERIC_MATRIX_FAILURES, retry_values, backoff_values):
        overrides = {"attempts": retries, "backoff_s": backoff}

        def numeric_setting(key, fallback, overrides=overrides):
            return overrides[key] if key in overrides else original_setting(key, fallback)

        with patch.object(lane_recovery, "recovery_setting", numeric_setting):
            observed = observer(**failure_inputs, choice="pinned", no_metered_fallback=True)
        records.append({"failure": failure, "retry": retry_name, "retry_value": retries,
                        "backoff": backoff_name, "backoff_value": backoff,
                        "dispatches": observed["dispatches"], "requested_backoff": observed["backoff"]})
    return records
