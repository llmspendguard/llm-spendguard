"""Offline proof of missing calls-table intent budget semantics: other_ledger_events."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='test-intent-budget-missing-calls-other-ledger-events-default-')
from _missing_calls_table_intent_budget_proof_harness import missing_calls_main

if __name__ == '__main__':
    raise SystemExit(missing_calls_main('R', 'default', ('adapter400', 'unlabelled_realtime', 'unlabelled_batch', 'unlabelled_anthropic_batch', 'violation', 'deadletter')))
