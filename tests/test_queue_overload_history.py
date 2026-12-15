"""An overload pause is durable and is not a manager failure."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-queue-overload-history-")

from unittest.mock import patch

from spendguard.manage.token_operations import lane_queue
from spendguard.interface import cli


def test_queue_overload_history_and_exit():
    with patch.object(lane_queue, 'queue_management_plan', return_value={'ready_pending': 1}), \
         patch.object(lane_queue, 'reclaim_expired_leases', return_value={}), \
         patch.object(lane_queue, 'purge', return_value={}), \
         patch.object(lane_queue, 'queue_depth', return_value={'pending': 1, 'parked': 0}), \
         patch.object(lane_queue, '_overloaded', return_value=True):
        report = lane_queue.manage_queue_tick(execute=True)
    assert report['process']['skipped'] == 'overloaded'
    history = lane_queue.read_overload_skip()
    assert history['count'] >= 1 and history['first_ts'] and history['last_ts']
    with patch('spendguard.lane_queue.manage_queue_tick', return_value=report):
        assert cli.manage_lane_queue_cli(['--execute']) == 0
    with patch('spendguard.lane_queue.manage_queue_tick', return_value={'mode': 'execute', 'error': 'failure'}):
        assert cli.manage_lane_queue_cli(['--execute']) == 1


if __name__ == '__main__':
    test_queue_overload_history_and_exit()
    print('PASS queue overload history and exit')
