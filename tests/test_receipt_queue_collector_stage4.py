"""Queue receipt failures remain safe and reach the incomplete collector."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-queue-collector-stage4-")

import ast
import contextlib
import inspect
import io
import secrets
from unittest.mock import patch
import sqlite3

from spendguard.analyze.spend_reporting import receipt_render, receipt_section_output as output
from spendguard.manage.token_operations import lane_queue

DIAGNOSTIC_LINE_LIMIT = 350
LONG_DIAGNOSTIC_LENGTH = 1000


def test_queue_schema_migration_propagates_unrelated_operational_error():
    connection = sqlite3.connect(':memory:')

    class FailingQueueAlter:
        def execute(self, statement, *args):
            if statement.startswith('ALTER TABLE lane_queue ADD COLUMN'):
                raise sqlite3.OperationalError('migration failed')
            return connection.execute(statement, *args)

    try:
        lane_queue._ensure_queue_schema(FailingQueueAlter())
    except sqlite3.OperationalError as error:
        assert str(error) == 'migration failed'
    else:
        raise AssertionError('queue migration failure was swallowed')
    finally:
        connection.close()


def test_queue_receipt_failure_collector():
    secret = 'sk-' + secrets.token_hex()
    for reader in ('queue_depth', 'queue_gate_blocked_summary', 'read_overload_skip'):
        for message in ('', secret + '\n' + 'x' * LONG_DIAGNOSTIC_LENGTH):
            failures = []
            with patch.object(lane_queue, 'queue_depth', return_value={'pending': 0}), \
                 patch.object(lane_queue, 'queue_gate_blocked_summary', return_value=[]), \
                 patch.object(lane_queue, 'read_overload_skip', return_value={}), \
                 patch.object(lane_queue, reader, side_effect=ValueError(message)):
                lines, _ = output._receipt_tail_components(lane_queue, failures, (lambda: [],) * 4)
            unavailable = [line for line in lines if 'unavailable' in line]
            assert unavailable and failures, (reader, lines, failures)
            assert secret not in str(unavailable) and all('\n' not in line and len(line) < DIAGNOSTIC_LINE_LIMIT for line in unavailable)
            assert 'ValueError:' in unavailable[0]


def test_receipt_unavailable_sections_signal_incomplete():
    sections = ('queue_depth', 'queue_gate_blocked_summary', 'read_overload_skip',
                '_basis_line', '_unpriced_lines', '_truncated_lines', '_quarantine_lines',
                '_lane_activity', '_routed_lane_value', '_est_by_source', 'external')
    for section in sections:
        result = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(lane_queue, 'queue_depth', return_value={'pending': 0}))
            stack.enter_context(patch.object(lane_queue, 'queue_gate_blocked_summary', return_value=[]))
            stack.enter_context(patch.object(lane_queue, 'read_overload_skip', return_value={}))
            for name in sections[3:-1]:
                stack.enter_context(patch.object(receipt_render, name, return_value=[] if name in sections[3:7] else {}))
            target = lane_queue if section in sections[:3] else receipt_render
            if section != 'external':
                stack.enter_context(patch.object(target, section, side_effect=ValueError('failed')))
            tally = {'external': output.ReceiptSectionUnavailable(ValueError('failed'))} if section == 'external' else {}
            stack.enter_context(patch('spendguard.store.spend_search.print_lane_failure_visibility'))
            stack.enter_context(contextlib.redirect_stdout(result))
            output.emit_tree_receipt_sections(None, None, lambda _: {},
                lambda tally=tally, **_: '\n'.join(receipt_render._two_axis_table(tally, output._RECEIPT_SECTION_FAILURES.get())),
                lambda _: [])
        text = result.getvalue()
        assert 'unavailable' in text and 'Receipt incomplete:' in text, (section, text)

    outer = ('tally', '_two_axis_table', '_cache_split_line', '_saved_lines', '_est_tree',
             'intent_family_budget_lines', '_receipt_tree_attribution', 'lane failures', 'residency', 'tree')
    for section in outer:
        result = io.StringIO()
        tree = {'org': {'month': 1, 'teams': {}}}
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(receipt_render, 'tally', return_value={}))
            stack.enter_context(patch.object(receipt_render, '_two_axis_table', return_value=[]))
            stack.enter_context(patch.object(receipt_render, '_cache_split_line', return_value=''))
            stack.enter_context(patch.object(receipt_render, '_saved_lines', return_value=[]))
            stack.enter_context(patch.object(receipt_render, '_est_tree', return_value=tree))
            stack.enter_context(patch('spendguard.manage.admission.intent_family_budget_lines', return_value=[]))
            stack.enter_context(patch('spendguard.store.spend_search.print_lane_failure_visibility'))
            if section in outer[:5]:
                stack.enter_context(patch.object(receipt_render, section, side_effect=ValueError('failed')))
            elif section == 'intent_family_budget_lines':
                stack.enter_context(patch('spendguard.manage.admission.intent_family_budget_lines', side_effect=ValueError('failed')))
            elif section == '_receipt_tree_attribution':
                stack.enter_context(patch.object(output, section, side_effect=ValueError('failed')))
            elif section == 'lane failures':
                stack.enter_context(patch('spendguard.store.spend_search.print_lane_failure_visibility', side_effect=ValueError('failed')))
            def read_tree(_, section=section, tree=tree):
                if section == 'tree':
                    raise ValueError('failed')
                return tree
            def residency(_, section=section):
                if section == 'residency':
                    raise ValueError('failed')
                return []
            stack.enter_context(contextlib.redirect_stdout(result))
            output.emit_tree_receipt_sections('org', None, read_tree,
                lambda scope, project=None: receipt_render._render_tree_with_failures(
                    scope, project, output._RECEIPT_SECTION_FAILURES.get()), residency)
        text = result.getvalue()
        assert 'unavailable' in text and 'Receipt incomplete:' in text, (section, text)


def test_queue_reason_import_respects_context():
    tree = ast.parse(inspect.getsource(lane_queue))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert 'receipt_section_output' not in (node.module or '')


if __name__ == '__main__':
    test_queue_schema_migration_propagates_unrelated_operational_error()
    test_queue_receipt_failure_collector()
    test_receipt_unavailable_sections_signal_incomplete()
    test_queue_reason_import_respects_context()
    print('queue collector: passed')
