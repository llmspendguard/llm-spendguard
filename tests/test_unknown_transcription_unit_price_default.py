"""Offline admission and recording proof for the unknown transcription unit price."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='test-unknown-transcription-unit-price-default-')
from _intent_cap_recording_off_proof_harness import INTENT, LARGE_CAP_MULTIPLIER, proof_run_scenario

if __name__ == '__main__':
    failures = []
    for mode in ('capped', 'intent_cap', 'family_cap', 'labelled_uncapped', 'recorded_uncapped', 'unlabelled_uncapped', 'allow'):
        try:
            intent = None if mode == 'unlabelled_uncapped' else INTENT
            scenario = {'sequence': [('unknown_unit_surface', intent)], 'backend': 'default', 'recording': mode == 'recorded_uncapped', 'unit_surface': 'transcription'}
            if mode in ('capped', 'allow'):
                scenario.update(cap=LARGE_CAP_MULTIPLIER, cap_source='scoped')
            if mode in ('intent_cap', 'family_cap'):
                scenario.update(cap=LARGE_CAP_MULTIPLIER, cap_source='config' if mode == 'intent_cap' else 'family')
            if mode == 'allow':
                scenario['allow'] = True
            result = proof_run_scenario(scenario)
            outcome = result['outcomes'][0]
            if mode in ('capped', 'intent_cap', 'family_cap'):
                assert outcome['outcome'].startswith('other:SpendGateRefused:'), outcome
                assert 'unit price' in outcome['outcome'] and outcome['request_count'] == 0, outcome
                assert not result['rows'], result['rows']
            else:
                assert outcome['outcome'] == 'admitted' and outcome['request_count'] == 1, outcome
                assert all(row[1] != 0 for row in result['rows']), result['rows']
            print('PASS ' + mode, flush=True)
        except Exception as error:
            failures.append(mode)
            print('FAIL ' + mode + ' ' + repr(error), flush=True)
    print('CASES %d PASSED %d FAILED %d' % (7, 7 - len(failures), len(failures)), flush=True)
    raise SystemExit(bool(failures))
