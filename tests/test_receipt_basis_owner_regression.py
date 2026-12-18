"""Receipt allocation distinguishes unavailable, stale, and retired basis sources."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-basis-owner-regression-")

import pathlib
from unittest.mock import patch

import spendguard
from spendguard.analyze.spend_reporting import receipt_tally, receipt_render
from spendguard.store.spend_search.ledger_read_contracts import LedgerReadTimeout
from spendguard.store.spend_search import ledger_read_accessors

assert pathlib.Path(spendguard.__file__).resolve().is_relative_to(pathlib.Path(__file__).resolve().parents[1] / 'src'), spendguard.__file__
print('spendguard import:', spendguard.__file__)

BASIS_REPO = 'basis-repo'
BASIS_COST = 10.0
BASIS_BUDGET = 5
BASIS_OLD_DAY = '2000-01-01'
BASIS_WINDOWS = ('today', 'week', 'month')


def assert_basis_refusal_contains(expected):
    try:
        receipt_tally.tally(project=BASIS_REPO)
    except receipt_tally.ReceiptPlanAllocationRefused as error:
        assert expected in str(error), str(error)
    else:
        raise AssertionError('allocation was not refused')


with patch.object(receipt_tally, '_plan_usd', return_value=(BASIS_COST, False)), \
     patch.object(receipt_tally, '_remote_tally', return_value=None), \
     patch.object(receipt_tally, '_external_tally', return_value=None):
    with patch.object(receipt_tally.config, 'db_path', return_value=__file__), \
         patch.object(ledger_read_accessors, 'resolve__ledger_read_connection',
                      side_effect=LedgerReadTimeout(BASIS_BUDGET)):
        assert_basis_refusal_contains(f'ledger read timed out after {BASIS_BUDGET}s')
    basis_old = {'asof': BASIS_OLD_DAY, 'by_day': {BASIS_OLD_DAY: BASIS_COST}, 'cells': {}}
    with patch.object(receipt_tally, '_receipt_est_records', return_value={'claude-code': basis_old}):
        assert_basis_refusal_contains('claude-code')
    basis_today = receipt_tally._windows()[0]
    basis_fresh = {'asof': basis_today, 'by_day': {basis_today: BASIS_COST}, 'cells': {
        BASIS_REPO: {'project': BASIS_REPO, 'by_day': {basis_today: BASIS_COST}}}}
    with patch.object(receipt_tally, '_receipt_est_records', return_value={'claude-code': basis_fresh, 'gemini': basis_old}):
        basis_result = receipt_tally.tally(project=BASIS_REPO)
        assert 'gemini: no writer, last stamped ' + BASIS_OLD_DAY in receipt_render.render_line(basis_result)
print('PASS: receipt basis failure distinctions')
