"""Offline proofs that receipt sections remain visible on reader failure."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-section-failures-stage1-")

import contextlib
import io
from unittest.mock import patch

from spendguard.analyze.spend_reporting import receipt_cli, receipt_render, receipt_tally
from spendguard.analyze.spend_reporting.receipt_section_output import ReceiptSectionUnavailable


def test_receipt_render_failure_keeps_later_sections():
    output = io.StringIO()
    with patch('spendguard.lane_value.refresh_lane_value_if_stale'), \
         patch.object(receipt_cli, '_conv_org', return_value=None), \
         patch.object(receipt_render, '_basis_line', side_effect=TimeoutError('budget')), \
         patch.object(receipt_render, 'tally', return_value={'api': {'month': 7}}), \
         contextlib.redirect_stdout(output):
        status = receipt_cli.cli([])
    assert status == 0
    assert "Receipt incomplete" in output.getvalue()
    assert 'unavailable: TimeoutError: budget' in output.getvalue() and 'TOTAL' in output.getvalue()
    assert 'RESIDENCY (latest Claude Code session)' in output.getvalue()
    assert 'residency : unknown' in output.getvalue()


def test_receipt_lane_reader_errors_are_visible():
    for name in ('_lane_activity', '_routed_lane_value', '_est_by_source'):
        failures = []
        with patch.object(receipt_render, name, side_effect=ValueError('corrupt fixture')), \
             patch('spendguard.lane_queue._queue_receipt_visibility_lines', return_value=[]), \
             patch('spendguard.lane_queue.queue_overload_warning_lines', return_value=[]), \
             patch.object(receipt_render, '_basis_line', return_value=[]), \
             patch.object(receipt_render, '_unpriced_lines', return_value=[]), \
             patch.object(receipt_render, '_truncated_lines', return_value=[]), \
             patch.object(receipt_render, '_quarantine_lines', return_value=[]):
            output = '\n'.join(receipt_render._two_axis_table({}, failures))
        assert 'unavailable: ValueError: corrupt fixture' in output and failures


def test_receipt_cache_and_activity_errors_propagate():
    with patch.object(receipt_tally, '_receipt_est_records', side_effect=ValueError('corrupt')):
        try:
            receipt_tally._est_by_source()
        except ValueError:
            pass
        else:
            raise AssertionError('source cache failure disappeared')
    with patch.object(receipt_tally, '_receipt_aggregate_cache_path') as path:
        path.return_value.read_text.return_value = '{bad json'
        result = receipt_tally._routed_lane_value()
        assert isinstance(result, ReceiptSectionUnavailable)
        assert 'JSONDecodeError:' in result.reason




def test_scoped_tree_read_failure_still_renders():
    from spendguard.analyze.spend_reporting.receipt_section_output import emit_tree_receipt_sections
    output = io.StringIO()
    with patch('spendguard.store.spend_search.print_lane_failure_visibility'), contextlib.redirect_stdout(output):
        emit_tree_receipt_sections('org', None, lambda scope: (_ for _ in ()).throw(ValueError('bad tree')),
                                   lambda **kwargs: 'real table', lambda command: [])
    assert 'real table' in output.getvalue() and 'bad tree' in output.getvalue()


def test_late_table_failure_keeps_dollars_and_later_component():
    with patch.object(receipt_render, '_basis_line', side_effect=ValueError('bad basis')), \
         patch.object(receipt_render, '_unpriced_lines', return_value=['unpriced survives']), \
         patch('spendguard.lane_queue._queue_receipt_visibility_lines', return_value=[]), \
         patch('spendguard.lane_queue.queue_overload_warning_lines', return_value=[]), \
         patch.object(receipt_render, '_lane_activity', side_effect=ValueError('bad activity')), \
         patch.object(receipt_render, '_routed_lane_value', return_value={}), \
         patch.object(receipt_render, '_est_by_source', return_value={}):
        result = '\n'.join(receipt_render._two_axis_table({'api': {'month': 7}}, []))
    assert 'TOTAL' in result and 'bad activity' in result and 'bad basis' in result and 'unpriced survives' in result


def test_allocation_refusal_propagates_through_section_value():
    from spendguard.analyze.spend_reporting.receipt_section_output import _receipt_section_value
    refusal = receipt_tally.ReceiptPlanAllocationRefused('no allocation basis')
    try:
        _receipt_section_value('Spend tally', lambda: (_ for _ in ()).throw(refusal), [], None)
    except receipt_tally.ReceiptPlanAllocationRefused as error:
        assert error is refusal
    else:
        raise AssertionError('allocation refusal was swallowed')


def test_cli_preserves_allocation_refusal_handler():
    refusal = receipt_tally.ReceiptPlanAllocationRefused('no allocation basis')
    with patch('spendguard.lane_value.refresh_lane_value_if_stale'), \
         patch.object(receipt_cli, '_conv_org', return_value=None), \
         patch.object(receipt_render, 'tally', side_effect=refusal), \
         patch('spendguard.store.spend_search.print_lane_failure_visibility'), \
         patch('spendguard.claudecode.residency_summary_lines', return_value=[]), \
         patch('logging.Logger.exception') as handler:
        try:
            receipt_cli.cli([])
        except receipt_tally.ReceiptPlanAllocationRefused as error:
            assert error is refusal and str(error) == 'no allocation basis'
        else:
            raise AssertionError('CLI did not refuse allocation')
    assert handler.call_count == 1 and handler.call_args.args[1] is refusal


def test_section_error_redacts_secrets_and_home():
    import os
    from spendguard.analyze.spend_reporting.receipt_section_output import _RECEIPT_ERROR_DISPLAY_LENGTH, _receipt_section_value
    secret = 'sk-' + 'a' * 30
    home = os.path.expanduser('~')
    _, lines = _receipt_section_value('Test', lambda: (_ for _ in ()).throw(ValueError(secret + ' ' + home + '/private\nnext')), [], None)
    assert secret not in lines[0] and home not in lines[0] and '\n' not in lines[0] and 'ValueError' in lines[0]
    _, long_lines = _receipt_section_value('Test', lambda: (_ for _ in ()).throw(ValueError('x' * (_RECEIPT_ERROR_DISPLAY_LENGTH * 2))), [], None)
    assert len(long_lines[0]) <= _RECEIPT_ERROR_DISPLAY_LENGTH + len('Test unavailable:  (count unknown)')


def test_stop_hook_residency_failure_reports_incomplete():
    import json
    output = io.StringIO()
    with patch('spendguard.lane_value.refresh_lane_value_if_stale'), \
         patch.object(receipt_cli, 'tally', return_value={}), \
         patch.object(receipt_cli, 'render_line', return_value='tally survives'), \
         patch.object(receipt_cli, '_write_statusline_cache'), \
         patch.object(receipt_cli, '_compaction_hint'), \
         patch('spendguard.claudecode.residency_summary_lines', side_effect=OSError('first\nsecond')), \
         contextlib.redirect_stdout(output):
        assert receipt_cli.cli(['--stop-hook']) == 0
    message = json.loads(output.getvalue())['systemMessage']
    assert 'tally survives' in message
    assert 'Stop hook context unavailable: OSError: first second' in message
    assert 'Receipt incomplete' in message


def test_lane_refresh_failure_is_visible_in_receipt_modes():
    import json
    for args in ([], ['--line'], ['--json'], ['--stop-hook']):
        output = io.StringIO()
        with patch('spendguard.lane_value.refresh_lane_value_if_stale', side_effect=OSError('refresh failed')), \
             patch.object(receipt_cli, 'tally', return_value={}), \
             patch.object(receipt_cli, '_est_tree', return_value={}), \
             patch.object(receipt_cli, '_conv_org', return_value=None), \
             patch.object(receipt_cli, 'render_tree', return_value='tree survives'), \
             patch.object(receipt_cli, 'render_line', return_value='line survives'), \
             patch.object(receipt_cli, '_write_statusline_cache'), \
             patch.object(receipt_cli, '_compaction_hint'), \
             patch('spendguard.manage.admission.intent_family_budget_statuses', return_value={}), \
             patch('spendguard.store.spend_search.print_lane_failure_visibility'), \
             patch('spendguard.claudecode.residency_summary_lines', return_value=[]), \
             patch.object(receipt_cli, '_compaction_nudge', return_value=None), \
             contextlib.redirect_stdout(output):
            assert receipt_cli.cli(args) == 0
        text = output.getvalue()
        if args == ['--json']:
            data = json.loads(text)
            assert data['incomplete'] and 'refresh failed' in data['lane_value_refresh']['unavailable']
        else:
            assert 'refresh failed' in text and 'incomplete' in text


def test_stop_hook_invalid_input_is_visible():
    output = io.StringIO()
    with patch('spendguard.lane_value.refresh_lane_value_if_stale'), \
         patch.object(receipt_cli.sys, 'stdin', io.StringIO('{invalid')), \
         patch.object(receipt_cli, 'tally', return_value={}), \
         patch.object(receipt_cli, 'render_line', return_value='tally survives'), \
         patch.object(receipt_cli, '_write_statusline_cache'), \
         patch.object(receipt_cli, '_compaction_hint'), \
         patch('spendguard.claudecode.residency_summary_lines', return_value=[]), \
         patch.object(receipt_cli, '_compaction_nudge', return_value=None), \
         contextlib.redirect_stdout(output):
        assert receipt_cli.cli(['--stop-hook']) == 0
    assert 'Stop hook input unavailable:' in output.getvalue() and 'Receipt incomplete' in output.getvalue()


def test_codex_residency_failure_marks_stop_hook_incomplete():
    import json
    output = io.StringIO()
    with patch('spendguard.lane_value.refresh_lane_value_if_stale'), \
         patch.dict('os.environ', {'SPENDGUARD_HOOK_HOST': 'codex'}), \
         patch.object(receipt_cli, 'tally', return_value={}), \
         patch.object(receipt_cli, 'render_line', return_value='tally survives'), \
         patch.object(receipt_cli, '_write_statusline_cache'), \
         patch.object(receipt_cli, '_compaction_hint'), \
         patch('spendguard.codex.codex_hook_context_trajectory', side_effect=ValueError('bad trajectory')), \
         contextlib.redirect_stdout(output):
        assert receipt_cli.cli(['--stop-hook']) == 0
    message = json.loads(output.getvalue())['systemMessage']
    assert 'bad trajectory' in message and 'Receipt incomplete' in message


def test_receipt_refresh_and_stop_hook_preserve_refusal():
    refusal = receipt_tally.ReceiptPlanAllocationRefused('no allocation basis')
    for target in ('spendguard.lane_value.refresh_lane_value_if_stale',
                   'spendguard.claudecode.residency_summary_lines'):
        with patch('spendguard.lane_value.refresh_lane_value_if_stale'), \
             patch.object(receipt_cli, 'tally', return_value={}), \
             patch.object(receipt_cli, 'render_line', return_value='line'), \
             patch.object(receipt_cli, '_write_statusline_cache'), \
             patch.object(receipt_cli, '_compaction_hint'), \
             patch(target, side_effect=refusal):
            try:
                receipt_cli.cli(['--stop-hook'])
            except receipt_tally.ReceiptPlanAllocationRefused as error:
                assert error is refusal
            else:
                raise AssertionError('allocation refusal was swallowed')


def test_complete_receipt_bytes_match_merge_base_cli():
    import importlib.util
    from pathlib import Path

    fixture = Path(__file__).parent / 'fixtures' / 'receipt_cli_ed5dafc0.py'
    spec = importlib.util.spec_from_file_location('spendguard.analyze.spend_reporting.receipt_cli_reference', fixture)
    reference = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reference)
    for args in ([], ['--line'], ['--json'], ['--stop-hook']):
        results = []
        for module in (reference, receipt_cli):
            output = io.StringIO()
            with patch('spendguard.lane_value.refresh_lane_value_if_stale'), \
                 patch.object(module, 'tally', return_value={'api': {'month': 7}}), \
                 patch.object(module, '_est_tree', return_value={}), \
                 patch.object(module, '_conv_org', return_value=None), \
                 patch.object(module, 'render_tree', return_value='tree with $7'), \
                 patch.object(module, 'render_line', return_value='line with $7'), \
                 patch.object(module, '_write_statusline_cache'), \
                 patch.object(module, '_compaction_hint'), \
                 patch.object(module, '_compaction_nudge', return_value=None), \
                 patch('spendguard.manage.admission.intent_family_budget_statuses', return_value={}), \
                 patch('spendguard.manage.admission.admission_accessors.resolve__project', return_value=None), \
                 patch('spendguard.store.spend_search.print_lane_failure_visibility'), \
                 patch('spendguard.claudecode.residency_summary_lines', return_value=[]), \
                 patch.object(module.sys, 'stdin', io.StringIO('{}')), \
                 contextlib.redirect_stdout(output):
                status = module.cli(args)
            results.append((status, output.getvalue().encode()))
        assert results[0] == results[1], (args, results)


def test_queue_signature_reads_are_shared_across_deferrals():
    from contextlib import contextmanager
    from spendguard.manage.token_operations import lane_queue
    from spendguard.manage.admission import admission_accessors

    class QueueRows:
        def execute(self, query):
            return self

        def fetchall(self):
            return ([('intent', 'signature', 'pending', 1, '2020', str(index)) for index in range(5)]
                    + [('other', 'signature', 'pending', 1, '2020', 'other')])

    @contextmanager
    def rows_connection():
        yield QueueRows()

    with patch.object(lane_queue, '_queue_op', rows_connection), \
         patch.object(admission_accessors, 'resolve_gate_status', return_value={'fresh': True}) as status, \
         patch.object(lane_queue, '_queue_bound_intents_for_signature', return_value={'intent'}) as binding:
        blocked = lane_queue.queue_gate_blocked_summary()
        assert len(blocked) == 1 and blocked[0]['intent'] == 'other' and blocked[0]['count'] == 1
    assert status.call_count == 1 and binding.call_count == 1


def test_queue_warning_signature_matches_reference():
    import inspect
    from spendguard.manage.token_operations import lane_queue
    assert not inspect.signature(lane_queue.queue_gate_warning_lines).parameters


if __name__ == '__main__':
    test_receipt_render_failure_keeps_later_sections()
    test_receipt_lane_reader_errors_are_visible()
    test_receipt_cache_and_activity_errors_propagate()
    test_scoped_tree_read_failure_still_renders()
    test_late_table_failure_keeps_dollars_and_later_component()
    test_allocation_refusal_propagates_through_section_value()
    test_cli_preserves_allocation_refusal_handler()
    test_section_error_redacts_secrets_and_home()
    test_stop_hook_residency_failure_reports_incomplete()
    test_lane_refresh_failure_is_visible_in_receipt_modes()
    test_stop_hook_invalid_input_is_visible()
    test_codex_residency_failure_marks_stop_hook_incomplete()
    test_receipt_refresh_and_stop_hook_preserve_refusal()
    test_complete_receipt_bytes_match_merge_base_cli()
    test_queue_signature_reads_are_shared_across_deferrals()
    test_queue_warning_signature_matches_reference()
    print('receipt section failures: passed')
