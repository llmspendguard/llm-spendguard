"""Offline proof that explicit billed refusal cannot be overridden by routing options."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-bulk-absolute-billing-refusal-")
import os
import tempfile

os.environ['SPENDGUARD_HOME'] = tempfile.mkdtemp(prefix='sg-absolute-refusal-')
os.environ['SPENDGUARD_TEST_ISOLATED'] = '1'
os.environ['SPENDGUARD_NO_AUTOINSTALL'] = '1'

from spendguard import adapters, lane_balance  # noqa: E402
from spendguard.analyze import measurement  # noqa: E402
from spendguard.manage.admission import admission_accessors  # noqa: E402

RAW_OUTPUT_BUDGET = 64
provider = next(iter(adapters.PROVIDERS))
model = f'{provider}:{provider}'
measurement.record_decision = lambda **kwargs: None
adapters.config.api_key = lambda *_: None

failures = []
try:
    adapters._call_once(model, 'task', max_tokens=RAW_OUTPUT_BUDGET,
                        _skip_lane=True, no_metered_fallback=True,
                        allow_metered_fallback=True)
except admission_accessors.resolve_deliberate_stop_types():
    print('[OK] raw metered route refused before credentials')
else:
    failures.append('raw metered route bypassed explicit refusal')
    print('[FAIL] raw metered route bypassed explicit refusal')

input_error = admission_accessors.resolve_lane_bulk_input_error()
lane_balance._bulk_arms = lambda *args, **kwargs: []
for options in ({'metered_only': True, 'model_for': lambda task: None},
                {'on_miss': 'api'}, {'on_miss': 'batch'}, {'strategy': 'auto'}):
    try:
        lane_balance.bulk_delegate(['task'], 'refusal-test', refuse_billed=True, force=True, **options)
    except input_error:
        print(f'[OK] contradictory bulk options refused: {options}')
    else:
        failures.append(f'contradictory bulk options accepted: {options}')
        print(f'[FAIL] contradictory bulk options accepted: {options}')

if failures:
    raise SystemExit(1)
