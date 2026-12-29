from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-lane-case-proof-")
import io
import json
import os
import urllib.error
from unittest.mock import patch
from spendguard.generate.execution import codex_exec, execution_accessors, zai_exec
from spendguard.manage.token_operations import token_operations_accessors
from test_lane_failure_decision_grid import observe_lane_failure_cell


def test_individual_executor_failure_record():
    executor = os.environ.get('SG_CASE_EXECUTOR', 'codex')
    case = os.environ.get('SG_CASE_KIND', 'rate')
    message = 'evidence ' * 100
    prompt = 'large prompt ' * 10000 if case == 'large' else 'prompt'
    def run_case():
        if executor == 'codex':
            envelopes = {'rate': {'provider_error': {'status': 429}},
                         'rate_after': {'provider_error': {'status': 429}, 'retry_after_s': 9},
                         'large': {'provider_error': {'status': 413}},
                         'model': {'provider_error': {'error': {'code': 'model_not_found'}}}}
            with patch.object(codex_exec, '_daemon_enabled', return_value=True), patch.object(
                    token_operations_accessors, 'resolve_run_warm', return_value={'error': message, **envelopes[case]}):
                return codex_exec._run_prompt_in_cwd(prompt)
        status = {'rate':429, 'rate_after':429, 'large':413, 'model':404}[case]
        payload = json.dumps({'error': {'code': 'model_not_found', 'message': message}}) if case == 'model' else message
        headers = {'Retry-After':'9'} if case == 'rate_after' else {}
        error = urllib.error.HTTPError(None, status, 'failed', headers, io.BytesIO(payload.encode()))
        with patch.object(zai_exec, '_key', return_value=os.urandom(16).hex()), patch.object(
                zai_exec, '_ZAI_MAX_REFUSAL_RETRIES', 0), patch.object(
                execution_accessors, 'admit_prepared_provider_call', side_effect=error):
            return zai_exec.run_prompt(prompt, max_tokens=16)
    observed = observe_lane_failure_cell(refuse_billed=True, executor_result=run_case,
        queue_deadline='zero', retry_backoff='zero', include_call_records=True)
    rows = [r for r in observed['call_records'] if r.get('outcome') == 'lane_failure']
    assert rows, 'failed lane attempt must be persisted'
    expected = {'rate':'rate_limited', 'rate_after':'rate_limited', 'large':'payload_too_large', 'model':'model_not_served'}[case]
    assert rows[0]['disposition_reason'] == expected
    result = json.loads(rows[0]['provider_error'])['result']
    assert message in result['error']
    if case == 'rate_after':
        assert result['retry_after_s'] == 9


if __name__ == '__main__':
    for executor in (os.environ.get('SG_CASE_EXECUTOR'),) if os.environ.get('SG_CASE_EXECUTOR') else ('codex', 'zai'):
        for case in (os.environ.get('SG_CASE_KIND'),) if os.environ.get('SG_CASE_KIND') else ('rate', 'rate_after', 'model', 'large'):
            with patch.dict(os.environ, SG_CASE_EXECUTOR=executor, SG_CASE_KIND=case):
                test_individual_executor_failure_record()
