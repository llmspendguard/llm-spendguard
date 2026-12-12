"""Decision aggregates consume the complete ledger without changing bounded forensic reads."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-decision-aggregate-complete-stream-")
import os
import tempfile
import time
from itertools import islice
from pathlib import Path
from unittest.mock import Mock, patch

os.environ['SPENDGUARD_HOME'] = tempfile.mkdtemp(prefix='sg-decision-complete-')
os.environ.setdefault('SPENDGUARD_TEST_ISOLATED', '1')
os.environ.setdefault('SPENDGUARD_NO_AUTOINSTALL', '1')

from spendguard import config, guard  # noqa: E402
from spendguard.store.configuration import ledger_connection  # noqa: E402
from spendguard.store.spend_search import ledger_read  # noqa: E402

CLOCK_SKEW_BEYOND_BUDGET_S = 1


def verify_decision_aggregate_complete_stream(clock):
    db = guard._decisions_db()
    assert Path(db.execute('PRAGMA database_list').fetchone()[2]).resolve() == Path(config.db_path()).resolve()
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
    clock.monotonic.return_value = (time.monotonic() - ledger_read.DEFAULT_LEDGER_READ_TIME_BUDGET_S
                                    - CLOCK_SKEW_BEYOND_BUDGET_S)
    summary, rollup, shed = (builder() for builder in builders)
    assert summary['decisions'] == count and summary['saved_usd'] == total
    assert rollup['n'] == count and rollup['by_route'][0]['savings_usd'] == total
    assert shed['n_sheds'] == count and shed['avoided_overage_usd'] == total
    try:
        guard._stream_decision_aggregate_rows = lambda *args, **kwargs: islice(
            original(*args, **kwargs), ledger_read.DEFAULT_LEDGER_READ_ROW_CAP)
        for builder, complete in zip(builders, (summary, rollup, shed)):
            assert builder() != complete, f'{builder.__name__} missed silently capped stream'
            print(f'mutation {builder.__name__}: silently capped stream differs as expected')
    finally:
        guard._stream_decision_aggregate_rows = original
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
    descriptor, ledger_name = tempfile.mkstemp(dir=os.environ['SPENDGUARD_HOME'])
    os.close(descriptor)
    ledger_path = Path(ledger_name)
    clock = Mock(wraps=time)
    clock.monotonic.return_value = time.monotonic()
    # The runner's per-file timeout still detects real hangs outside this frozen clock.
    with (patch.object(config, 'db_path', return_value=ledger_path),
          patch.object(ledger_connection, 'db_path', return_value=ledger_path),
          patch.object(ledger_connection, 'time', clock),
          patch.object(ledger_read, 'time', clock)):
        verify_decision_aggregate_complete_stream(clock)
    print('decision aggregate complete stream: PASS')
