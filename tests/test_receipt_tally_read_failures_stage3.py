"""Each receipt tally reader distinguishes an unreadable source from an empty one."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-receipt-tally-read-failures-stage3-")

import ast
import contextlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from unittest.mock import Mock

from spendguard.analyze.spend_reporting import receipt_render

from spendguard.analyze.spend_reporting import receipt_tally as tally
from spendguard.analyze.spend_reporting import receipt_section_output as output

TEST_AGGREGATE_CACHE_NAME = 'aggregate.json'


def test_remote_stamp_creates_missing_aggregate_cache():
    with TemporaryDirectory() as directory:
        cache = Path(directory) / TEST_AGGREGATE_CACHE_NAME
        with patch.object(tally, '_receipt_aggregate_cache_path', return_value=cache):
            tally.stamp_remote([])
        assert 'remote' in json.loads(cache.read_text())


def test_estimate_nested_missing_file_is_unavailable():
    with patch.object(tally, '_receipt_est_records', side_effect=FileNotFoundError('nested read failed')):
        result = tally._est_tally()
    assert isinstance(result, output.ReceiptSectionUnavailable)
    assert 'nested read failed' in result.reason


def test_receipt_cache_stamp_failures_propagate():
    for stamp in (tally.stamp_est_value, tally.stamp_remote):
        with patch.object(tally, '_windows', side_effect=OSError('stamp failed')):
            try:
                stamp([])
            except OSError as error:
                assert str(error) == 'stamp failed'
            else:
                raise AssertionError(f'{stamp.__name__} hid the stamp failure')


def test_receipt_remote_stamp_does_not_replace_unreadable_cache():
    cache = Mock()
    cache.read_text.side_effect = OSError('cache read failed')
    with patch.object(tally, '_receipt_aggregate_cache_path', return_value=cache), \
         patch.object(tally.config, 'update_json') as update:
        try:
            tally.stamp_remote([])
        except OSError as error:
            assert str(error) == 'cache read failed'
        else:
            raise AssertionError('unreadable cache was replaced')
    update.assert_not_called()


def test_receipt_input_cache_failure_is_not_empty_data():
    with patch('spendguard.manage.admission.admission_accessors.resolve_input_cache_split',
               side_effect=OSError('input cache failed')):
        result = tally.tally()
    unavailable = result['input_cache']
    assert isinstance(unavailable, output.ReceiptSectionUnavailable)
    assert unavailable.reason == 'OSError: input cache failed'
    with patch('spendguard.reliability.launchd_receipt_health', return_value='health'):
        assert 'input cache' in receipt_render.render_line(result).lower()


def test_receipt_remote_read_failure_is_excluded_from_totals():
    with patch.object(Path, 'read_text', side_effect=OSError('remote cache failed')):
        unavailable = tally._remote_tally()
    assert isinstance(unavailable, output.ReceiptSectionUnavailable)
    with patch.object(tally, '_remote_tally', return_value=unavailable):
        result = tally.tally()
    assert result['remote'] is unavailable
    assert 'remote (unavailable)' in result['real_month_excludes']
    with patch('spendguard.reliability.launchd_receipt_health', return_value='health'):
        line = receipt_render.render_line(result)
    assert 'remote (unavailable' in line
    failures = []
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch('spendguard.lane_queue._queue_receipt_visibility_lines', return_value=[]))
        stack.enter_context(patch('spendguard.lane_queue.queue_overload_warning_lines', return_value=[]))
        for name in ('_lane_activity', '_routed_lane_value', '_est_by_source'):
            stack.enter_context(patch.object(receipt_render, name, return_value={}))
        for name in ('_basis_line', '_unpriced_lines', '_truncated_lines', '_quarantine_lines'):
            stack.enter_context(patch.object(receipt_render, name, return_value=[]))
        lines = receipt_render._two_axis_table(result, failures)
    assert unavailable in failures
    assert any('Remote unavailable: OSError: remote cache failed' in line for line in lines)
    assert 'remote (unavailable)' in next(line for line in lines if line.startswith('TOTAL'))
    with patch.object(Path, 'read_text', return_value='{}'):
        assert tally._remote_tally() is None
    with TemporaryDirectory() as directory, \
         patch.object(tally, '_receipt_aggregate_cache_path', return_value=Path(directory) / TEST_AGGREGATE_CACHE_NAME):
        assert tally._remote_tally() is None


def test_receipt_estimate_cache_missing_is_empty_and_corrupt_is_unavailable():
    with TemporaryDirectory() as directory, \
         patch.object(tally, '_receipt_aggregate_cache_path', return_value=Path(directory) / TEST_AGGREGATE_CACHE_NAME), \
         patch.object(tally.config, 'db_path', return_value=Path(directory) / 'absent-ledger'):
        records = tally._receipt_est_records()
    assert records == {}
    with patch.object(Path, 'read_text', side_effect=ValueError('corrupt estimate cache')):
        records = tally._receipt_est_records()
    assert isinstance(records, output.ReceiptSectionUnavailable)
    assert 'corrupt estimate cache' in records.reason
    with TemporaryDirectory() as directory, \
         patch.object(tally, '_receipt_est_records', return_value={}), \
         patch.object(tally, '_receipt_aggregate_cache_path', return_value=Path(directory) / TEST_AGGREGATE_CACHE_NAME):
        estimate = tally._est_tally()
    assert estimate is None
    with patch.object(tally, '_receipt_est_records', return_value={}), \
         patch.object(Path, 'read_text', return_value='{}'):
        assert tally._est_tally() is None
    with patch.object(tally, '_est_tally', return_value=records):
        result = tally.tally()
        assert result['est_value'] is records
        with patch.object(tally, '_plan_usd', return_value=(1, False)):
            try:
                tally.tally(project='test-project')
            except tally.ReceiptPlanAllocationRefused:
                pass
            else:
                raise AssertionError('unavailable plan basis was allocated')
    with patch('spendguard.reliability.launchd_receipt_health', return_value='health'):
        assert 'est value unavailable:' in receipt_render.render_line(result)


def test_receipt_truncation_remedy_read_errors_propagate():
    connection = Mock()
    connection.execute.side_effect = OSError('cap read failed')
    with patch('spendguard.pricing.max_output_tokens', return_value=1):
        try:
            tally.truncation_remedy(connection, 'model')
        except OSError as error:
            assert str(error) == 'cap read failed'
        else:
            raise AssertionError('cap read failure was treated as an empty result')
    with patch('spendguard.pricing.max_output_tokens', side_effect=OSError('ceiling read failed')):
        try:
            tally.truncation_remedy(connection, 'model')
        except OSError as error:
            assert str(error) == 'ceiling read failed'
        else:
            raise AssertionError('ceiling read failure was treated as an unknown ceiling')
    connection.execute.side_effect = None
    connection.execute.return_value.fetchall.return_value = []
    with patch('spendguard.pricing.max_output_tokens', return_value=1):
        assert tally.truncation_remedy(connection, 'model') == (
            tally.RAISABLE, 'no observed cap for this model — `spendguard maxtokens <sig>` once it has run '
            "through the gate's response recorder", '')
    with patch('spendguard.store.spend_search.ledger_read_accessors.resolve__ledger_read_connection',
               return_value=contextlib.nullcontext(connection)), \
         patch.object(tally, '_truncation_rows', side_effect=OSError('cap read failed')):
        unavailable = tally._truncated_lines()
    assert isinstance(unavailable, output.ReceiptSectionUnavailable)
    assert unavailable.reason == 'OSError: cap read failed'


def test_receipt_stale_caption_read_failures_are_unavailable():
    stale = {'asof': 'invalid-date', 'stale': True}
    assert isinstance(tally._asof_label(stale), output.ReceiptSectionUnavailable)
    stale['asof'] = tally._utc_today().isoformat()
    with patch('spendguard.lane_value.ledger_valued_lanes', side_effect=OSError('lane read failed')):
        result = tally._asof_label(stale)
    assert isinstance(result, output.ReceiptSectionUnavailable)
    assert result.reason == 'OSError: lane read failed'
    failures = []
    token = output._RECEIPT_SECTION_FAILURES.set(failures)
    try:
        with patch.object(receipt_render, '_asof_label', return_value=result), \
             patch('spendguard.manage.admission.admission_accessors.resolve_risks', return_value=[]):
            lines = receipt_render._tally_lines({'est_value': {'month': 1}})
    finally:
        output._RECEIPT_SECTION_FAILURES.reset(token)
    assert failures == [result]
    assert sum('Plan usage caption unavailable: OSError: lane read failed' in line for line in lines) == 1


def test_receipt_invalid_subscription_configuration_refuses_fallback():
    with patch.dict(tally.os.environ, {'SPENDGUARD_PLAN_USD': 'invalid'}, clear=True):
        try:
            tally._plan_usd()
        except ValueError:
            pass
        else:
            raise AssertionError('invalid subscription amount became an assumed default')
    with patch.dict(tally.os.environ, {}, clear=True), \
         patch.object(tally.config, '_cfg_get', side_effect=lambda _section, key, _default: [
             {'usd': 'invalid'}] if key == 'plans' else None):
        try:
            tally._plan_usd()
        except ValueError:
            pass
        else:
            raise AssertionError('invalid subscription plan became an assumed default')


def test_receipt_routed_lane_missing_cache_is_empty_but_corrupt_is_unavailable():
    import errno
    missing_cache = FileNotFoundError(errno.ENOENT, 'cache absent', str(tally._receipt_aggregate_cache_path()))
    with patch.object(Path, 'read_text', side_effect=missing_cache):
        result = tally._routed_lane_value()
    assert result == {}
    with patch.object(Path, 'read_text', side_effect=ValueError('cache corrupt')):
        result = tally._routed_lane_value()
    assert isinstance(result, output.ReceiptSectionUnavailable)
    assert result.reason == 'ValueError: cache corrupt'
    with patch.object(Path, 'read_text', return_value='{}'):
        assert tally._routed_lane_value() == {}


def test_receipt_tally_reader_failure_values():
    cases = (
        ('external', tally._external_tally, 'spendguard.manage.admission.admission_accessors.resolve_by_day', {}),
        ('basis', tally._basis_line, 'spendguard.manage.admission.admission_accessors.resolve_by_basis', {}),
        ('unpriced', tally._unpriced_lines, 'spendguard.manage.admission.admission_accessors.resolve_unpriced_since', []),
        ('truncation', tally._truncated_lines, 'spendguard.store.spend_search.ledger_read_accessors.resolve__ledger_read_connection', None),
        ('quarantine', tally._quarantine_lines, 'spendguard.manage.admission.admission_accessors.resolve_quarantined_since', []),
        ('lane activity', tally._lane_activity, 'spendguard.store.spend_search.ledger_read_accessors.resolve_read_receipt_lane_activity', []),
    )
    failures = []
    for label, reader, target, empty in cases:
        with patch(target, side_effect=OSError('reader failed')):
            try:
                value = reader()
                assert isinstance(value, output.ReceiptSectionUnavailable), (label, value)
            except Exception as error:
                failures.append(f'{label}: {type(error).__name__}')
        if label != 'truncation':
            with patch(target, return_value=empty):
                try:
                    assert not reader(), label
                except Exception as error:
                    failures.append(f'{label} empty: {type(error).__name__}')
    assert not failures, failures
    with patch('spendguard.store.spend_search.ledger_read_accessors.resolve__ledger_read_connection',
               return_value=contextlib.nullcontext(None)), \
         patch('spendguard.store.spend_search.ledger_read_accessors.resolve_read_receipt_truncation_groups', return_value=[]), \
         patch('spendguard.store.spend_search.ledger_read_accessors.resolve_read_filtered_ledger_count', return_value=0):
        assert tally._truncated_lines() == []


def test_receipt_tally_unavailable_is_rendered():
    readers = ('_basis_line', '_unpriced_lines', '_truncated_lines', '_quarantine_lines')
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch('spendguard.lane_queue._queue_receipt_visibility_lines', return_value=[]))
        stack.enter_context(patch('spendguard.lane_queue.queue_overload_warning_lines', return_value=[]))
        stack.enter_context(patch.object(receipt_render, '_lane_activity', return_value={}))
        stack.enter_context(patch.object(receipt_render, '_routed_lane_value', return_value={}))
        stack.enter_context(patch.object(receipt_render, '_est_by_source', return_value={}))
        for name in readers:
            stack.enter_context(patch.object(receipt_render, name, return_value=output.ReceiptSectionUnavailable(OSError('failed'))))
        external = output.ReceiptSectionUnavailable(OSError('external failed'))
        lines = receipt_render._two_axis_table({'external': external}, [])
    text = '\n'.join(lines)
    for label in ('Basis', 'Unpriced', 'Truncated', 'Quarantine', 'External'):
        assert label + ' unavailable:' in text, text
    total = next(line for line in lines if line.startswith('TOTAL'))
    for label in ('basis', 'unpriced', 'truncated', 'quarantine', 'external'):
        assert label + ' (unavailable)' in total, total
    with patch('spendguard.reliability.launchd_receipt_health', return_value='health'):
        line = receipt_render.render_line({'external': external, 'lanes': output.ReceiptSectionUnavailable(OSError('lane failed'))})
    assert 'excludes: external (unavailable' in line and 'lanes: unavailable:' in line


def test_receipt_each_tail_failure_is_independent():
    readers = {'Basis': '_basis_line', 'Unpriced': '_unpriced_lines',
               'Truncated': '_truncated_lines', 'Quarantine': '_quarantine_lines'}
    for label, failing_reader in readers.items():
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch('spendguard.lane_queue._queue_receipt_visibility_lines', return_value=[]))
            stack.enter_context(patch('spendguard.lane_queue.queue_overload_warning_lines', return_value=[]))
            stack.enter_context(patch.object(receipt_render, '_lane_activity', return_value={}))
            stack.enter_context(patch.object(receipt_render, '_routed_lane_value', return_value={}))
            stack.enter_context(patch.object(receipt_render, '_est_by_source', return_value={}))
            for name in readers.values():
                value = output.ReceiptSectionUnavailable(OSError('failed')) if name == failing_reader else []
                stack.enter_context(patch.object(receipt_render, name, return_value=value))
            lines = receipt_render._two_axis_table({}, [])
        assert any(line.startswith(label + ' unavailable:') for line in lines), label
        assert label.lower() + ' (unavailable)' in next(line for line in lines if line.startswith('TOTAL')), label
        assert not any(other + ' unavailable:' in line for other in readers if other != label for line in lines), label


def test_receipt_json_reports_unavailable_external_amount():
    with patch.object(tally, '_remote_tally', return_value=None), \
         patch.object(tally, '_external_tally', return_value=output.ReceiptSectionUnavailable(OSError('external failed'))):
        data = json.loads(json.dumps(tally.tally()))
    assert data['external']['unavailable'] == 'OSError: external failed'
    assert data['real_month_excludes'] == ['external (unavailable)']


def test_receipt_tally_catches_cannot_return_empty_standins():
    source = Path(tally.__file__).read_text()
    tree = ast.parse(source)
    names = {'_basis_line', '_unpriced_lines', '_truncated_lines', '_truncation_rows',
             '_quarantine_lines', '_external_tally', '_lane_activity'}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in names:
            for handler in (item for item in ast.walk(node) if isinstance(item, ast.ExceptHandler)):
                if not (handler.type is None or isinstance(handler.type, ast.Name) and handler.type.id == 'Exception'):
                    continue
                assert any(isinstance(item, ast.Raise) or
                           isinstance(item, ast.Call) and isinstance(item.func, ast.Name)
                           and item.func.id == 'ReceiptSectionUnavailable'
                           for item in ast.walk(handler)), node.name
                for statement in ast.walk(handler):
                    if isinstance(statement, ast.Return):
                        assert not (statement.value is None or isinstance(statement.value, (ast.List, ast.Dict))
                                    or isinstance(statement.value, ast.Constant) and statement.value.value is None), node.name



def test_receipt_cache_nested_missing_files_are_unavailable():
    with TemporaryDirectory() as directory:
        cache = Path(directory) / TEST_AGGREGATE_CACHE_NAME
        cache.write_text('{}')
        missing = Path(directory) / 'nested'
        error = FileNotFoundError(2, 'nested read failed', str(missing))
        with patch.object(tally, '_receipt_aggregate_cache_path', return_value=cache), \
             patch.object(Path, 'read_text', side_effect=error):
            for reader in (tally._receipt_est_records, tally._remote_tally):
                result = reader()
                assert isinstance(result, output.ReceiptSectionUnavailable)
                assert 'nested read failed' in result.reason

if __name__ == '__main__':
    test_receipt_cache_nested_missing_files_are_unavailable()
    test_remote_stamp_creates_missing_aggregate_cache()
    test_estimate_nested_missing_file_is_unavailable()
    test_receipt_cache_stamp_failures_propagate()
    test_receipt_remote_stamp_does_not_replace_unreadable_cache()
    test_receipt_input_cache_failure_is_not_empty_data()
    test_receipt_remote_read_failure_is_excluded_from_totals()
    test_receipt_estimate_cache_missing_is_empty_and_corrupt_is_unavailable()
    test_receipt_truncation_remedy_read_errors_propagate()
    test_receipt_stale_caption_read_failures_are_unavailable()
    test_receipt_invalid_subscription_configuration_refuses_fallback()
    test_receipt_routed_lane_missing_cache_is_empty_but_corrupt_is_unavailable()
    test_receipt_tally_reader_failure_values()
    test_receipt_tally_unavailable_is_rendered()
    test_receipt_each_tail_failure_is_independent()
    test_receipt_json_reports_unavailable_external_amount()
    test_receipt_tally_catches_cannot_return_empty_standins()
    print('receipt tally reader failure values: passed')
