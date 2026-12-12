"""Decision aggregates consume the complete ledger without changing bounded forensic reads."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-decision-aggregate-complete-stream-")
import os
import tempfile

os.environ['SPENDGUARD_HOME'] = tempfile.mkdtemp(prefix='sg-decision-complete-')
os.environ.setdefault('SPENDGUARD_TEST_ISOLATED', '1')
os.environ.setdefault('SPENDGUARD_NO_AUTOINSTALL', '1')

from spendguard import guard  # noqa: E402
from spendguard.store.spend_search import ledger_read  # noqa: E402


def verify_decision_aggregate_complete_stream():
    db = guard._decisions_db()
    columns = ('ts', 'day', 'intent', 'basis', 'requested_model', 'chosen_model',
               'counterfactual_usd', 'actual_usd', 'saved_usd', 'why', 'reason_class')
    sample = ('2026-01-01T00:00:00', '2026-01-01', 'example', 'advisor', 'source', 'target',
              2.0, 0.0, 2.0, 'plan paid-overage admission', 'paid-overage-admission')
    insert = 'INSERT INTO decisions (' + ','.join(columns) + ') VALUES (' + ','.join('?' for _ in columns) + ')'
    db.executemany(insert, [sample, sample, sample])
    db.commit()
    builders = (guard.decisions_summary, guard.decision_rollup, guard.shed_summary)
    streamed = [builder() for builder in builders]
    original = guard._stream_decision_aggregate_rows
    try:
        guard._stream_decision_aggregate_rows = guard.decisions_since
        assert [builder() for builder in builders] == streamed
    finally:
        guard._stream_decision_aggregate_rows = original
    print('small ledger: all three aggregates exactly match materialised results')

    db.executemany(insert, [sample] * (ledger_read.DEFAULT_LEDGER_READ_ROW_CAP + 1))
    db.commit()
    count, total = db.execute('SELECT COUNT(*), SUM(saved_usd) FROM decisions').fetchone()
    summary, rollup, shed = (builder() for builder in builders)
    assert summary['decisions'] == count and summary['saved_usd'] == total
    assert rollup['n'] == count and rollup['by_route'][0]['savings_usd'] == total
    assert shed['n_sheds'] == count and shed['avoided_overage_usd'] == total
    try:
        guard.decisions_since()
    except ledger_read.LedgerReadTooLarge:
        print('above cap: independent SQL totals match all aggregates; row reader refuses')
    else:
        raise AssertionError('bounded reader accepted above-cap ledger')
    try:
        guard._stream_decision_aggregate_rows = guard.decisions_since
        for builder in builders:
            try:
                builder()
            except ledger_read.LedgerReadTooLarge:
                print(f'mutation {builder.__name__}: old capped read fails as expected')
            else:
                raise AssertionError(f'{builder.__name__} survived capped-reader mutation')
    finally:
        guard._stream_decision_aggregate_rows = original


if __name__ == '__main__':
    verify_decision_aggregate_complete_stream()
    print('decision aggregate complete stream: PASS')
