"""Accepted batches retain their IDs when the calls row cannot be written."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='test-accepted-batch-calls-gap-default-')
from _intent_cap_recording_off_proof_harness import INTENT, proof_run_scenario

if __name__ == '__main__':
    failures = []
    cases = [(entrypoint, context_only, False) for entrypoint in ('guarded_submit', 'submit_chat_tasks', 'submit_message_batch') for context_only in (False, True)] + [('guarded_submit', False, True)]
    for entrypoint, context_only, marker_dropped in cases:
        try:
            result = proof_run_scenario({'sequence': [('accepted_batch_calls_gap', INTENT)], 'backend': 'default', 'recording': False, 'batch_calls_failure': True, 'entrypoint': entrypoint, 'context_only': context_only, 'marker_dropped': marker_dropped})
            outcome = result['outcomes'][0]
            returned = outcome['refusal_result']
            payloads = result['batch_gap_payloads']
            creates = [path for path in result['requests'] if path in ('/v1/batches', '/v1/messages/batches')]
            assert outcome['outcome'] == 'admitted', outcome
            assert returned['batch_id'], returned
            assert returned.get('marker_dropped') is True if marker_dropped else returned.get('cap_record_missing') is True, returned
            assert len(creates) == 1, creates
            assert len(payloads) == 1, payloads
            payload = payloads[0]
            assert payload['capture_gap'] and payload['batch_calls_gap'], payload
            assert payload['batch_id'] == returned['batch_id'] and payload['intent'] == INTENT, payload
            assert payload['error_class'] == 'OperationalError' and payload['error_text'] == 'injected calls write failure', payload
            gap_lines = [line for line in result['stderr'].splitlines() if 'CAPTURE GAP' in line]
            assert any(returned['batch_id'] in line and INTENT in line for line in gap_lines), result['stderr']
            print('PASS ' + entrypoint + ' context_only=' + str(context_only) + ' marker_dropped=' + str(marker_dropped), flush=True)
        except Exception as error:
            failures.append((entrypoint, context_only, marker_dropped))
            print('FAIL ' + entrypoint + ' context_only=' + str(context_only) + ' marker_dropped=' + str(marker_dropped) + ' ' + repr(error), flush=True)
    print('CASES %d PASSED %d FAILED %d' % (len(cases), len(cases) - len(failures), len(failures)), flush=True)
    raise SystemExit(bool(failures))
