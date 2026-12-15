"""Offline proof of missing calls-table intent budget semantics: existing_ledger_tables."""
from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix='test-intent-budget-missing-calls-existing-ledger-tables-default-')
from _missing_calls_table_intent_budget_proof_harness import missing_calls_main

if __name__ == '__main__':
    raise SystemExit(missing_calls_main('R', 'default'))
