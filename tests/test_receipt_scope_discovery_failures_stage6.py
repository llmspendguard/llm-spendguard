"""Receipt scope discovery reports failed reads instead of empty scopes."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-scope-discovery-failures-stage6-")

from unittest.mock import patch

from spendguard.analyze.spend_reporting import receipt_render
from spendguard.analyze.spend_reporting.receipt_section_output import ReceiptSectionUnavailable, _RECEIPT_SECTION_FAILURES


def test_receipt_cwd_scope_read_failure_is_unavailable():
    with patch('pathlib.Path.exists', return_value=True), patch('pathlib.Path.read_text', side_effect=OSError('scope read failed')):
        assert isinstance(receipt_render._project_for_cwd('project'), ReceiptSectionUnavailable)


def test_receipt_conversation_scope_read_failure_is_unavailable():
    with patch('spendguard.manage.admission.admission_accessors.resolve_projects_for_conv', side_effect=OSError('conversation read failed')):
        assert isinstance(receipt_render._conv_repos('conversation'), ReceiptSectionUnavailable)


def test_receipt_all_scope_ledger_read_failure_is_unavailable():
    with patch('spendguard.manage.admission.admission_accessors.resolve_all_projects', side_effect=OSError('projects read failed')), patch.object(receipt_render, '_receipt_est_records', return_value={}):
        assert isinstance(receipt_render._all_repos(), ReceiptSectionUnavailable)


def test_receipt_all_scope_attribution_failure_is_unavailable():
    with patch('spendguard.manage.admission.admission_accessors.resolve_all_projects', return_value=[]), patch.object(receipt_render, '_receipt_est_records', return_value={'broken': None}):
        assert isinstance(receipt_render._all_repos(), ReceiptSectionUnavailable)


def test_receipt_scope_render_reports_failure_to_collector():
    unavailable = ReceiptSectionUnavailable(OSError('scope read failed'))
    failures = []
    token = _RECEIPT_SECTION_FAILURES.set(failures)
    try:
        with patch.object(receipt_render, '_all_repos', return_value=unavailable), \
             patch.object(receipt_render, 'tally', return_value={'api': {}}), \
             patch.object(receipt_render, 'render_tally', return_value='available tally'):
            rendered = receipt_render._render_scope(scope_all=True)
    finally:
        _RECEIPT_SECTION_FAILURES.reset(token)
    assert 'available tally' in rendered
    assert 'Receipt scope unavailable:' in rendered
    assert failures == [unavailable]


def test_receipt_missing_scope_file_is_normal():
    with patch('pathlib.Path.exists', return_value=False), patch.object(receipt_render.config, 'git_root_project', return_value='project'):
        assert receipt_render._project_for_cwd('project') == 'project'


if __name__ == '__main__':
    test_receipt_cwd_scope_read_failure_is_unavailable()
    test_receipt_conversation_scope_read_failure_is_unavailable()
    test_receipt_all_scope_ledger_read_failure_is_unavailable()
    test_receipt_all_scope_attribution_failure_is_unavailable()
    test_receipt_scope_render_reports_failure_to_collector()
    test_receipt_missing_scope_file_is_normal()
    print('receipt scope failures: passed')
