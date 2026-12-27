"""Offline regression checks for the background Anthropic legacy-cache repair."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-anthropic-legacy-refresh-")

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "anthropic_legacy_refresh_responses.json"
FIXTURE = json.loads(FIXTURE_PATH.read_text())


class AnthropicLegacyRefreshChecks(unittest.TestCase):
    def setUp(self):
        from spendguard.analyze.reconciliation import reconcile_anthropic
        self.source = reconcile_anthropic
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.cache_path = Path(self.directory.name) / "cache.json"
        self.path_patch = patch.object(self.source, "CACHE_PATH", str(self.cache_path))
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)
        self.batch = copy.deepcopy(FIXTURE["batch"])
        self.cache = {self.batch["id"]: copy.deepcopy(FIXTURE["legacy"])}
        self.body = json.dumps(FIXTURE["result"])

    def test_refresh_prices_audit_and_does_not_refetch(self):
        from spendguard.analyze.reconciliation import ledger_sync
        from spendguard.egress.saas import _saas_sync_reconciliation_failure
        with patch.object(self.source, "list_batches", return_value=[self.batch]), \
             patch.object(self.source, "_get_text", return_value=self.body) as fetch:
            with self.source.anthropic_legacy_refresh_scope(limit=1):
                self.source.refresh_cache("offline", self.cache)
                self.source.refresh_cache("offline", self.cache)
        self.assertEqual(fetch.call_count, 1)
        saved = json.loads(self.cache_path.read_text())
        record = saved[self.batch["id"]]
        self.assertEqual(record["coverage_priced_results"], 1)
        self.assertEqual(record["cost"], FIXTURE["legacy"]["cost"])
        self.assertEqual(record["by_model"], FIXTURE["legacy"]["by_model"])
        audit = ledger_sync.audit_completeness(batches=[], anthropic_batches=[self.batch], anthropic_cache=saved)
        self.assertTrue(audit["complete"], audit)
        self.assertIn(self.batch["id"], audit["anthropic"]["verified"])
        self.assertIsNone(_saas_sync_reconciliation_failure({"complete": audit["complete"]}))

    def test_mismatched_model_does_not_replace_cached_financial_fields(self):
        from spendguard.analyze.reconciliation import ledger_sync
        message = copy.deepcopy(FIXTURE["result"])
        message["result"]["message"]["model"] = FIXTURE["sonnet_model"]
        with patch.object(self.source, "list_batches", return_value=[self.batch]), \
             patch.object(self.source, "_get_text", return_value=json.dumps(message)):
            with self.source.anthropic_legacy_refresh_scope(limit=1):
                self.source.refresh_cache("offline", self.cache)
        record = self.cache[self.batch["id"]]
        self.assertEqual(record["cost"], FIXTURE["legacy"]["cost"])
        self.assertEqual(record["by_model"], FIXTURE["legacy"]["by_model"])
        self.assertNotIn("coverage_priced_results", record)
        audit = ledger_sync.audit_completeness(batches=[], anthropic_batches=[self.batch], anthropic_cache=self.cache)
        self.assertIn(self.batch["id"], audit["anthropic"]["coverage_unverified"])

    def test_mismatched_tokens_do_not_replace_cached_financial_fields(self):
        from spendguard.analyze.reconciliation.anthropic_coverage_evidence import capture_anthropic_evidence_from
        mismatched = copy.deepcopy(FIXTURE["result"])
        mismatched["result"]["message"]["usage"]["output_tokens"] += 1
        original = copy.deepcopy(self.cache[self.batch["id"]])
        with patch.object(self.source, "list_batches", return_value=[self.batch]), \
             patch.object(self.source, "_get_text", return_value=json.dumps(mismatched)):
            with self.source.anthropic_legacy_refresh_scope(limit=1):
                _, evidence = capture_anthropic_evidence_from(lambda: self.source.refresh_cache("offline", self.cache))
        self.assertIn(self.batch["id"], evidence["failures"])
        record = self.cache[self.batch["id"]]
        self.assertEqual(record["cost"], original["cost"])
        self.assertEqual(record["by_model"], original["by_model"])
        self.assertNotIn("coverage_priced_results", record)

    def test_unavailable_results_are_named_and_push_proceeds(self):
        from spendguard.analyze.reconciliation import ledger_sync
        from spendguard.egress.saas import _saas_sync_reconciliation_failure
        failure = HTTPError(self.batch["results_url"], 404, "gone", {}, None)
        with patch.object(self.source, "list_batches", return_value=[self.batch]), \
             patch.object(self.source, "_get_text", side_effect=failure) as fetch:
            with self.source.anthropic_legacy_refresh_scope(limit=1):
                self.source.refresh_cache("offline", self.cache)
                self.source.refresh_cache("offline", self.cache)
        self.assertEqual(fetch.call_count, 1)
        saved = json.loads(self.cache_path.read_text())
        self.assertTrue(saved[self.batch["id"]]["legacy_results_unavailable"])
        self.assertEqual(saved[self.batch["id"]]["cost"], FIXTURE["legacy"]["cost"])
        audit = ledger_sync.audit_completeness(batches=[], anthropic_batches=[self.batch], anthropic_cache=saved)
        self.assertTrue(audit["complete"], audit)
        self.assertIn(self.batch["id"], json.dumps(audit))
        self.assertIn("unavailable", json.dumps(audit).lower())
        self.assertIsNone(_saas_sync_reconciliation_failure({"complete": audit["complete"]}))

    def test_refresh_is_bounded_and_resumes(self):
        second = dict(self.batch, id=self.batch["id"] + "-second", results_url="second-result")
        self.cache[second["id"]] = copy.deepcopy(FIXTURE["legacy"])
        with patch.object(self.source, "list_batches", return_value=[self.batch, second]), \
             patch.object(self.source, "_get_text", return_value=self.body) as fetch:
            with self.source.anthropic_legacy_refresh_scope(limit=1):
                self.source.refresh_cache("offline", self.cache)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(sum("coverage_priced_results" in rec for rec in self.cache.values()), 1)
            with self.source.anthropic_legacy_refresh_scope(limit=1):
                self.source.refresh_cache("offline", self.cache)
            self.assertEqual(fetch.call_count, 2)
            self.assertTrue(all("coverage_priced_results" in rec for rec in self.cache.values()))

    def test_retryable_failure_does_not_starve_backlog(self):
        from spendguard.analyze.reconciliation.anthropic_coverage_evidence import capture_anthropic_evidence_from
        second = dict(self.batch, id=self.batch["id"] + "-second", results_url="second-result")
        self.cache[second["id"]] = copy.deepcopy(FIXTURE["legacy"])
        with patch.object(self.source, "list_batches", return_value=[self.batch, second]), \
             patch.object(self.source, "_get_text", side_effect=[OSError("offline"), self.body, self.body]) as fetch:
            with self.source.anthropic_legacy_refresh_scope(limit=1):
                _, evidence = capture_anthropic_evidence_from(lambda: self.source.refresh_cache("offline", self.cache))
            self.assertIn(self.batch["id"], evidence["failures"])
            self.assertNotIn("legacy_results_unavailable", self.cache[self.batch["id"]])
            with self.source.anthropic_legacy_refresh_scope(limit=1):
                self.source.refresh_cache("offline", self.cache)
            self.assertIn("coverage_priced_results", self.cache[second["id"]])
            with self.source.anthropic_legacy_refresh_scope(limit=1):
                self.source.refresh_cache("offline", self.cache)
            self.assertEqual(fetch.call_count, 3)
            self.assertIn("coverage_priced_results", self.cache[self.batch["id"]])

    def test_in_period_records_are_prioritized_and_remaining_reported(self):
        from spendguard.analyze.reconciliation.anthropic_coverage_evidence import capture_anthropic_evidence_from
        old = [dict(self.batch, id=f"old-{i}", created_at="2025-01-01T00:00:00Z", results_url=f"old-{i}") for i in range(21)]
        current = [dict(self.batch, id=f"current-{i}", created_at=f"2026-12-{i + 1:02d}T00:00:00Z", results_url=f"current-{i}") for i in range(4)]
        batches = old + current
        self.cache = {b["id"]: dict(copy.deepcopy(FIXTURE["legacy"]), created_at=b["created_at"][:10]) for b in batches}
        with patch.object(self.source, "list_batches", return_value=batches), \
             patch.object(self.source, "_get_text", return_value=self.body) as fetch:
            with self.source.anthropic_legacy_refresh_scope(limit=20):
                _, evidence = capture_anthropic_evidence_from(
                    lambda: self.source.refresh_cache("offline", self.cache, since="2026-12-01"))
        self.assertTrue(all("coverage_priced_results" in self.cache[b["id"]] for b in current))
        self.assertEqual(fetch.call_count, 20)
        self.assertEqual(evidence["legacy_in_period_remaining"], 0)

    def test_in_period_over_limit_resumes_in_creation_order(self):
        from spendguard.analyze.reconciliation.anthropic_coverage_evidence import capture_anthropic_evidence_from
        batches = [dict(self.batch, id=f"batch-{i}", created_at=f"2026-12-{i + 1:02d}T00:00:00Z", results_url=f"result-{i}") for i in reversed(range(4))]
        self.cache = {b["id"]: dict(copy.deepcopy(FIXTURE["legacy"]), created_at=b["created_at"][:10]) for b in batches}
        with patch.object(self.source, "list_batches", return_value=batches), \
             patch.object(self.source, "_get_text", return_value=self.body) as fetch:
            with self.source.anthropic_legacy_refresh_scope(limit=2):
                _, evidence = capture_anthropic_evidence_from(
                    lambda: self.source.refresh_cache("offline", self.cache, since="2026-12-01", until="2026-12-04"))
                self.assertEqual(evidence["legacy_in_period_remaining"], 2)
                self.assertEqual([call.args[0] for call in fetch.call_args_list], ["result-0", "result-1"])
                _, evidence = capture_anthropic_evidence_from(
                    lambda: self.source.refresh_cache("offline", self.cache, since="2026-12-01", until="2026-12-04"))
                self.assertEqual(evidence["legacy_in_period_remaining"], 0)
                self.assertEqual([call.args[0] for call in fetch.call_args_list],
                                 ["result-0", "result-1", "result-2", "result-3"])

    def test_ended_without_results_url_is_named_and_never_retried(self):
        self.batch["results_url"] = None
        good = dict(self.batch, id=self.batch["id"] + "-good", results_url="good-result")
        self.cache[good["id"]] = copy.deepcopy(FIXTURE["legacy"])
        with patch.object(self.source, "list_batches", return_value=[self.batch, good]), \
             patch.object(self.source, "_get_text", return_value=self.body) as fetch, \
             patch.object(self.source, "_repair_anthropic_legacy_record", wraps=self.source._repair_anthropic_legacy_record) as repair:
            with self.source.anthropic_legacy_refresh_scope(limit=1):
                self.source.refresh_cache("offline", self.cache)
                self.source.refresh_cache("offline", self.cache)
        self.assertEqual(repair.call_count, 1)
        fetch.assert_called_once_with(good["results_url"], "offline")
        self.assertIn("legacy_results_unavailable", self.cache[self.batch["id"]])
        self.assertIn("coverage_priced_results", self.cache[good["id"]])

    def test_absent_batch_metadata_is_refetched(self):
        with patch.object(self.source, "list_batches", return_value=[]), \
             patch.object(self.source, "_anthropic_get", return_value=self.batch) as metadata, \
             patch.object(self.source, "_get_text", return_value=self.body):
            with self.source.anthropic_legacy_refresh_scope(limit=1):
                self.source.refresh_cache("offline", self.cache)
        metadata.assert_called_once()
        self.assertEqual(self.cache[self.batch["id"]]["coverage_priced_results"], 1)

    def test_repriced_batch_uses_existing_project_attribution(self):
        from spendguard.generate.spend_capture import backfill
        from spendguard.analyze.reconciliation.reconciliation_batch_projection import project_reconciliation_batch_totals
        with patch.object(self.source, "list_batches", return_value=[self.batch]), \
             patch.object(self.source, "_get_text", return_value=self.body):
            with self.source.anthropic_legacy_refresh_scope(limit=1):
                self.source.refresh_cache("offline", self.cache)
        with patch.object(self.source, "cost_by_day"):
            rows = backfill._anthropic_rows()
        project = "synthetic-project"
        totals, _ = project_reconciliation_batch_totals(
            ("anthropic",), {"anthropic": rows}, FIXTURE["legacy"]["created_at"],
            {self.batch["id"]: {"project": project}}, "fallback")
        self.assertGreater(totals[("anthropic", project, FIXTURE["legacy"]["created_at"])], 0)

    def test_sync_repair_and_named_gap_reach_rollup(self):
        from spendguard.analyze.reconciliation import ledger_sync
        from spendguard.egress import saas

        for unavailable in (False, True):
            with self.subTest(unavailable=unavailable):
                cache = {self.batch["id"]: copy.deepcopy(FIXTURE["legacy"])}
                pushes = []
                response = HTTPError(self.batch["results_url"], 404, "gone", {}, None) if unavailable else self.body

                def reconcile_fixture(cache=cache, **kwargs):
                    self.source.refresh_cache("offline", cache)
                    audit = ledger_sync.audit_completeness(
                        batches=[], anthropic_batches=[self.batch], anthropic_cache=cache)
                    return {"complete": audit["complete"], "audit": audit,
                            "period": audit["period"], "standing_gap": audit["standing_gap"],
                            "coverage": 100, "provider_total": 0, "ungoverned": 0}

                def simulate_fixture_phase(durations, phase, operation, pushes=pushes, **kwargs):
                    if phase in (saas.SAAS_SYNC_PHASE.readiness, saas.SAAS_SYNC_PHASE.contributor):
                        return True, ""
                    if phase == saas.SAAS_SYNC_PHASE.batch_reconciliation:
                        return operation(**kwargs)
                    if phase == saas.SAAS_SYNC_PHASE.rollup:
                        pushes.append(True)
                    return {}

                with (patch.object(self.source, "list_batches", return_value=[self.batch]),
                      patch.object(self.source, "_get_text", side_effect=response if unavailable else None,
                                   return_value=response),
                      patch.object(ledger_sync, "reconcile_into_ledger", side_effect=reconcile_fixture),
                      patch.object(saas, "measure_saas_reconciliation_phase", side_effect=simulate_fixture_phase)):
                    result = saas._sync_with_recovery_scope()
                self.assertEqual(pushes, [True])
                self.assertTrue(result["reconciliation"]["complete"])
                if unavailable:
                    self.assertIn("unavailable", json.dumps(result["reconciliation"]).lower())
                else:
                    self.assertEqual(cache[self.batch["id"]]["coverage_priced_results"], 1)


if __name__ == "__main__":
    unittest.main()
