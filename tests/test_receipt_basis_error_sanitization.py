"""Plan-basis ledger failures cannot inject multiline or unbounded receipt output."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-basis-error-sanitization-")

from spendguard.generate.spend_capture.plan_usage_basis import receipt_plan_values_with_gaps
from spendguard.store.spend_search.ledger_read_contracts import LedgerReadError
from spendguard.egress import RECEIPT_ERROR_DISPLAY_LENGTH


def test_receipt_basis_error_is_safe():
    gaps = []
    def failed_read():
        raise LedgerReadError('first\n' + 'x' * (RECEIPT_ERROR_DISPLAY_LENGTH * 2))
    assert receipt_plan_values_with_gaps(None, gaps, failed_read, RuntimeError) == (None, None)
    assert len(gaps) == 1
    assert '\n' not in gaps[0]
    assert len(gaps[0]) <= len('ledger read unavailable: ') + RECEIPT_ERROR_DISPLAY_LENGTH



def test_scoped_receipt_basis_error_is_safe():
    def failed_read(**_kwargs):
        raise LedgerReadError('first\n' + 'x' * (RECEIPT_ERROR_DISPLAY_LENGTH * 2))
    try:
        receipt_plan_values_with_gaps('scope', [], failed_read, RuntimeError)
    except RuntimeError as error:
        assert '\n' not in str(error)
        assert len(str(error)) <= len('ledger read unavailable: ') + RECEIPT_ERROR_DISPLAY_LENGTH
    else:
        raise AssertionError('allocation should be refused')


if __name__ == '__main__':
    test_scoped_receipt_basis_error_is_safe()
    test_receipt_basis_error_is_safe()
    print('PASS: receipt basis error sanitization')
