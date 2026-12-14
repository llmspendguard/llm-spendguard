"""Offline pins for Anthropic batch coverage and period placement."""
import os
import tempfile
import unittest

_previous_home = os.environ.get("SPENDGUARD_HOME")
_test_home = tempfile.TemporaryDirectory(prefix="anthropic-coverage-")
os.environ["SPENDGUARD_HOME"] = _test_home.name


def tearDownModule():
    if _previous_home is None:
        os.environ.pop("SPENDGUARD_HOME", None)
    else:
        os.environ["SPENDGUARD_HOME"] = _previous_home
    _test_home.cleanup()


class AnthropicCoveragePins(unittest.TestCase):
    def classify(self, batches, cache, failures=None, since="2026-12-11", until="2026-12-12"):
        from spendguard.analyze.reconciliation.anthropic_coverage_evidence import classify_anthropic_batch_coverage
        return classify_anthropic_batch_coverage(batches, cache, failures or {}, since, until)

    def batch(self, batch_id, day="2026-12-11", succeeded=1):
        return {"id": batch_id, "created_at": day + "T12:00:00Z", "request_counts": {"succeeded": succeeded}, "processing_status": "ended"}

    def test_in_progress_is_named_and_incomplete(self):
        from spendguard.analyze.reconciliation import ledger_sync
        batch = dict(self.batch("running"), processing_status="in_progress")
        audit = ledger_sync.audit_completeness(batches=[], anthropic_batches=[batch])
        self.assertEqual(audit["anthropic"]["in_progress"]["running"], "in progress")
        self.assertFalse(audit["complete"])

    def test_legacy_single_model_is_unverified(self):
        result = self.classify([self.batch("legacy")], {"legacy": {"by_model": {"model": {}}}})
        self.assertIn("legacy", result["coverage_unverified"])

    def test_unplaceable_preserves_other_findings(self):
        result = self.classify([dict(self.batch("bad"), created_at="invalid"), self.batch("good")], {})
        self.assertIn("bad", result["unplaceable"])
        self.assertIn("good", result["unaccounted"])

    def test_unpriced_results_are_retained(self):
        import json
        from pathlib import Path
        from unittest.mock import patch
        from spendguard.analyze.reconciliation import reconcile_anthropic
        batch = dict(self.batch("unpriced", succeeded=2), results_url="result")
        body = "\n".join(json.dumps({"result": {"message": msg}}) for msg in
                         ({"model": "unknown-model", "usage": {}}, {"model": "unknown-model"}))
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(reconcile_anthropic, "CACHE_PATH", str(Path(directory) / "cache")), \
             patch.object(reconcile_anthropic, "list_batches", return_value=[batch]), \
             patch.object(reconcile_anthropic, "_get_text", return_value=body):
            cache = {}
            reconcile_anthropic.refresh_cache("key", cache)
        self.assertEqual(cache["unpriced"]["unpriced_results"], 2)
        self.assertIn("2", self.classify([batch], cache)["unaccounted"]["unpriced"])

    def test_retains_provider_period_and_findings(self):
        from pathlib import Path
        from unittest.mock import patch
        from spendguard.analyze.reconciliation import batch_verdict_storage, ledger_sync
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(batch_verdict_storage, "active_spendguard_home", return_value=Path(directory)):
            ledger_sync.audit_completeness(since="2026-12-11", batches=[], anthropic_batches=[self.batch("missing")])
            ledger_sync.audit_completeness(since="2026-12-12", batches=[])
            saved = batch_verdict_storage.read_cached_batch_verdict()
            self.assertIn("missing", saved["provider_findings"]["anthropic"]["findings"]["unaccounted"])
            self.assertEqual(saved["provider_findings"]["anthropic"]["period"]["since"], "2026-12-11")
            self.assertFalse(saved["complete"])
            import datetime
            now = datetime.datetime(2027, 1, 1, tzinfo=datetime.timezone.utc)
            rendered = batch_verdict_storage.render_stored_period_batch_verdict(saved, now=now)
            self.assertIn("anthropic: period", rendered)
            self.assertIn("2026-12-11", rendered)
            self.assertIn("openai: period", rendered)

    def test_three_coverage_classes(self):
        batches = [self.batch("verified", succeeded=0), self.batch("missing", succeeded=2),
                   self.batch("unknown", succeeded=None)]
        result = self.classify(batches, {})
        self.assertIn("verified", result["verified"])
        self.assertIn("missing", result["unaccounted"])
        self.assertIn("unknown", result["coverage_unverified"])

    def test_period_and_unplaceable(self):
        result = self.classify([self.batch("inside", succeeded=2), self.batch("outside", "2026-12-10", 2)], {})
        self.assertIn("inside", result["unaccounted"])
        self.assertIn("outside", result["standing_gap"]["batch_ids"])
        self.assertIn("bad", self.classify([dict(self.batch("bad"), created_at="invalid")], {})["unplaceable"])

    def test_legacy_dollars_and_absent_cached_batch(self):
        from spendguard.analyze.reconciliation import ledger_sync, reconcile_anthropic
        from unittest.mock import patch
        import json
        from pathlib import Path
        cache = {"absent": {"created_at": "2026-12-11", "cost": 3.25, "by_model": {}}}
        path = Path(os.environ["SPENDGUARD_HOME"]) / "cache.json"
        path.write_text(json.dumps(cache))
        # The already-read provider list is passed in: the audit must not fetch it again.
        with patch.object(reconcile_anthropic, "CACHE_PATH", str(path)):
            audit = ledger_sync.audit_completeness(batches=[], anthropic_batches=[])
        self.assertEqual(audit["anthropic"]["counted_usd"], 3.25)
        self.assertIn("absent", audit["anthropic"]["coverage_unverified"])
        self.assertEqual(audit["providers_evaluated"]["anthropic"]["status"], "evaluated")
        self.assertFalse(audit["complete"])

    def test_unreadable_results_are_named(self):
        result = self.classify([self.batch("unreadable")], {}, {"unreadable": "read failed"})
        self.assertIn("read failed", result["unaccounted"]["unreadable"])

    def test_priced_result_counts_and_legacy_evidence(self):
        batches = [self.batch("exact", succeeded=2), self.batch("partial", succeeded=2),
                   self.batch("empty", succeeded=0), self.batch("legacy_one", succeeded=1),
                   self.batch("legacy_many", succeeded=2)]
        cache = {"exact": {"coverage_priced_results": 2}, "partial": {"coverage_priced_results": 1},
                 "empty": {"by_model": {}}, "legacy_one": {"by_model": {"model": {}}},
                 "legacy_many": {"by_model": {"model": {}}}}
        result = self.classify(batches, cache)
        self.assertIn("exact", result["verified"])
        self.assertTrue({"empty", "legacy_one"} <= result["coverage_unverified"].keys())
        self.assertIn("partial", result["unaccounted"])
        self.assertIn("legacy_many", result["coverage_unverified"])

    def test_refresh_retains_actual_priced_result_count(self):
        import json
        from pathlib import Path
        from unittest.mock import patch
        from spendguard.analyze.reconciliation import reconcile_anthropic

        batch = dict(self.batch("partial", succeeded=2), processing_status="ended", results_url="result")
        message = {"result": {"message": {"model": "model", "usage": {"input_tokens": 0, "output_tokens": 0}}}}
        body = "\n".join((json.dumps(message), "malformed", json.dumps({"result": {}})))
        with tempfile.TemporaryDirectory() as directory:
            cache = {}
            with patch.object(reconcile_anthropic, "CACHE_PATH", str(Path(directory) / "cache.json")), \
                 patch.object(reconcile_anthropic, "list_batches", return_value=[batch]), \
                 patch.object(reconcile_anthropic, "_get_text", return_value=body), \
                 patch.object(reconcile_anthropic, "_anthropic_batch_reconciliation_cost", return_value=1.0), \
                 patch.object(reconcile_anthropic.pricing, "price", return_value={"batch_in": 1, "batch_out": 1}):
                reconcile_anthropic.refresh_cache(object(), cache)
            self.assertEqual(cache["partial"]["priced_results"], 1)
            self.assertEqual(cache["partial"]["cost"], 1.0)
            self.assertIn("partial", self.classify([batch], cache)["unaccounted"])

    def test_audit_stores_and_renders_period_and_standing_gaps(self):
        import contextlib
        import io
        import json
        from pathlib import Path
        from unittest.mock import patch
        from spendguard.analyze.reconciliation import batch_verdict_storage, ledger_sync, reconcile_anthropic

        batches = [self.batch("inside", succeeded=2), self.batch("old", day="2026-12-10", succeeded=1),
                   self.batch("unknown", succeeded=None)]
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with patch.object(reconcile_anthropic, "CACHE_PATH", str(home / "absent")), \
                 patch.object(batch_verdict_storage, "active_spendguard_home", return_value=home):
                audit = ledger_sync.audit_completeness(since="2026-12-11", until="2026-12-12",
                                                       batches=[], anthropic_batches=batches)
                saved = json.loads((home / "batch_completeness.json").read_text())
                rendered = batch_verdict_storage.render_stored_period_batch_verdict(saved)
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    batch_verdict_storage.print_current_batch_audit(audit, "2026-12-11")
            self.assertFalse(audit["complete"])
            self.assertFalse(saved["complete"])
            self.assertEqual(saved["providers_evaluated"]["anthropic"]["status"], "evaluated")
            self.assertIn("inside", saved["anthropic"]["unaccounted"])
            self.assertIn("unknown", saved["anthropic"]["coverage_unverified"])
            self.assertIn("old", saved["anthropic_standing_gap"]["batch_ids"])
            for batch_id in ("inside", "unknown", "old"):
                self.assertIn(batch_id, rendered)
                self.assertIn(batch_id, output.getvalue())

            with patch.object(reconcile_anthropic, "CACHE_PATH", str(home / "absent")), \
                 patch.object(batch_verdict_storage, "active_spendguard_home", return_value=home):
                ledger_sync.audit_completeness(since="2026-12-11", until="2026-12-12", batches=[],
                    anthropic_batches=batches, provider_errors={"anthropic": "results unavailable"})
                saved = json.loads((home / "batch_completeness.json").read_text())
                rendered = batch_verdict_storage.render_stored_period_batch_verdict(saved)
            for item in ("inside", "unknown", "old", "results unavailable"):
                self.assertIn(item, rendered)

    def test_outside_gap_does_not_block_period(self):
        from pathlib import Path
        from unittest.mock import patch
        from spendguard.analyze.reconciliation import batch_verdict_storage, ledger_sync, reconcile_anthropic
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with patch.object(reconcile_anthropic, "CACHE_PATH", str(home / "absent")), \
                 patch.object(batch_verdict_storage, "active_spendguard_home", return_value=home):
                audit = ledger_sync.audit_completeness(since="2026-12-11", until="2026-12-12", batches=[],
                    anthropic_batches=[self.batch("old", day="2026-12-10", succeeded=1)])
            self.assertTrue(audit["complete"])
            self.assertIn("old", audit["anthropic_standing_gap"]["batch_ids"])

    def test_saas_payload_only_adds_coverage_keys(self):
        from spendguard.egress.saas import _saas_reconciliation_command_result
        for complete in (False, True):
            base = {"period": {"since": "2026-12-11", "until": "2026-12-12"},
                    "standing_gap": {"status": "not evaluated"}, "complete": complete,
                    "coverage": {}, "provider_total": 0, "ungoverned": 0, "errors": {}}
            before = _saas_reconciliation_command_result(base)
            audit = {"anthropic": {"unaccounted": {"inside": "missing result"}},
                     "anthropic_standing_gap": {"batch_ids": ["old"]}}
            after = _saas_reconciliation_command_result({**base, "audit": audit})
            self.assertEqual({key: after[key] for key in before}, before)
            self.assertEqual(set(after) - set(before), {"anthropic_standing_gap", "anthropic_batch_coverage"})
            self.assertEqual(after["anthropic_standing_gap"], audit["anthropic_standing_gap"])
            self.assertEqual(after["anthropic_batch_coverage"], audit["anthropic"])

    def test_list_read_then_source_failure_retains_coverage(self):
        from pathlib import Path
        from unittest.mock import patch
        from spendguard.analyze.reconciliation import ledger_sync, reconcile_anthropic
        from spendguard.analyze.reconciliation.anthropic_coverage_evidence import capture_anthropic_evidence_from

        import json
        good = dict(self.batch("good"), processing_status="ended", results_url="good")
        batch = dict(self.batch("failed"), processing_status="ended", results_url="bad")
        body = json.dumps({"result": {"message": {"model": "model", "usage": {"input_tokens": 0, "output_tokens": 0}}}})
        evidence = {}
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(reconcile_anthropic, "CACHE_PATH", str(Path(directory) / "absent")), \
                 patch.object(reconcile_anthropic, "list_batches", return_value=[good, batch]), \
                 patch.object(reconcile_anthropic, "_get_text", side_effect=[body, RuntimeError("results unavailable")]), \
                 patch.object(reconcile_anthropic, "_anthropic_batch_reconciliation_cost", return_value=1.0), \
                 patch.object(reconcile_anthropic.pricing, "price", return_value={"batch_in": 1, "batch_out": 1}):
                with self.assertRaisesRegex(RuntimeError, "results unavailable"):
                    capture_anthropic_evidence_from(
                        lambda: reconcile_anthropic.refresh_cache("key", {}, strict_fetch=True), evidence)
                audit = ledger_sync.audit_completeness(
                    batches=[], anthropic_batches=evidence.get("batches"),
                    anthropic_failures=evidence.get("failures"), anthropic_cache=evidence.get("cache"),
                    provider_errors={"anthropic": "results unavailable"})
        self.assertFalse(audit["complete"])
        self.assertEqual(audit["anthropic"]["error"], "results unavailable")
        self.assertEqual(audit["providers_evaluated"]["anthropic"]["status"], "evaluated")
        self.assertIn("failed", audit["anthropic"]["unaccounted"])
        self.assertIn("good", audit["anthropic"]["verified"])

    def test_legacy_repair_and_audit(self):
        import copy
        import json
        from pathlib import Path
        from unittest.mock import patch
        from spendguard.analyze.reconciliation import ledger_sync, reconcile_anthropic
        from spendguard.analyze.reconciliation.anthropic_coverage_evidence import capture_anthropic_evidence_from

        day = "2026-12-11"
        batch = dict(self.batch("legacy", day=day), results_url="results")
        message = {"model": "legacy-model", "usage": {"input_tokens": 7, "output_tokens": 3}}
        body = json.dumps({"result": {"message": message}})
        original = {"created_at": day, "created_at_instant": batch["created_at"], "cost": 4.5,
                    "by_model": {"legacy-model": {"in": 7, "out": 3, "cost": 4.5}}}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(reconcile_anthropic, "CACHE_PATH", str(Path(directory) / "cache")), \
             patch.object(reconcile_anthropic, "list_batches", return_value=[batch]), \
             patch.object(reconcile_anthropic.pricing, "normalize", side_effect=lambda model: model), \
             patch("spendguard.analyze.reconciliation.anthropic_coverage_evidence.anthropic_result_has_usable_price", return_value=True):
            for outcome in ("success", "mismatch", "cread_mismatch", "ccreate_mismatch", "failure"):
                with self.subTest(outcome=outcome):
                    cache = {"legacy": copy.deepcopy(original)}
                    if outcome in ("cread_mismatch", "ccreate_mismatch"):
                        cache["legacy"]["by_model"]["legacy-model"][outcome.removesuffix("_mismatch")] = 1
                    evidence = {}
                    response = RuntimeError("download failed") if outcome == "failure" else (body.replace('"output_tokens": 3', '"output_tokens": 9') if outcome == "mismatch" else body)
                    expected = copy.deepcopy(cache["legacy"])
                    with patch.object(reconcile_anthropic, "_get_text", side_effect=response if isinstance(response, Exception) else None, return_value=response) as fetch:
                        before = ledger_sync.audit_completeness(since=day, batches=[], anthropic_batches=[batch], anthropic_cache=cache)
                        self.assertFalse(before["complete"])
                        new, _ = capture_anthropic_evidence_from(lambda: reconcile_anthropic.refresh_cache("key", cache, strict_fetch=True, since=day), evidence)
                        self.assertEqual(new, 0)
                        after = ledger_sync.audit_completeness(since=day, batches=[], anthropic_batches=[batch], anthropic_cache=cache, anthropic_failures=evidence["failures"])
                        self.assertEqual(after["complete"], outcome == "success")
                        for field in expected:
                            self.assertEqual(cache["legacy"][field], expected[field])
                        if outcome == "success":
                            self.assertEqual(cache["legacy"]["coverage_priced_results"], 1)
                            reconcile_anthropic.refresh_cache("key", cache, since=day)
                            self.assertEqual(fetch.call_count, 1)
                        else:
                            reason = after["anthropic"]["coverage_unverified"]["legacy"]
                            self.assertIn("download failed" if outcome == "failure" else "cached tokens", reason)
                            self.assertEqual(cache["legacy"], expected)
            for period in (None, "2026-12-12"):
                cache = {"legacy": copy.deepcopy(original)}
                with patch.object(reconcile_anthropic, "_get_text") as fetch:
                    reconcile_anthropic.refresh_cache("key", cache, since=period)
                    fetch.assert_not_called()
                self.assertEqual(cache["legacy"], original)

    def test_legacy_missing_instant_backfilled_for_each_repair_outcome(self):
        import copy
        import json
        import tempfile
        from unittest.mock import patch
        from pathlib import Path
        from spendguard.analyze.reconciliation import reconcile_anthropic
        from spendguard.store.call_corpus import resolve_call_timestamp_contract

        day = "2026-12-11"
        batch = dict(self.batch("legacy", day=day), results_url="results")
        contract = resolve_call_timestamp_contract()
        key = contract.CALL_CREATION_INSTANT_CACHE_KEY
        original = {"created_at": day, "cost": 4.5, "by_model": {"model": {"in": 7, "out": 3}}}
        body = json.dumps({"result": {"message": {"model": "model", "usage": {"input_tokens": 7, "output_tokens": 3}}}})
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(reconcile_anthropic, "CACHE_PATH", str(Path(directory) / "cache")), \
             patch.object(reconcile_anthropic, "list_batches", return_value=[batch]), \
             patch.object(reconcile_anthropic.pricing, "normalize", side_effect=lambda model: model), \
             patch.object(reconcile_anthropic, "_anthropic_batch_reconciliation_cost", return_value=0), \
             patch("spendguard.analyze.reconciliation.anthropic_coverage_evidence.anthropic_result_has_usable_price", return_value=True):
            for outcome in ("success", "mismatch", "failure"):
                with self.subTest(outcome=outcome):
                    cache = {"legacy": copy.deepcopy(original)}
                    response = body.replace('"output_tokens": 3', '"output_tokens": 9') if outcome == "mismatch" else body
                    with patch.object(reconcile_anthropic, "_get_text", side_effect=RuntimeError("offline") if outcome == "failure" else None, return_value=response):
                        reconcile_anthropic.refresh_cache("key", cache, strict_fetch=True, since=day)
                    self.assertEqual(cache["legacy"][key], contract.canonicalize_call_creation_instant(batch["created_at"]))

    def test_not_evaluated_rendered(self):
        from spendguard.analyze.reconciliation import ledger_sync
        audit = ledger_sync.audit_completeness(batches=[], provider_errors={"anthropic": "offline"})
        self.assertEqual(audit["providers_evaluated"]["anthropic"],
                         {"status": "not evaluated", "reason": "offline"})
        import contextlib
        import io
        from spendguard.analyze.reconciliation.batch_verdict_storage import print_current_batch_audit
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            print_current_batch_audit(audit, "2026-12-11")
        self.assertIn("anthropic: not evaluated: offline", output.getvalue())
        self.assertEqual(audit["anthropic"]["error"], "offline")
        self.assertFalse(audit["complete"])

    def test_unplaceable_batch_keeps_list_evaluated(self):
        from spendguard.analyze.reconciliation import ledger_sync
        audit = ledger_sync.audit_completeness(batches=[], anthropic_batches=[
            dict(self.batch("bad"), created_at="invalid")])
        self.assertFalse(audit["complete"])
        self.assertEqual(audit["providers_evaluated"]["anthropic"]["status"], "evaluated")
        self.assertIn("bad", audit["anthropic"]["unplaceable"])

    def test_incomplete_reconciliation_retains_coverage_audit(self):
        from unittest.mock import patch
        from spendguard import backfill
        from spendguard.analyze.reconciliation import ledger_sync, reconcile, reconcile_anthropic, reconcile_openai
        from spendguard.analyze.reconciliation import reconcile_gap_ownership
        from spendguard.analyze.spend_reporting import spend_reporting_accessors

        audit = {"anthropic": {"error": "offline", "unaccounted": {"inside": "missing result"}}}
        cases = [({"unpriced_incomplete": ["estimate"]}, {"unowned": []}, []),
                 ({"read_gaps": {"openai": "unreadable"}}, {"unowned": ["row"]}, None)]
        for true_down, ownership, openai_rows in cases:
            with self.subTest(true_down=true_down), \
                 patch.object(reconcile, "owner_ok", return_value=(True, "")), \
                 patch.object(reconcile_gap_ownership, "migrate_reconcile_gap_provider_ownership", return_value=ownership), \
                 patch.object(reconcile_openai, "load_key", return_value="key"), \
                 patch.object(reconcile_openai, "fetch_batches", return_value=[]), \
                 patch.object(spend_reporting_accessors, "resolve_openai_by_day", return_value=({}, [])), \
                 patch.object(reconcile_anthropic, "cost_by_day", side_effect=RuntimeError("offline")), \
                 patch.object(backfill, "_openai_rows", return_value=openai_rows), \
                 patch.object(backfill, "_anthropic_rows", return_value=[]), \
                 patch.object(ledger_sync, "audit_completeness", return_value=audit), \
                 patch.object(ledger_sync, "true_down", return_value=true_down):
                result = ledger_sync.reconcile_into_ledger(since="2026-12-11")
                self.assertFalse(result["complete"])
                self.assertEqual(result["errors"]["anthropic"], "offline")
                self.assertEqual(result["coverage_audit"], audit)
                from spendguard.egress.saas import _saas_reconciliation_command_result
                self.assertEqual(_saas_reconciliation_command_result(result)["audit_errors"], {})


if __name__ == "__main__":
    unittest.main()
