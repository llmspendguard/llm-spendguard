"""Closing receipt gaps remain visible in each affected output."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-closing-read-failures-")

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


def test_intent_json_refresh_failure_uses_explicit_output():
    import json
    import sys
    output = io.StringIO()
    original = sys.stdout
    def render_report(_args, output=None):
        assert sys.stdout is original
        output.write(json.dumps({'calls': 0}))
        return 0
    with patch.object(receipt_cli, '_receipt_lane_refresh', return_value=ReceiptSectionUnavailable(OSError('refresh failed'))), \
         patch.object(receipt_cli, '_by_intent_report_to_stream', side_effect=render_report), \
         patch('builtins.print') as printed:
        assert receipt_cli.cli(['--by-intent', '--json']) == 0
    result = json.loads(printed.call_args.args[0])
    assert result['incomplete'] and result['calls'] == 0


def test_flow_read_failures_emit_notice():
    with patch.object(receipt_emit, 'level', return_value='flow'), \
         patch('spendguard.lane_value.refresh_lane_value_if_stale'), \
         patch('spendguard.store.call_corpus.call_corpus_accessors.resolve_calls_flow_agg', side_effect=OSError('flow failed')), \
         patch('spendguard.manage.admission.admission_accessors.resolve_spent_all_time', side_effect=OSError('spend failed')), \
         patch.object(receipt_emit, '_out') as output:
        receipt_emit.emit_flow('intent', [], None)
    assert 'unavailable' in ' '.join(str(call) for call in output.call_args_list)


def test_flow_project_resolution_failure_never_uses_global_tally():
    with patch.object(receipt_emit, 'level', return_value='flow'), \
         patch('spendguard.lane_value.refresh_lane_value_if_stale'), \
         patch('spendguard.store.call_corpus.call_corpus_accessors.resolve_calls_flow_agg', return_value={'n': 1}), \
         patch('spendguard.manage.admission.admission_accessors.resolve_spent_all_time', return_value=0), \
         patch('spendguard.manage.admission.admission_accessors.resolve__project', side_effect=OSError('scope failed')), \
         patch.object(receipt_emit, 'tally') as tally, patch.object(receipt_emit, '_out') as output:
        receipt_emit.emit_flow('intent', [], None)
    tally.assert_not_called()
    assert 'project scope unavailable' in ' '.join(str(call) for call in output.call_args_list).lower()


def test_statusline_refresh_failure_is_visible():
    with patch.object(receipt_emit, '_statusline_cache_path') as cache, \
         patch('spendguard.lane_value.refresh_lane_value_if_stale', side_effect=OSError('refresh failed')), \
         patch.object(receipt_emit, 'tally', return_value={}), \
         patch.object(receipt_emit, 'render_line', return_value='tally'), \
         patch.object(receipt_emit, '_write_statusline_cache'):
        cache.return_value.stat.side_effect = FileNotFoundError()
        line = receipt_emit._cached_tally_line()
    assert 'refresh unavailable' in line.lower()
    assert 'receipt incomplete' in line.lower()


def test_routed_cache_nested_missing_file_is_unavailable():
    import errno
    import tempfile
    from pathlib import Path
    missing = FileNotFoundError(errno.ENOENT, 'missing dependency', str(Path(tempfile.gettempdir()) / 'dependency'))
    with patch.object(receipt_tally, '_windows', side_effect=missing), \
         patch.object(receipt_tally.pathlib.Path, 'read_text', return_value='{}'):
        result = receipt_tally._routed_lane_value()
    assert isinstance(result, ReceiptSectionUnavailable)


if __name__ == '__main__':
    test_api_exclusion_on_total_and_line()
    test_intent_refresh_failure_is_reported()
    test_intent_json_refresh_failure_uses_explicit_output()
    test_flow_read_failures_emit_notice()
    test_statusline_refresh_failure_is_visible()
    test_flow_project_resolution_failure_never_uses_global_tally()
    test_routed_cache_nested_missing_file_is_unavailable()
    print('PASS: receipt closing read failures')
