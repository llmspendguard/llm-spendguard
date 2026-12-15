"""Savings aggregates must consume every group even when groups exceed the read cap."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-savings-group-stream-complete-")
import os
import tempfile
from unittest.mock import patch

os.environ['SPENDGUARD_HOME'] = tempfile.mkdtemp(prefix='sg-savings-groups-')
os.environ.setdefault('SPENDGUARD_TEST_ISOLATED', '1')
os.environ.setdefault('SPENDGUARD_NO_AUTOINSTALL', '1')

from spendguard import guard  # noqa: E402
from spendguard.store.spend_search import ledger_read, ledger_read_accessors  # noqa: E402


def verify_savings_group_stream_complete():
    db = guard._savings_db()
    sql = 'INSERT INTO savings (ts, day, project, source, amount, cv) VALUES (?, ?, ?, ?, ?, ?)'
    row = ('2026-01-01T00:00:00', '2026-01-01', 'project', 'sample', 1.0, 0.3)
    db.executemany(sql, [row, row])
    db.commit()
    builders = (guard.by_dims_guarded, guard.saved_since)
    expected = [builder() for builder in builders]
    with patch.object(ledger_read_accessors, 'resolve_stream_ledger_sql',
                      ledger_read_accessors.resolve_read_ledger_sql):
        assert [builder() for builder in builders] == expected
    print('small savings ledger: both aggregates exactly match capped grouped reads')

    db.executemany(sql, ((row[0], row[1], row[2], f'source-{i}', row[4], row[5])
                         for i in range(ledger_read.DEFAULT_LEDGER_READ_ROW_CAP + 1)))
    db.commit()
    count, amount, sources = db.execute('SELECT COUNT(*), SUM(amount), COUNT(DISTINCT source) FROM savings').fetchone()
    grouped, saved = (builder() for builder in builders)
    assert len(grouped) == sources and sum(group['n'] for group in grouped) == count
    assert sum(group['k1'] for group in grouped) == amount
    assert len(saved['by_source']) == sources and saved['total'] == amount
    print('above cap: both savings aggregates match independent SQL count and sum')
    with patch.object(ledger_read_accessors, 'resolve_stream_ledger_sql',
                      ledger_read_accessors.resolve_read_ledger_sql):
        for builder in builders:
            try:
                builder()
            except ledger_read.LedgerReadTooLarge:
                print(f'mutation {builder.__name__}: old capped grouped read fails as expected')
            else:
                raise AssertionError(f'{builder.__name__} survived capped-reader mutation')


if __name__ == '__main__':
    verify_savings_group_stream_complete()
    print('savings group stream complete: PASS')
