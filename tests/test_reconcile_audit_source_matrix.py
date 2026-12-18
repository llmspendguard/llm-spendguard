"""Pin completeness across each independent audit source and the SaaS command."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-reconcile-audit-source-matrix-")
import contextlib
import io
import itertools
import json
from datetime import datetime, timezone
from unittest.mock import patch
from _script_checks import capture_fake_anthropic_cache

from spendguard import config, ledger_sync, reconcile_openai, saas
from spendguard.analyze.reconciliation import reconcile_anthropic
from spendguard.analyze.spend_reporting import spend_reporting_accessors


def test_reconcile_audit_source_matrix():
    failures = []
    for openai_error, anthropic_error, gap in itertools.product((False, True), repeat=3):
        batches = ([{"id": "unaccounted", "status": "completed", "usage": {},
                     "created_at": datetime.fromisoformat(config.month_start_utc()).replace(tzinfo=timezone.utc).timestamp(),
                     "request_counts": {"completed": 1}}] if gap else [])
        key = RuntimeError("openai unavailable") if openai_error else "key"
        cache = RuntimeError("cache unavailable") if anthropic_error else False
        expected = not (openai_error or anthropic_error or gap)
        with patch.object(reconcile_openai, "load_key", side_effect=key if openai_error else None,
                          return_value=key), \
             patch.object(reconcile_openai, "fetch_batches", return_value=batches), \
             patch("os.path.exists", side_effect=cache if anthropic_error else None,
                   return_value=cache):
            result = ledger_sync.audit_completeness()
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = saas.cmd(["audit"])
            printed = json.loads(output.getvalue())
        cell = (openai_error, anthropic_error, gap)
        print(f"{cell}: complete={result['complete']} expected={expected} command={printed['complete']}")
        if result["complete"] is not expected or printed != result or status != 0:
            failures.append(cell)
        if openai_error and "error" not in result["openai"]:
            failures.append(cell)
        if gap and not openai_error and result["openai"].get("unaccounted") != ["unaccounted"]:
            failures.append(cell)
        if anthropic_error and "error" not in result["anthropic"]:
            failures.append(cell)
        if not anthropic_error and "error" in result["anthropic"]:
            failures.append(cell)
        providers = result["providers_evaluated"]
        if providers["openai"]["status"] != ("not evaluated" if openai_error else "evaluated"):
            failures.append(cell)
        if providers["anthropic"] != {"status": "not evaluated", "reason": "no Anthropic batch audit exists"}:
            failures.append(cell)
    assert not failures, f"incorrect audit cells: {failures}"


def test_reconcile_failed_comparison_is_unknown():
    with patch.object(ledger_sync, "_provider_batch_by_day", side_effect=RuntimeError("source unavailable")):
        assert "could not determine" in ledger_sync.leak_line().lower()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = ledger_sync.sync()
        assert "could not determine" in output.getvalue().lower()
        assert result.get("error")


def test_reconcile_each_provider_failure_is_unknown():
    for failed in ("openai", "anthropic"):
        openai = RuntimeError("openai unavailable") if failed == "openai" else ({}, 0)
        anthropic = RuntimeError("anthropic unavailable") if failed == "anthropic" else ({}, {})
        with patch.object(spend_reporting_accessors, "resolve_openai_by_day",
                          side_effect=openai if failed == "openai" else None, return_value=openai), \
             patch.object(reconcile_anthropic, "cost_by_day",
                          side_effect=anthropic if failed == "anthropic" else None, return_value=anthropic):
            try:
                ledger_sync._provider_batch_by_day(config.month_start_utc())
            except ledger_sync.LeakProviderFetchError as error:
                assert failed in str(error)
            else:
                raise AssertionError(f"{failed} failure became an empty total")


def test_reconcile_incomplete_aggregates_are_unknown():
    from spendguard import backfill, conv
    from spendguard.analyze.reconciliation import reconcile_estimate_stage, reconcile_gap_ownership
    from spendguard.egress import saas_accessors
    from spendguard.manage.admission import admission_accessors

    partial_true_down = {"trued_down": 0.0, "by_model": {}, "read_gaps": {},
                         "unpriced_incomplete": []}
    def gate_rows_for_readable_providers(since, providers, include_provider):
        rows = {("openai", "project", since): 25.0}
        return iter((key, value) for key, value in rows.items() if key[0] in providers)

    with (patch.object(backfill, "_openai_rows", side_effect=RuntimeError("billed rows unavailable")),
          patch.object(backfill, "_anthropic_rows", return_value=[]),
          patch.object(spend_reporting_accessors, "resolve_openai_by_day", return_value=({}, 0)),
          patch.object(reconcile_anthropic, "cost_by_day",
                       side_effect=lambda **kwargs: capture_fake_anthropic_cache(({}, {}))),
          patch.object(reconcile_gap_ownership, "migrate_reconcile_gap_provider_ownership",
                       return_value={"unowned": []}),
          patch.object(saas_accessors, "resolve_saas_connection", return_value={}),
          patch.object(ledger_sync, "true_down", return_value=partial_true_down),
          patch.object(ledger_sync, "audit_completeness", return_value={"complete": True, "openai": {}}),
          patch.object(conv, "batch_project_map", return_value={}),
          patch.object(reconcile_estimate_stage, "iter_reconcile_gate_project_days",
                       side_effect=gate_rows_for_readable_providers) as gate,
          patch.object(admission_accessors, "resolve_clear_reconciled")):
        result = ledger_sync.reconcile_into_ledger()
    assert gate.call_args.kwargs["providers"] == ("anthropic",)
    fields = ("provider_total", "gate_attributed", "ungoverned", "gap_rows", "gap_by_project", "coverage")
    failures = [field for field in fields if result[field] is not None]
    failures += ["true_down." + field for field in ("trued_down", "by_model")
                 if result["true_down"][field] is not None]
    if result["excluded_billed_rows"]["out_of_window"] is not None:
        failures.append("excluded_billed_rows.out_of_window")
    assert not failures, f"partial aggregates reported as known: {failures}"
    early = ledger_sync._mask_incomplete_reconciliation_totals({"complete": False, "true_down": {}})
    assert all(early[field] is None for field in fields)
    assert early["true_down"]["trued_down"] is None and early["true_down"]["by_model"] is None
    assert early["excluded_billed_rows"]["out_of_window"] is None


if __name__ == "__main__":
    test_reconcile_audit_source_matrix()
    test_reconcile_failed_comparison_is_unknown()
    test_reconcile_each_provider_failure_is_unknown()
    test_reconcile_incomplete_aggregates_are_unknown()
    print("OK reconcile audit source matrix")
