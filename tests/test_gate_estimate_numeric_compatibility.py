"""Estimate storage accepts float-compatible amounts and preserves unknown costs."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-gate-estimate-numeric-compatibility-")
from decimal import Decimal
from fractions import Fraction

from spendguard.manage.admission import bulkgate

TEST_MODEL = "numeric-compatibility-model"
TEST_SIGNATURE = "numeric-compatibility-signature"
TEST_COUNT = 1
TEST_AMOUNTS = (Decimal("1.25"), Fraction(5, 4), None)

for amount in TEST_AMOUNTS:
    bulkgate.record_estimate(TEST_SIGNATURE, TEST_MODEL, amount, TEST_COUNT)
    stored = bulkgate._gate_db().execute(
        "SELECT est_usd, est_usd_nano FROM gate_ledger WHERE sig=?", (TEST_SIGNATURE,)
    ).fetchone()
    assert stored[0] == (None if amount is None else float(amount)), stored
    assert (stored[1] is None) == (amount is None), stored

print("gate estimate numeric compatibility: PASS")
