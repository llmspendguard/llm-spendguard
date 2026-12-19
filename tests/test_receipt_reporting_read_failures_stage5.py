"""A failed learned-tip read must remain distinguishable from an empty read."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-reporting-read-failures-stage5-")

from unittest.mock import patch
import importlib.util
from pathlib import Path
import contextlib
import io

from spendguard.analyze.spend_reporting import receipt_render, receipt_section_output, receipt_tally


def test_failed_learned_tip_is_visible_and_empty_is_unchanged():
    from spendguard import learn

    failures = []
    token = receipt_section_output._RECEIPT_SECTION_FAILURES.set(failures)
    try:
        with patch.object(learn, 'quick_tip', side_effect=ValueError('tip read failed'), create=True):
            result = receipt_render.render_flow({}, 'verbose', {})
    finally:
        receipt_section_output._RECEIPT_SECTION_FAILURES.reset(token)
    assert 'unavailable: ValueError: tip read failed' in result
    assert len(failures) == 1 and failures[0].reason == 'ValueError: tip read failed'
    refusal = receipt_tally.ReceiptPlanAllocationRefused('cannot allocate')
    with patch.object(learn, 'quick_tip', side_effect=refusal, create=True):
        try:
            receipt_render.render_flow({}, 'verbose', {})
        except receipt_tally.ReceiptPlanAllocationRefused as error:
            assert error is refusal
        else:
            raise AssertionError('allocation refusal was swallowed')
    with patch.object(learn, 'quick_tip', return_value=None, create=True):
        empty = receipt_render.render_flow({}, 'verbose', {})
    fixture = Path(__file__).parent / 'fixtures' / 'receipt_render_e7bfc413.py'
    spec = importlib.util.spec_from_file_location(
        'spendguard.analyze.spend_reporting.receipt_render_reference', fixture)
    reference = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reference)
    with patch.object(reference, '_learned_tip', return_value=None):
        expected = reference.render_flow({}, 'verbose', {})
    assert empty == expected


def test_receipt_scope_lookup_failure_is_visible():
    from spendguard.analyze.spend_reporting import receipt_cli, refresh_receipt_render_snapshot
    from spendguard.store.money_ledger.ledger import SpendLedger
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup

    SpendLedger()
    complete_receipt_fixture_rollup()

    for target in ('spendguard.egress.saas_accessors.resolve_saas_connection',
                   'spendguard.manage.admission.admission_accessors.resolve__project'):
        output = io.StringIO()
        with patch('spendguard.lane_value.refresh_lane_value_if_stale'), \
             patch('spendguard.egress.saas_accessors.resolve_saas_connection', return_value={}), \
             patch('spendguard.manage.admission.admission_accessors.resolve__project', return_value=None), \
             patch(target, side_effect=ValueError('scope read failed')), \
             patch.object(receipt_cli, 'render_tree', return_value='known tree'), \
             patch('spendguard.store.spend_search.print_lane_failure_visibility'), \
             patch.object(receipt_cli, '_receipt_residency_lines', return_value=[]), \
             contextlib.redirect_stdout(output):
            refresh_receipt_render_snapshot()
            receipt_cli.cli([])
        assert 'unavailable: ValueError: scope read failed' in output.getvalue()
        assert 'Receipt incomplete' in output.getvalue()
        assert 'TOTAL' not in output.getvalue(), output.getvalue()

    secret = str(Path.home()) + '\nsecond line'
    output = io.StringIO()
    with patch('spendguard.manage.admission.admission_accessors.resolve__project', side_effect=ValueError(secret)), \
         contextlib.redirect_stdout(output):
        receipt_cli.cli([])
    assert secret not in output.getvalue() and str(Path.home()) not in output.getvalue()
    assert 'Receipt incomplete' in output.getvalue()


def test_receipt_installer_refuses_unreadable_existing_settings():
    from spendguard.analyze.spend_reporting import receipt_cli

    error_output = io.StringIO()
    with patch.object(receipt_cli, '_spendguard_bin', return_value='spendguard'), \
         patch.object(Path, 'exists', return_value=True), \
         patch.object(Path, 'read_text', side_effect=OSError('settings unreadable')), \
         patch.object(Path, 'write_text'), patch.object(Path, 'mkdir'), \
         patch('shutil.copy') as copy_settings, contextlib.redirect_stderr(error_output):
        assert receipt_cli._install_claude_code() != 0
    assert 'unavailable: OSError: settings unreadable' in error_output.getvalue()
    copy_settings.assert_not_called()


if __name__ == '__main__':
    test_failed_learned_tip_is_visible_and_empty_is_unchanged()
    test_receipt_scope_lookup_failure_is_visible()
    test_receipt_installer_refuses_unreadable_existing_settings()
    print('receipt learned-tip unavailable: passed')
