"""CLI status reflects decided refusals, unknowns, and blocked recovery."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-home-reclaim-exit-status-")

from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

from spendguard.platform import home_reclaim


def reclaim_cli_exit_status_proof():
    category = {'held_bytes': 8, 'eligible_bytes': 8, 'refused_bytes': 0, 'deleted': 1, 'reasons': {}, 'could_not_evaluate': 0}
    report = {'categories': {'units': category}, 'allocated_bytes_of_removed_files': 8,
              'failures': [], 'refusals': [], 'restore_blocked': 0,
              'total_count': 1, 'total_bytes': 8, 'filesystem_free_space_change_bytes': 0,
              'free_space_discrepancy': False, 'registrations_pruned': []}
    def run(apply):
        output = StringIO()
        with patch.object(home_reclaim, 'reclaim_home_artifacts', return_value=report), redirect_stdout(output):
            status = home_reclaim.run_home_reclaim_cli(apply=apply)
        first = output.getvalue().splitlines()[0]
        assert first.startswith('removed 1 item(s), allocated bytes of removed files 8; refused '), first
        assert 'could not evaluate' in first, first
        return status
    assert run(True) == 0
    category['reasons'] = {'too recent': 1}
    report['refusals'] = [{'path': 'unit', 'reason': 'too recent'}]
    assert run(True) == 0
    output = StringIO()
    with patch.object(home_reclaim, 'reclaim_home_artifacts', return_value=report), redirect_stdout(output):
        assert home_reclaim.run_home_reclaim_cli(apply=True) == 0
    assert 'REFUSED unit: too recent' in output.getvalue()
    category['could_not_evaluate'] = 1
    assert run(True) != 0
    category['could_not_evaluate'] = 0
    report['failures'] = [{'path': 'unit', 'reason': 'removal failed'}]
    assert run(True) != 0
    report['failures'] = []
    report['restore_blocked'] = 1
    assert run(True) != 0
    assert run(False) == 0


if __name__ == '__main__':
    reclaim_cli_exit_status_proof()
    print('OK test_home_reclaim_exit_status')
