"""Queue admission and drain preserve the same fresh, free-only gate contract."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-queue-gate-consistency-")
from unittest import mock

from spendguard.manage.admission import bulkgate
from spendguard.manage.token_operations import lane_queue


def test_queue_gate_consistency():
    with mock.patch.object(bulkgate, 'gate_status', side_effect=lambda sig: {'fresh': sig == 'verified'}):
        lane_queue.bind_queue_intent_gate('intent', 'verified')
        assert lane_queue.queue_intent_gate_bound('intent', 'verified')
        assert not lane_queue.queue_intent_gate_bound('other-intent', 'verified')
        try:
            lane_queue.enqueue('intent', 'absent')
        except bulkgate.GateBlocked:
            pass
        else:
            raise AssertionError('missing gate was accepted')
        try:
            lane_queue.enqueue('other-intent', 'task', gate_sig='verified')
        except bulkgate.GateBlocked:
            pass
        else:
            raise AssertionError('signature for a different intent was accepted')
        row_id = lane_queue.enqueue('intent', 'valid', gate_sig='verified')
        with lane_queue._queue_op() as connection:
            connection.execute("INSERT INTO lane_queue(intent, task, state, attempts, max_attempts, created_ts) "
                               "VALUES (?, ?, 'pending', 0, 3, ?)", ('intent', 'legacy', lane_queue._iso(lane_queue._utcnow())))
            connection.commit()
        captured = []
        def run_free(tasks, intent, **kwargs):
            captured.append((tasks, kwargs))
            assert kwargs['refuse_billed'] is True
            assert kwargs['on_miss'] == 'error'
            assert kwargs['gate_sig'] == 'verified'
            return [{'text': 'ok', 'lane': 'plan'} for task in tasks]
        with mock.patch.object(lane_queue.routing_accessors, 'resolve_bulk_delegate', side_effect=run_free), \
             mock.patch.object(lane_queue, '_qcfg', side_effect=lambda name, default: 0 if name in ('queue_planner_tick', 'queue_planner_poll') else default):
            result = lane_queue.drain(batch=10, idle_rounds=1, idle_sleep=0, max_iters=5)
        assert result['done'] == 1 and result['gate_blocked'] == 1, result
        assert captured[0][0] == ['valid']
        with lane_queue._queue_op() as connection:
            states = dict(connection.execute('SELECT task,state FROM lane_queue'))
        assert states == {'valid': 'done', 'legacy': 'gate_blocked'}, states
        assert lane_queue.queue_gate_blocked_summary()[0]['count'] == 1
        # An unsigned row is a direct call's record, so re-authorizing the intent never makes it runnable.
        assert lane_queue.reauthorize_queue_intent('intent', 'verified') == 0
        with lane_queue._queue_op() as connection:
            assert connection.execute("SELECT state,gate_sig FROM lane_queue WHERE task='legacy'").fetchone() == ('gate_blocked', None)
        assert row_id


if __name__ == '__main__':
    test_queue_gate_consistency()
    with lane_queue._queue_op() as connection:
        connection.execute('DELETE FROM lane_queue')
        connection.commit()
    realtime_id = lane_queue.record_open('realtime-bookkeeping', 'in-flight')
    assert realtime_id
    with lane_queue._queue_op() as connection:
        connection.execute("UPDATE lane_queue SET lease_until=? WHERE id=?", ('1970-01-01', realtime_id))
        connection.commit()
    with mock.patch.object(lane_queue.routing_accessors, 'resolve_bulk_delegate',
                           side_effect=AssertionError('ungated realtime work reached the drainer')), \
         mock.patch.object(lane_queue, '_qcfg', side_effect=lambda name, default: 0 if name in ('queue_planner_tick', 'queue_planner_poll') else default):
        lane_queue.drain(batch=10, idle_rounds=1, idle_sleep=0, max_iters=5)
    with lane_queue._queue_op() as connection:
        assert connection.execute('SELECT state FROM lane_queue WHERE id=?', (realtime_id,)).fetchone()[0] == 'failed'
    print('queue gate consistency: PASS')
