"""Receipt exception handlers must propagate or represent unavailable sections."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-exception-structure-guard-")

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RECEIPT_DIR = ROOT / 'src' / 'spendguard' / 'analyze' / 'spend_reporting'
MODULES = ('receipt_cli.py', 'receipt_render.py', 'receipt_scope_discovery.py', 'receipt_tally.py', 'receipt_section_output.py', 'receipt_emit.py', 'receipt_flow_reads.py', 'receipt_cli_availability.py', 'receipt_statusline_cache.py', 'stop_receipt_renderer.py')
QUEUE_PATH = ROOT / 'src' / 'spendguard' / 'manage' / 'token_operations' / 'lane_queue.py'
QUEUE_FUNCTIONS = frozenset(('_queue_op', '_ensure_queue_schema', 'queue_depth', 'queue_receipt_segment',
                             '_queue_receipt_visibility_lines', 'queue_gate_blocked_summary',
                             'queue_gate_warning_lines', '_queue_gate_warning_lines_for_groups', 'queue_overload_warning_lines', 'read_overload_skip',
                             '_decode_queue_audit', '_queue_bound_intents_for_signature'))
# Keys are (file, enclosing function, exception type, occurrence); values explain the exception.
JUSTIFIED_HANDLERS = {
    ('stop_receipt_renderer.py', 'render_stop_receipt_cached', '(ValueError, OSError)', 1):
        'Invalid or unreadable hook input uses an empty payload and session identifier.',
    ('receipt_tally.py', '_read_receipt_est_records', 'FileNotFoundError', 1):
        'A cache that has never been built is absent; ledger records remain available.',
    ('receipt_tally.py', '_est_tally', 'FileNotFoundError', 1):
        'Only the legacy aggregate cache itself being absent means no prior stamp; other failures propagate.',
    ('receipt_tally.py', 'stamp_remote', 'FileNotFoundError', 1):
        'Only the aggregate cache itself being absent permits first-use creation; other failures propagate.',
    ('receipt_tally.py', '_routed_lane_value', 'FileNotFoundError', 1):
        'A cache that has never been built has no routed records.',
    ('receipt_tally.py', '_remote_tally', 'FileNotFoundError', 1):
        'No remote cache means no prior remote stamp.',
    ('receipt_render.py', 'receipt_render_project_tally', 'ReceiptRollupNotReady', 1):
        'Returns the structured project failure payload, which the renderer reports as pending.',
    ('receipt_tally.py', 'receipt_grouped_project_tallies', 'Exception', 1):
        'Retry-marker inspection failure is passed to each project tally as a named gap.',
    ('receipt_tally.py', 'receipt_grouped_project_tallies', 'Exception', 2):
        'Each project failure is retained as a structured unavailable or refusal result.',
    ('receipt_tally.py', 'receipt_grouped_project_tallies', 'ReceiptRollupNotReady', 1):
        'A missing project rollup is reported for each project while the global snapshot remains available.',
    ('receipt_tally.py', '_unpriced_lines', 'pricing.PriceUnknownError', 1):
        'An unknown price is counted and explicitly excluded from the total.',
    ('lane_queue.py', 'queue_depth', 'Exception', 1):
        'Receipt callers enable strict mode; other queue clients retain their compatibility fallback.',
    ('lane_queue.py', '_queue_gate_warning_lines_for_groups', '(AttributeError, TypeError, ValueError)', 1):
        'A malformed timestamp is explicitly shown as an unknown age while the queue group remains visible.',
    ('lane_queue.py', '_decode_queue_audit', '(ValueError, TypeError)', 1):
        'Corrupt historical queue evidence is retained as a named, counted audit gap.',
    ('receipt_cli.py', 'stop_receipt_upgrade_notice', 'FileNotFoundError', 1):
        'A missing optional hook settings file means there is no installed hook to upgrade.',
    ('receipt_cli.py', '_install_claude_code', 'Exception', 1):
        'Retries with the full status-line command when the fast script cannot be installed.',
    ('receipt_cli.py', 'cli', 'Exception', 1):
        'An invalid context percentage affects only the status-line prefix, not receipt figures, counts or sections.',
    ('receipt_cli.py', 'install_cli', 'IndexError', 1):
        'A missing installer host argument is command-line plumbing and cannot change receipt figures, counts or sections.',
    ('receipt_cli.py', 'cli', 'Exception', 2):
        'Delegates to the bounded unavailable renderer for the selected output format.',
    ('receipt_statusline_cache.py', '_render_cached_statusline', 'Exception', 1):
        'Retries a failed cache read by calculating a fresh tally.',
    ('receipt_emit.py', '_out', 'Exception', 1):
        'A stream write failure cannot change the already-rendered receipt text.',
    ('receipt_emit.py', '_write_statusline_cache', 'Exception', 1):
        'A cache write failure occurs after rendering and cannot change the receipt text.',
    ('receipt_emit.py', '_compaction_hint', 'Exception', 1): 'A cache read failure recomputes the compaction hint.',
    ('receipt_emit.py', '_compaction_hint', 'Exception', 2): 'A configuration failure uses the default compaction threshold.',
    ('receipt_emit.py', '_compaction_hint', 'Exception', 3): 'A ratio failure is reported on stderr and leaves the ratio unknown.',
    ('receipt_emit.py', '_compaction_hint', 'Exception', 4): 'A cache write failure leaves the computed hint available.',
    ('receipt_emit.py', '_nudge_should_fire', 'Exception', 1): 'A nudge state failure suppresses the advisory interrupt.',
    ('receipt_emit.py', '_compaction_nudge', 'Exception', 1): 'A malformed transcript line is skipped while looking for usage.',
    ('receipt_emit.py', '_compaction_nudge', 'Exception', 2): 'A hint read failure uses the default threshold.',
    ('receipt_emit.py', '_compaction_nudge', 'Exception', 3): 'A rate failure omits the estimated reread cost from the nudge.',
    ('receipt_emit.py', '_compaction_nudge', 'Exception', 4): 'An unexpected failure suppresses the advisory nudge.',
}


class ReceiptHandlerCollector(ast.NodeVisitor):
    """Collect handlers owned by one function without descending into nested functions."""

    def __init__(self):
        self.handlers = []

    def visit_ExceptHandler(self, node):
        self.handlers.append(node)
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        pass

    visit_AsyncFunctionDef = visit_FunctionDef


def receipt_handler_records_unavailable(handler):
    """Require a constructed unavailable value to reach a return or output collection."""
    names = set()
    for node in ast.walk(handler):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            if isinstance(node.value.func, ast.Name) and node.value.func.id == 'ReceiptSectionUnavailable':
                if any(isinstance(target, (ast.Subscript, ast.Attribute)) for target in node.targets):
                    return True
                names.update(target.id for target in node.targets if isinstance(target, ast.Name))
    for node in ast.walk(handler):
        if isinstance(node, ast.Return):
            output = node.value
        elif isinstance(node, ast.Call) and (isinstance(node.func, ast.Name) and node.func.id in ('print', '_out')
                                           or isinstance(node.func, ast.Attribute) and node.func.attr == 'append'):
            output = node
        else:
            continue
        if output is not None and any(
            isinstance(item, ast.Name) and item.id in names
            or isinstance(item, ast.Call) and isinstance(item.func, ast.Name)
            and item.func.id == 'ReceiptSectionUnavailable'
            for item in ast.walk(output)
        ):
            return True
    return False


def receipt_exception_structure_failures():
    failures = []
    seen = set()
    for path in [*(RECEIPT_DIR / name for name in MODULES), QUEUE_PATH]:
        tree = ast.parse(path.read_text(), filename=str(path))
        for function in (node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))):
            if path == QUEUE_PATH and function.name not in QUEUE_FUNCTIONS:
                continue
            occurrences = {}
            collector = ReceiptHandlerCollector()
            for statement in function.body:
                collector.visit(statement)
            for handler in collector.handlers:
                kind = ast.unparse(handler.type) if handler.type else 'bare'
                occurrences[kind] = occurrences.get(kind, 0) + 1
                key = (path.name, function.name, kind, occurrences[kind])
                seen.add(key)
                if key in JUSTIFIED_HANDLERS:
                    continue
                if handler.body and isinstance(handler.body[-1], ast.Raise):
                    continue
                if receipt_handler_records_unavailable(handler):
                    continue
                failures.append(f'{path.relative_to(ROOT)}:{handler.lineno}: {key}')
    failures.extend(f'listed handler missing: {key}' for key in JUSTIFIED_HANDLERS.keys() - seen)
    return failures


def test_receipt_exception_structure_guard():
    assert all(JUSTIFIED_HANDLERS.values()), 'each exception requires an explanation'
    failures = receipt_exception_structure_failures()
    assert not failures, '\n'.join(failures)


def test_receipt_queue_segment_reports_read_failure():
    from unittest.mock import patch
    from spendguard.manage.token_operations import lane_queue

    with patch.object(lane_queue, '_queue_op', side_effect=OSError('queue read failed')):
        result = lane_queue.queue_receipt_segment()
    assert 'lane queue unavailable:' in result
    assert 'count unknown' in result


def test_receipt_tally_exception_reprs_are_not_rendered():
    tree = ast.parse((RECEIPT_DIR / 'receipt_tally.py').read_text())
    tally = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'tally')
    for handler in (node for node in ast.walk(tally) if isinstance(node, ast.ExceptHandler)):
        assert not any(isinstance(node, ast.FormattedValue) and node.conversion == ord('r')
                       for node in ast.walk(handler)), handler.lineno


def test_receipt_guard_rejects_discarded_unavailable_value():
    discarded = ast.parse('try:\n pass\nexcept Exception as e:\n ReceiptSectionUnavailable(e)')
    returned = ast.parse('try:\n pass\nexcept Exception as e:\n return ReceiptSectionUnavailable(e)')
    emitted = ast.parse('try:\n pass\nexcept Exception as e:\n _out(f"{ReceiptSectionUnavailable(e).reason}")')
    assert not receipt_handler_records_unavailable(discarded.body[0].handlers[0])
    assert receipt_handler_records_unavailable(returned.body[0].handlers[0])
    assert receipt_handler_records_unavailable(emitted.body[0].handlers[0])


def test_receipt_optional_diagnostics_report_failures():
    from unittest.mock import patch
    from spendguard.analyze.spend_reporting import receipt_render

    with patch.object(receipt_render.os.path, 'exists', return_value=True), \
         patch('builtins.open', side_effect=OSError('gate read failed')):
        assert 'test-first gate unavailable:' in receipt_render._gate_blocks_line()
    with patch('spendguard.reliability.health_alert', side_effect=OSError('health read failed')):
        assert 'lane health unavailable:' in receipt_render._lane_health_alert()


def test_receipt_hook_settings_error_is_single_line():
    from unittest.mock import patch
    from spendguard.analyze.spend_reporting import receipt_cli

    with patch.object(receipt_cli.pathlib.Path, 'read_text', side_effect=OSError('first\nsecond')):
        result = receipt_cli.stop_receipt_upgrade_notice()
    assert '\n' not in result
    assert 'OSError: first second' in result


def test_stop_captured_error_is_scrubbed_single_line_and_bounded():
    import json
    import os
    import subprocess
    import sys
    import tempfile
    import shutil
    from datetime import datetime, timezone
    from spendguard.egress.receipt_unavailability import RECEIPT_ERROR_DISPLAY_LENGTH
    from spendguard.analyze.spend_reporting.receipt_section_output import ReceiptSectionUnavailable

    secret = 'private@example.com\n' + 'x' * (RECEIPT_ERROR_DISPLAY_LENGTH * 2)
    reason = ReceiptSectionUnavailable(ValueError(secret)).reason
    with tempfile.TemporaryDirectory() as home:
        installed = Path(home) / 'stop_receipt_renderer.py'
        shutil.copyfile(RECEIPT_DIR / installed.name, installed)
        shutil.copyfile(RECEIPT_DIR / 'receipt_snapshot_reader.py', Path(home) / 'receipt_snapshot_reader.py')
        snapshot = {'as_of': datetime.now(timezone.utc).isoformat(), 'failures': [reason]}
        (Path(home) / 'receipt_cache.json').write_text(
            '{"render_snapshot":' + json.dumps(snapshot) + ',\n"history":{}}', encoding='utf-8')
        result = subprocess.run(
            [sys.executable, '-S', '-I', str(installed)],
            input='{}', text=True, capture_output=True,
            env={**os.environ, 'SPENDGUARD_HOME': home}, check=True,
        )
    message = json.loads(result.stdout)['systemMessage']
    failure_line = next(line for line in message.splitlines() if line.startswith('Receipt section unavailable:'))
    assert 'private@example.com' not in message
    assert '\n' not in reason
    assert len(reason) <= RECEIPT_ERROR_DISPLAY_LENGTH + len('ValueError: ')
    assert failure_line.endswith(reason)


if __name__ == '__main__':
    test_receipt_guard_rejects_discarded_unavailable_value()
    test_receipt_optional_diagnostics_report_failures()
    test_receipt_hook_settings_error_is_single_line()
    test_receipt_queue_segment_reports_read_failure()
    test_receipt_tally_exception_reprs_are_not_rendered()
    test_stop_captured_error_is_scrubbed_single_line_and_bounded()
    test_receipt_exception_structure_guard()
    print('receipt exception structure: passed')
