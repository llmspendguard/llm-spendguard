"""Regression proofs for independently rendered, safe receipt diagnostics."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-component-independence-stage2-")

import contextlib
import io
import json
import secrets
from unittest.mock import patch

from spendguard.analyze.spend_reporting import receipt_cli, receipt_render
from spendguard.analyze.spend_reporting.receipt_section_output import _receipt_error_display


def test_components():
    tree = {'org': {'month': 2, 'teams': {}}}
    base = [patch.object(receipt_render, 'tally', return_value={'api': {'month': 7}}),
            patch.object(receipt_render, '_routed_lane_value', return_value={'lane': 'bad'}),
            patch.object(receipt_render, '_est_by_source', return_value={}),
            patch.object(receipt_render, '_lane_activity', return_value={}),
            patch.object(receipt_render, '_saved_lines', return_value=['savings real']),
            patch.object(receipt_render, '_est_tree', return_value=tree)]
    with contextlib.ExitStack() as stack:
        for item in base:
            stack.enter_context(item)
        result = receipt_render._render_tree_with_failures()
        assert 'TOTAL' in result and 'savings real' in result and 'org' in result and 'unavailable' in result
    with contextlib.ExitStack() as stack:
        for item in base[:1] + base[2:4] + base[5:]:
            stack.enter_context(item)
        stack.enter_context(patch.object(receipt_render, '_routed_lane_value', return_value={'lane': 2}))
        stack.enter_context(patch.object(receipt_render, '_saved_lines', side_effect=ValueError('savings')))
        result = receipt_render._render_tree_with_failures()
        assert 'TOTAL' in result and 'lane' in result and 'org' in result and 'savings' in result
    with contextlib.ExitStack() as stack:
        for item in base[:1] + base[2:5]:
            stack.enter_context(item)
        stack.enter_context(patch.object(receipt_render, '_routed_lane_value', return_value={'lane': 2}))
        stack.enter_context(patch.object(receipt_render, '_est_tree', return_value={'org': {}}))
        result = receipt_render._render_tree_with_failures()
        assert 'TOTAL' in result and 'lane' in result and 'savings real' in result and 'unavailable' in result


def test_reason():
    assert _receipt_error_display(ValueError()) == 'ValueError: (no message)'
    assert '\n' not in _receipt_error_display(ValueError('one\ntwo'))
    from spendguard.manage.token_operations import lane_queue
    secret = 'sk-' + secrets.token_hex()
    with patch.object(lane_queue, 'queue_depth', side_effect=ValueError(secret + '\nmore')), \
         patch.object(lane_queue, 'queue_gate_blocked_summary', return_value=[]):
        result = lane_queue._queue_receipt_visibility_lines([])
    assert 'ValueError:' in result[0] and secret not in result[0] and '\n' not in result[0]
    from spendguard.analyze.spend_reporting.receipt_tally import ReceiptPlanAllocationRefused
    refusal = ReceiptPlanAllocationRefused('refused')
    with patch.object(lane_queue, 'queue_depth', side_effect=refusal):
        try:
            lane_queue._queue_receipt_visibility_lines([])
        except ReceiptPlanAllocationRefused as error:
            assert error is refusal
        else:
            raise AssertionError('allocation refusal was swallowed')


def test_json_modes():
    from _receipt_rollup_fixture import complete_receipt_fixture_rollup
    from spendguard.analyze.spend_reporting import receipt_snapshot_materializer
    from spendguard.store.money_ledger.ledger import SpendLedger
    SpendLedger()
    complete_receipt_fixture_rollup()
    with patch.object(receipt_snapshot_materializer, 'tally', side_effect=ValueError('bad')):
        receipt_snapshot_materializer.refresh_receipt_render_snapshot()
    for flag in ('--json', '--stop-hook'):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            receipt_cli.cli([flag])
        data = json.loads(output.getvalue())
        assert 'unavailable' in str(data).lower() and 'ValueError: bad' in str(data)
        if flag == '--stop-hook':
            assert 'systemMessage' in data
        else:
            assert data['incomplete'] and {'tally', 'tree', 'intent_family_caps'} <= data.keys()


def test_failed_tally_cache():
    with patch.object(receipt_render, 'tally', side_effect=ValueError('bad')), patch.object(receipt_render, '_est_tree', return_value={}):
        result = receipt_render._render_tree_with_failures()
    assert 'cache split could not be read' in result and 'no measured token data' not in result


if __name__ == '__main__':
    import sys
    globals()[sys.argv[1]]() if len(sys.argv) > 1 else [test_components(), test_reason(), test_json_modes(), test_failed_tally_cache()]
    print('receipt component independence: passed')
