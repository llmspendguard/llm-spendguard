"""Retired-model preflight reports the sourced successor and both price cards offline."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='sg-test-retired-successor-preflight-')
import sys

from _script_checks import record_script_check
from spendguard.manage.admission import model_preflight as retired_preflight
from spendguard.generate.execution import vendor_call as retired_vendor_call
from spendguard import pricing as retired_pricing

RETIRED_ID = "example-retired"
SAME_TARGET = "example-same"
OTHER_TARGET = "example-other"
INPUT_RATE = 1.25
OUTPUT_RATE = 2.5
TARGET_INPUT_RATE = 3.75
TARGET_OUTPUT_RATE = 4.5
SUCCESSOR_DATE = "2026-12-11"


def retired_successor_example_record(target, identity, priced):
    return {"id": RETIRED_ID, "provider": "example", "retired_alias_of": target if identity else None,
            "successor": {"id": target, "decided": SUCCESSOR_DATE, "basis": "test evidence"},
            "price": {"in_": INPUT_RATE, "out": OUTPUT_RATE}}, {"id": target, "provider": "example",
            "price": {"in_": TARGET_INPUT_RATE, "out": TARGET_OUTPUT_RATE} if priced else None}


failures = []
original_record = retired_preflight.model_record
original_served = retired_vendor_call.served_check
original_cost = retired_pricing.realtime_cost
try:
    retired_vendor_call.served_check = lambda provider, model: "stale"
    retired_pricing.realtime_cost = lambda model, in_tok, out_tok: 1
    for target, identity, priced in ((SAME_TARGET, True, True), (OTHER_TARGET, False, False)):
        old, new = retired_successor_example_record(target, identity, priced)
        records = {RETIRED_ID: old, target: new}
        retired_preflight.model_record = records.get
        row = retired_preflight.preflight_models([f"example:{RETIRED_ID}"], correct=False)[0]
        rendered = retired_preflight.format_preflight([row])
        record_script_check(failures, "successor named", target in rendered)
        record_script_check(failures, "identity explicitly disclosed", ("same model" if identity else "different model") in rendered)
        record_script_check(failures, "historical input and output rates shown", str(INPUT_RATE) in rendered and str(OUTPUT_RATE) in rendered)
        record_script_check(failures, "successor input and output rates shown", not priced or
                            (str(TARGET_INPUT_RATE) in rendered and str(TARGET_OUTPUT_RATE) in rendered))
        record_script_check(failures, "unpriced successor is explicit", priced or "unpriced" in rendered.lower())
    old, new = retired_successor_example_record(OTHER_TARGET, False, True)
    new['price_error'] = 'disputed: LiteLLM versus OpenRouter'
    retired_preflight.model_record = {RETIRED_ID: old, OTHER_TARGET: new}.get
    rendered = retired_preflight.format_preflight(retired_preflight.preflight_models([f'example:{RETIRED_ID}'], correct=False))
    record_script_check(failures, 'successor price dispute disclosed', all(word in rendered for word in ('disputed', 'LiteLLM', 'OpenRouter')))
    rendered = retired_preflight.format_preflight(retired_preflight.preflight_models([f'example:{OTHER_TARGET}'], correct=False))
    record_script_check(failures, 'direct price dispute disclosed', all(word in rendered for word in ('disputed', 'LiteLLM', 'OpenRouter')))
finally:
    retired_preflight.model_record = original_record
    retired_vendor_call.served_check = original_served
    retired_pricing.realtime_cost = original_cost

print(("[OK] " if not failures else "[FAIL] ") + f"retired_successor_preflight: {len(failures)} failure(s)")
sys.exit(bool(failures))
