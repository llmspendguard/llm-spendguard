# Capability capture: STOP list

The generated MCP capture wraps every exposed variant. The handlers below have direct `print(...)` calls that need output-stream plumbing for the capture to be removed without cross-call leakage.

Method: load the capability registry with the worktree interpreter; select variants exposed on MCP; resolve each distinct reference; parse its dedented `inspect.getsource` output as Python AST; count calls whose callee is the bare name `print`. Nested definitions in the returned source are included. Counts are syntactic sites, not runtime executions.

**70 distinct handlers; 519 direct print sites.**

| Handler | Direct print sites |
|---|---:|
| `spendguard.gate:control_gate_runtime` | 78 |
| `spendguard.cli:check_protected_lane_leaks` | 3 |
| `spendguard.report:produce_periodic_spend_report` | 7 |
| `spendguard.keys_audit:audit_provider_key_shadows` | 2 |
| `spendguard.reconcile:report` | 6 |
| `spendguard.audit:audit_repository_price_literals` | 16 |
| `spendguard.token_caps:review_output_token_caps` | 7 |
| `spendguard.estimate_literals:review_literal_token_estimates` | 6 |
| `spendguard.pricing:main` | 5 |
| `spendguard.setup:coverage` | 10 |
| `spendguard.advisor:optimize` | 7 |
| `spendguard.advisor:mine` | 6 |
| `spendguard.advisor:reconstruct_advisor_history` | 8 |
| `spendguard.review:review` | 7 |
| `spendguard.cacheaudit:audit_cache_opportunities` | 17 |
| `spendguard.cachetest:cache_test` | 18 |
| `spendguard.brief:brief` | 14 |
| `spendguard.experiment:experiment` | 15 |
| `spendguard.experiment:promote` | 5 |
| `spendguard.ledger_sync:sync` | 17 |
| `spendguard.bootstrap:bootstrap` | 14 |
| `spendguard.validate:validate` | 5 |
| `spendguard.adapters:call` | 2 |
| `spendguard.refresh:refresh_verified_catalog_prices` | 8 |
| `spendguard.calibrate:show` | 8 |
| `spendguard.calibrate:backtest` | 7 |
| `spendguard.history:reconstruct_intents` | 6 |
| `spendguard.history:enrich_graph` | 2 |
| `spendguard.history:mine_git` | 3 |
| `spendguard.conv:index_cmd` | 5 |
| `spendguard.conv:synth` | 7 |
| `spendguard.setup:show_declared_configuration` | 6 |
| `spendguard.setup:set_declared_configuration_value` | 9 |
| `spendguard.delegate_jobs:read_delegate_job` | 1 |
| `spendguard.delegate_jobs:read_delegate_job_result` | 1 |
| `spendguard.share:import_community_insights` | 2 |
| `spendguard.claudecode:show_claudecode_report` | 8 |
| `spendguard.claudecode:ingest_events` | 6 |
| `spendguard.claudecode:reconcile_billing_state` | 9 |
| `spendguard.claudecode:attribute_overage` | 3 |
| `spendguard.claudecode:ingest_invoices` | 10 |
| `spendguard.compaction:agentic_advise` | 7 |
| `spendguard.claudecode:classify` | 2 |
| `spendguard.claudecode:show_claudecode_work` | 6 |
| `spendguard.claudecode:story` | 8 |
| `spendguard.codex:show_codex_report` | 6 |
| `spendguard.codex:classify` | 2 |
| `spendguard.chat:show_chat_report` | 11 |
| `spendguard.chat:show_by_project` | 5 |
| `spendguard.chat:diagnose_connection` | 10 |
| `spendguard.chat:show_chat_adapter_status` | 6 |
| `spendguard.chat:publish_chat_org_taxonomy` | 1 |
| `spendguard.chat:discover_taxonomy` | 18 |
| `spendguard.chat:classify_chat_allocations` | 10 |
| `spendguard.chat:loop` | 2 |
| `spendguard.chat:sync` | 1 |
| `spendguard.chat:show_chat_work` | 6 |
| `spendguard.chat:story` | 9 |
| `spendguard.lanes:set_declared_lane_model` | 6 |
| `spendguard.lane_balance:delegate` | 1 |
| `spendguard.lane_balance:bulk_delegate` | 1 |
| `spendguard.lane_queue:queue_row_status` | 1 |
| `spendguard.receipt:render_intent_spend_receipt` | 5 |
| `spendguard.callio:fetch_history` | 1 |
| `spendguard.submit:submit_message_batch` | 4 |
| `spendguard.submit:guarded_submit` | 3 |
| `spendguard.capability_readiness:run_capability_selfcheck` | 1 |
| `spendguard.ledger_performance_benchmark:run_ledger_performance_benchmark` | 3 |
| `spendguard.manage.admission.model_preflight:run_metered_call_readiness` | 1 |
| `spendguard.platform.home_reclaim:run_home_reclaim_cli` | 6 |

Unresolved references (not counted):
- `spendguard.pricing:cross_check_openrouter`: `AttributeError: module 'spendguard.store.reference_data.pricing' has no attribute 'cross_check_openrouter'`

These are lower bounds on work: calls in transitive callees, dynamically dispatched functions, indirect print aliases, stream writes, and other output mechanisms are not counted. A zero direct count does not prove that a handler is silent. Nested definitions and classes can overstate sites reached by an individual invocation. Complete reachability and per-handler transitive counts remain undetermined.
