"""Closing receipt gaps remain visible in each affected output."""
import contextlib
import io
from unittest.mock import patch

from spendguard.analyze.spend_reporting import receipt_cli, receipt_emit, receipt_render, receipt_tally
from spendguard.analyze.spend_reporting.receipt_section_output import ReceiptSectionUnavailable


def test_api_exclusion_on_total_and_line():
    with patch('spendguard.manage.admission.admission_accessors.resolve_spent_since', side_effect=OSError('ledger failed')):
        result = receipt_tally.tally()
    assert 'API (unavailable)' in result['real_month_excludes']
    with patch('spendguard.reliability.launchd_receipt_health', return_value='health'):
        assert 'API (unavailable' in receipt_render.render_line(result)
    from spendguard.analyze.spend_reporting.receipt_unavailable_components import _receipt_axis_exclusions
    assert 'API (unavailable)' in _receipt_axis_exclusions(result, result['external'])


def test_intent_refresh_failure_is_reported():
    output = io.StringIO()
    with patch.object(receipt_cli, '_receipt_lane_refresh', return_value=ReceiptSectionUnavailable(OSError('refresh failed'))), \
         patch.object(receipt_cli, '_by_intent_report', return_value=0), contextlib.redirect_stdout(output):
        assert receipt_cli.cli(['--by-intent']) == 0
    assert 'Lane value refresh unavailable:' in output.getvalue()


def test_flow_read_failures_emit_notice():
    with patch.object(receipt_emit, 'level', return_value='flow'), \
         patch('spendguard.lane_value.refresh_lane_value_if_stale'), \
         patch('spendguard.store.call_corpus.call_corpus_accessors.resolve_calls_flow_agg', side_effect=OSError('flow failed')), \
         patch('spendguard.manage.admission.admission_accessors.resolve_spent_all_time', side_effect=OSError('spend failed')), \
         patch.object(receipt_emit, '_out') as output:
        receipt_emit.emit_flow('intent', [], None)
    assert 'unavailable' in ' '.join(str(call) for call in output.call_args_list)


if __name__ == '__main__':
    test_api_exclusion_on_total_and_line()
    test_intent_refresh_failure_is_reported()
    test_flow_read_failures_emit_notice()
    print('PASS: receipt closing read failures')
