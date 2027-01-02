"""Completed unknown-price usage enforces every real-door budget without becoming billed money."""
from _pytest_fixture_bridge import align_test_startup_home
align_test_startup_home(prefix="sg-completed-estimates-")
import spendguard
import contextlib, datetime, json, os, socket, subprocess, sys
from types import SimpleNamespace
from unittest.mock import patch
import httpx, openai
from spendguard.generate.execution import adapters, vendor_call
from spendguard.store.reference_data import pricing
from spendguard.store.configuration import config
from spendguard.store.configuration import config_store
from spendguard.generate.spend_capture import realtime_spend_recorder as recorder
from spendguard.manage.admission import gate
from spendguard.manage.admission import budget, budget_unpriced


def completed_estimate_budget_scope(scope, *, locked=False):
    MODEL = os.environ.get('PROOF_MODEL', 'gpt-6-luna')
    PROMPT = os.environ.get('PROOF_PROMPT', 'offline unknown-price cap settlement proof')
    INTENT = ('spendguard:' if scope == 'meta' else '') + 'offline-money-' + scope
    if locked:
        INTENT += ':locked'
    if scope == 'intent-family':
        INTENT += ':phase'
    REPEATS = int(os.environ.get('PROOF_REPEATS', '3'))
    FAKE_KEY = INTENT
    OUTPUT_LIMIT_FRACTION = float(os.environ.get('PROOF_OUTPUT_LIMIT_FRACTION', '0.75'))
    UNCAPPED = os.environ.get('PROOF_UNCAPPED') == '1'
    CAP_SCOPE = scope
    CAP_MULTIPLIER = float(os.environ.get('PROOF_CAP_MULTIPLIER', '1.5'))
    FAMILY = os.environ.get('PROOF_INTENT_FAMILY', INTENT.split(':')[0]+':*')
    baseline = recorder.realtime_spend_total() if scope == 'process' else (
        budget.spent_month() if scope.endswith('monthly') else (
            budget.meta_spent_today() if scope == 'meta' else (
                budget.spent_today() if scope.endswith('daily') else 0)))
    scoped_caps=contextlib.ExitStack()
    if locked:
        class CompletedEstimateHistoricalClock(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2020, 1, 1, tzinfo=datetime.timezone.utc)
        scoped_caps.enter_context(patch.object(budget, 'datetime', SimpleNamespace(
            datetime=CompletedEstimateHistoricalClock, timezone=datetime.timezone)))
    sent=[]
    prechecks=[]
    reported_usage={}
    observed_usage_estimates=[]
    cap=[None]
    def reply(request):
        body=json.loads(request.content); sent.append(body)
        observed_usage_estimates.append(pricing.estimated_model_token_cost(
            MODEL,'openai',reported_usage['input'],reported_usage['output'])[0])
        return httpx.Response(200,json={'id':INTENT,'object':'chat.completion','created':0,'model':MODEL,
          'choices':[{'index':0,'message':{'role':'assistant','content':PROMPT},'finish_reason':'stop'}],
          'usage':{'prompt_tokens':reported_usage['input'],'completion_tokens':reported_usage['output']}})
    client=openai.OpenAI(api_key=FAKE_KEY,http_client=httpx.Client(transport=httpx.MockTransport(reply)))
    original=pricing.realtime_cost
    original_price=pricing.price
    def unknown_price(model,*args,**kwargs):
        if model.split(':')[-1] == MODEL: raise pricing.PriceUnknownError(MODEL)
        return original_price(model,*args,**kwargs)
    def unknown(model,*args,**kwargs):
        if model.split(':')[-1] == MODEL: raise pricing.PriceUnknownError(MODEL)
        return original(model,*args,**kwargs)
    original_precheck=gate._rt_precheck
    def capture_precheck(provider,model,in_tok,out_tok):
        estimate,basis=pricing.estimated_model_token_cost(model,provider,in_tok,out_tok)
        reported_usage.update(input=in_tok,output=int(out_tok*OUTPUT_LIMIT_FRACTION))
        usage_estimate,_=pricing.estimated_model_token_cost(model,provider,reported_usage['input'],reported_usage['output'])
        prechecks.append({'input':in_tok,'output':out_tok,'estimate':estimate,'basis':basis,
            'actual_usage_input':reported_usage['input'],'actual_usage_output':reported_usage['output'],
            'actual_usage_estimate':usage_estimate})
        if cap[0] is None:
            cap[0]=baseline + estimate * CAP_MULTIPLIER
            if CAP_SCOPE == 'intent':
                os.environ['GATE_INTENT_CAP_'+''.join(char if char.isalnum() else '_' for char in INTENT).upper()]=str(cap[0])
            if CAP_SCOPE in ('scoped-intent','scoped-phases'):
                scoped_caps.enter_context(config.scoped_intent_cap((INTENT,INTENT+':phase') if CAP_SCOPE == 'scoped-phases' else INTENT,cap[0]))
        return original_precheck(provider,model,in_tok,out_tok)
    original_cfg_get=config_store._cfg_get
    def proof_cfg_get(section,key,default=None):
        if CAP_SCOPE == 'intent-family' and section == 'caps' and key == 'intent_caps':
            return {FAMILY:cap[0]} if cap[0] is not None else {}
        return original_cfg_get(section,key,default)
    with scoped_caps, patch.object(socket.socket,'connect',side_effect=AssertionError('network forbidden')), patch.object(config,'api_key',return_value=FAKE_KEY), patch.object(config,'budget_backend',return_value='sqlite'), patch.object(adapters,'_executor',return_value='api'), patch.object(vendor_call,'served_check',return_value='served'), patch.object(openai,'OpenAI',return_value=client), patch.object(pricing,'realtime_cost',side_effect=unknown), patch.object(pricing,'price',side_effect=unknown_price), patch.object(gate,'_rt_precheck',side_effect=capture_precheck), patch.object(gate,'_rt_budget',side_effect=lambda:cap[0] if CAP_SCOPE == 'process' else float('inf')), patch.object(config,'daily_cap',side_effect=lambda:cap[0] if CAP_SCOPE == 'total-daily' else None), patch.object(config,'monthly_cap',side_effect=lambda:cap[0] if CAP_SCOPE == 'total-monthly' else None), patch.object(config,'class_cap',side_effect=lambda kind,period:cap[0] if CAP_SCOPE == kind+'-'+period else None), patch.object(config,'meta_cap',side_effect=lambda:cap[0] if scope == 'meta' else float('inf')), patch.object(config_store,'_cfg_get',side_effect=proof_cfg_get):
        results=[]
        for index in range(REPEATS):
            try:
                result=adapters.call('openai:'+MODEL,PROMPT,intent=INTENT,retries=0,_coalesce_eligible=False)
                results.append({'error':result.get('error'),'cost':result.get('cost'),'text':result.get('text')})
            except Exception as error: results.append({'raised':type(error).__name__,'error':str(error)})
        summary={'cap_scope':CAP_SCOPE,'configured_cap':cap[0],'prechecks':prechecks,'rt_budget':gate._rt_budget(),'sent':len(sent),
            'wire_output_limits':[{key:value for key,value in request.items() if key in ('max_tokens','max_completion_tokens')} for request in sent],
            'cumulative_usage_estimate':sum(observed_usage_estimates),
            'recorded_process_spend':recorder.realtime_spend_total(),'results':results}

    assert len(sent) == 1, summary
    assert summary['results'][1].get('error') or summary['results'][1].get('raised'), summary
    from spendguard.store.spend_search.ledger_read_accessors import resolve__ledger_read_connection
    with resolve__ledger_read_connection(path=budget._ledger().db_path) as connection:
        rows = connection.execute("SELECT id,api_estimate_usd,billed,price_basis FROM spend_events WHERE intent=? AND cost_basis=?", (INTENT, "price_estimate")).fetchall()
    assert len(rows) == 1 and float(rows[0][1]) > 0 and not rows[0][2] and rows[0][3], (list(map(tuple, rows)), budget._ledger().rollup())
    from spendguard.store.money_ledger.ledger import SpendLedger
    reopened = SpendLedger()
    assert float(reopened.get(rows[0][0])['api_estimate_usd']) == observed_usage_estimates[0]
    from spendguard.store.call_corpus import calls
    assert abs(calls.intent_spend(INTENT) - observed_usage_estimates[0]) < 1e-9
    if scope == 'intent':
        restored = subprocess.run([sys.executable, '-c',
            'import sys; from spendguard.store.call_corpus.calls import intent_spend; print(intent_spend(sys.argv[1]))',
            INTENT], check=True, capture_output=True, text=True)
        assert abs(float(restored.stdout.strip()) - observed_usage_estimates[0]) < 1e-9, restored.stdout
    ledger = budget._ledger()
    if locked:
        ledger.lock_period(reopened.get(rows[0][0])['period'], actor='offline-proof')
    plan = budget_unpriced.reprice_unpriced(MODEL, apply=True)
    assert plan and all(row['method'] != 'skip' for row in plan), plan
    revised = budget._ledger().get(rows[0][0])
    if locked:
        computed = float(ledger.budget_effective_event_amount(rows[0][0]))
        def recorded_events():
            with resolve__ledger_read_connection(path=ledger.db_path) as connection:
                return connection.execute("SELECT COUNT(*) FROM spend_events").fetchone()[0]
        events = recorded_events()
        budget_unpriced.reprice_unpriced(MODEL, apply=True)
        assert float(ledger.budget_effective_event_amount(rows[0][0])) == computed
        assert recorded_events() == events, 'repricing to the same amount must not add a correction'
        billed = computed / CAP_MULTIPLIER
        ledger.adjust(rows[0][0], {'realtime_usd': str(billed), 'cost_basis': 'billed'},
                      actor='offline-proof', reason='provider bill replaces computed price')
        assert abs(float(ledger.budget_effective_event_amount(rows[0][0])) - billed) < 1e-9
        assert abs(calls.intent_spend(INTENT) - billed) < 1e-9
        assert abs(recorder.realtime_spend_total() - baseline - billed) < 1e-9
        assert float(SpendLedger().budget_effective_event_amount(rows[0][0])) == float(ledger.budget_effective_event_amount(rows[0][0]))
        budget_unpriced.reprice_unpriced(MODEL, apply=True)
        assert abs(float(ledger.budget_effective_event_amount(rows[0][0])) - billed) < 1e-9
        return
    if scope == 'process':
        assert abs(recorder.realtime_spend_total() - baseline - float(revised['realtime_usd'])) < 1e-9
    money_column = 'realtime_usd'
    assert not float(revised['api_estimate_usd']) and float(revised[money_column]) > 0, revised
    assert abs(calls.intent_spend(INTENT) - float(revised[money_column])) < 1e-9
    billed_amount = float(revised[money_column]) / CAP_MULTIPLIER
    budget._ledger().update(rows[0][0], {money_column: str(billed_amount), 'cost_basis': 'billed'},
                            actor='offline-proof', reason='provider bill replaces the rate estimate')
    assert abs(calls.intent_spend(INTENT) - billed_amount) < 1e-9
    if scope == 'process':
        assert abs(recorder.realtime_spend_total() - baseline - billed_amount) < 1e-9


