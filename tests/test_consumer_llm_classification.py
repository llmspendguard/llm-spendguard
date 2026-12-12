"""Offline checks for lane-only evidence classification and its persistent cache."""

from _pytest_fixture_bridge import align_test_startup_home

align_test_startup_home(prefix="sg-test-consumer-llm-classification-")
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from spendguard import config
from spendguard.analyze.assurance import consumer_audit as classifier
from spendguard.analyze.assurance import consumer_llm_classification as verdict_ledger
from spendguard.manage.admission.spend_refusal_error import LaneUnavailableRefusal


def exercise_consumer_classifier_cache_and_refusal():
    calls = []
    evidence = {"source": "complete evidence " * 4000, "entry_points": ["last-entry"]}

    def fake_call(_model, prompt, **kwargs):
        calls.append((prompt, kwargs))
        assert kwargs["no_metered_fallback"] is True
        assert not kwargs.get("allow_metered_fallback", False)
        assert json.loads(prompt[len(verdict_ledger.CONSUMER_CLASSIFICATION_PROMPT):]) == evidence
        return {"text": json.dumps({"uses_llm": "no", "evidence": ["reason"], "confidence": 0.9})}

    with tempfile.TemporaryDirectory() as directory, patch.object(config, "HOME", Path(directory)):
        with patch.object(classifier._execution_accessors, "resolve_call", side_effect=fake_call):
            assert verdict_ledger.classify_consumer_llm_evidence(evidence, config.HOME, classifier._execution_accessors.resolve_call)["uses_llm"] == "no"
            assert verdict_ledger.classify_consumer_llm_evidence(evidence, config.HOME, classifier._execution_accessors.resolve_call)["cached"]
            assert len(calls) == 1
            evidence["entry_points"].append("changed")
            assert not verdict_ledger.classify_consumer_llm_evidence(evidence, config.HOME, classifier._execution_accessors.resolve_call)["cached"]
            assert len(calls) == 2
        evidence["entry_points"].append("refusal")
        with patch.object(classifier._execution_accessors, "resolve_call", side_effect=LaneUnavailableRefusal("lane unavailable")):
            refused = verdict_ledger.classify_consumer_llm_evidence(evidence, config.HOME, classifier._execution_accessors.resolve_call)
            assert refused["uses_llm"] == "unsure" and "lane unavailable" in refused["error"]
    print("consumer classifier cache, full evidence, and lane refusal: PASS")


def exercise_consumer_classification_mapping():
    facts = {"sdk": (), "spendguard_import": False, "source_text_mentions": (), "completeness_flag": None}
    probe = {"confirmed": True, "spendguard_imports": False, "gate_enforcing": False}
    with tempfile.TemporaryDirectory() as directory:
        venv = Path(directory)
        with patch.object(classifier, "probe_consumer_interpreter", return_value=probe), \
                patch.object(classifier.config, "consumer_declaration_for", return_value=None), \
                patch.object(verdict_ledger, "classify_consumer_llm_evidence") as judge:
            for answer, expected in (("yes", "NO-SPENDGUARD"), ("no", "EXEMPT"),
                                     ("unsure", "LLM-USE-UNDETERMINED")):
                judge.return_value = {"uses_llm": answer, "evidence": ["explanation"], "confidence": 0.5}
                row = classifier._audit_consumer_venv(None, venv, facts, None, "sha", False, False)
                assert row["final_verdict"] == expected, row
            with patch.object(classifier.config, "consumer_declaration_for",
                              return_value={"status": "governed", "reason": "operator", "path": str(venv)}):
                row = classifier._audit_consumer_venv(None, venv, facts, None, "sha", False, False)
                assert row["final_verdict"] == "NO-SPENDGUARD" and "operator" in row["hint"]
    print("consumer verdict mapping and declaration precedence: PASS")


if __name__ == "__main__":
    exercise_consumer_classifier_cache_and_refusal()
    exercise_consumer_classification_mapping()
