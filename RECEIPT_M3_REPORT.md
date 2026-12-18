# Receipt round m3 audit

## Structure guard explicit handlers

- src/spendguard/analyze/spend_reporting/receipt_tally.py:158 | A cache that has never been built is absent; ledger records remain available.
- src/spendguard/analyze/spend_reporting/receipt_tally.py:259 | Only the legacy aggregate cache itself being absent means no prior stamp; other failures propagate.
- src/spendguard/analyze/spend_reporting/receipt_tally.py:622 | Only the aggregate cache itself being absent permits first-use creation; other failures propagate.
- src/spendguard/analyze/spend_reporting/receipt_tally.py:308 | A cache that has never been built has no routed records.
- src/spendguard/analyze/spend_reporting/receipt_tally.py:639 | No remote cache means no prior remote stamp.
- src/spendguard/analyze/spend_reporting/receipt_tally.py:378 | An unknown price is counted and explicitly excluded from the total.
- src/spendguard/manage/token_operations/lane_queue.py:1294 | Receipt callers enable strict mode; other queue clients retain their compatibility fallback.
- src/spendguard/manage/token_operations/lane_queue.py:1963 | A malformed timestamp is explicitly shown as an unknown age while the queue group remains visible.
- src/spendguard/manage/token_operations/lane_queue.py:226 | Corrupt historical queue evidence is retained as a named, counted audit gap.
- src/spendguard/analyze/spend_reporting/receipt_cli.py:400 | A missing optional hook settings file means there is no installed hook to upgrade.
- src/spendguard/analyze/spend_reporting/receipt_cli.py:458 | Retries with the full status-line command when the fast script cannot be installed.
- src/spendguard/analyze/spend_reporting/receipt_cli.py:359 | An invalid context percentage affects only the status-line prefix, not receipt figures, counts or sections.
- src/spendguard/analyze/spend_reporting/receipt_cli.py:502 | A missing installer host argument is command-line plumbing and cannot change receipt figures, counts or sections.
- src/spendguard/analyze/spend_reporting/receipt_cli.py:382 | Delegates to the bounded unavailable renderer for the selected output format.
- src/spendguard/analyze/spend_reporting/receipt_emit.py:154 | Retries a failed cache read by calculating a fresh tally.

## Existing test assertions

- tests/test_receipt_provenance_regressions.py:50 | aligned-strengthened | Retains the absent-provenance and matching-key assertions, adding failure diagnostics.
- tests/test_receipt_provenance_regressions.py:59 | aligned-strengthened | Requires JSON equality with the frozen reference.
- tests/test_receipt_provenance_regressions.py:61 | aligned-strengthened | Requires line rendering equality with the frozen reference.

Comparison above uses the actual merge-base ed5dafc0. The origin/main ref currently points to 9de4a92e rather than the stated e7bfc413; changes in intervening history have not been fully audited.
