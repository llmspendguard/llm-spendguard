"""Corrupt quota evidence refuses while an absent ledger remains unmeasured."""
import pathlib
import tempfile
from unittest.mock import patch
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix=__name__)
from spendguard import config
from spendguard.analyze.treasury import lane_quota_cost
from spendguard.store.spend_search.ledger_read_contracts import LedgerReadError

QUOTA_JUNK = b'deliberately invalid sqlite database for negative control'
QUOTA_INTENT = 'corrupt-quota-evidence'
QUOTA_LANE = 'isolated-test-lane'
QUOTA_TOKENS = 100
QUOTA_SAMPLES = 5
QUOTA_CALLS = 1
QUOTA_PATH = 'ledger.sqlite'
QUOTA_COST = {QUOTA_LANE: {'tokens_per_call': QUOTA_TOKENS, 'samples': QUOTA_SAMPLES, 'basis': 'measured'}}


def corrupt_ledger_without_cached_maxima_raises():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        path = pathlib.Path(directory) / QUOTA_PATH
        path.write_bytes(QUOTA_JUNK)
        with patch.object(config, 'db_path', return_value=path):
            try:
                lane_quota_cost.measured_lane_token_cost(QUOTA_INTENT)
            except LedgerReadError:
                return
            raise AssertionError('corrupt ledger without snapshot did not raise')


def corrupt_ledger_with_cached_maxima_degrades_and_preflight_refuses():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        path = pathlib.Path(directory) / QUOTA_PATH
        path.write_bytes(QUOTA_JUNK)
        with patch.object(config, 'db_path', return_value=path):
            lane_quota_cost._write_authoritative_lane_cost_maxima(QUOTA_INTENT, QUOTA_COST)
            costs = lane_quota_cost.measured_lane_token_cost(QUOTA_INTENT)
            assert isinstance(costs, lane_quota_cost.DegradedLaneTokenCostSnapshot) and costs
            try:
                lane_quota_cost.quota_preflight({QUOTA_LANE: QUOTA_CALLS}, token_costs=costs, headroom_rows=[])
            except lane_quota_cost.PlanQuotaRefusal:
                return
            raise AssertionError('degraded quota evidence did not refuse')


def absent_ledger_is_unmeasured():
    with tempfile.TemporaryDirectory(dir=config.HOME) as directory:
        with patch.object(config, 'db_path', return_value=pathlib.Path(directory) / QUOTA_PATH):
            assert lane_quota_cost.measured_lane_token_cost(QUOTA_INTENT) == {}


if __name__ == '__main__':
    failures = []
    for case in (corrupt_ledger_without_cached_maxima_raises,
                 corrupt_ledger_with_cached_maxima_degrades_and_preflight_refuses, absent_ledger_is_unmeasured):
        try:
            case()
        except Exception as error:
            failures.append(case.__name__)
            print(f'[FAIL] {case.__name__}: {type(error).__name__}: {error}', flush=True)
        else:
            print(f'[OK] {case.__name__}', flush=True)
    raise SystemExit(bool(failures))