def test_finished_price_estimate_counts_for_process():
    completed_estimate_budget_scope('process')


def test_finished_price_estimate_counts_for_total_daily():
    completed_estimate_budget_scope('total-daily')


def test_finished_price_estimate_counts_for_total_monthly():
    completed_estimate_budget_scope('total-monthly')


def test_finished_price_estimate_counts_for_llm_daily():
    completed_estimate_budget_scope('llm-daily')


def test_finished_price_estimate_counts_for_llm_monthly():
    completed_estimate_budget_scope('llm-monthly')


def test_finished_price_estimate_counts_for_meta():
    completed_estimate_budget_scope('meta')


def test_finished_price_estimate_counts_for_intent():
    completed_estimate_budget_scope('intent')


def test_finished_price_estimate_counts_for_scoped_intent():
    completed_estimate_budget_scope('scoped-intent')


def test_finished_price_estimate_counts_for_scoped_phases():
    completed_estimate_budget_scope('scoped-phases')


def test_finished_price_estimate_counts_for_intent_family():
    completed_estimate_budget_scope('intent-family')


def test_locked_repricing_then_bill_replaces_effective_finished_amount():
    completed_estimate_budget_scope('process', locked=True)


if __name__ == "__main__":
    gate.install(register_interpreter=False)
    spendguard.require()
    test_finished_price_estimate_counts_for_process()
    test_finished_price_estimate_counts_for_total_daily()
    test_finished_price_estimate_counts_for_total_monthly()
    test_finished_price_estimate_counts_for_llm_daily()
    test_finished_price_estimate_counts_for_llm_monthly()
    test_finished_price_estimate_counts_for_meta()
    test_finished_price_estimate_counts_for_intent()
    test_finished_price_estimate_counts_for_scoped_intent()
    test_finished_price_estimate_counts_for_scoped_phases()
    test_finished_price_estimate_counts_for_intent_family()
    test_locked_repricing_then_bill_replaces_effective_finished_amount()
